"""Two-way Messages: suggested answers texted out, replies read back.

Nothing real is touched: osascript is a recorder (no message is sent), the
Messages database is a temporary SQLite file with the chat.db tables AJAP
reads (message, handle, chat, chat_message_join, chat_handle_join), and
Claude is a fake that answers by system prompt.
"""
import json
import logging
import sqlite3
import time

import pytest

from ajap import (chatdb, claudecode, doctor, imessage, localai, replies,
                  webreview)
from ajap.config import AppConfig
from ajap.db import Store
from ajap.gui import readiness

from .test_imessage import FakeOsascript

SAM = "+15551230000"
ALEX = "alex@icloud.example"
OPTIONS = ["LinkedIn", "Referral", "Job board", "Other"]


def body_blob(text: str) -> bytes:
    """message.attributedBody as newer macOS writes it (a typedstream)."""
    raw = text.encode("utf-8")
    size = bytes([len(raw)]) if len(raw) < 0x80 else \
        b"\x81" + len(raw).to_bytes(2, "little")
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12"
            b"NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92\x84\x84"
            b"\x84\x08NSString\x01\x94\x84\x01+" + size + raw
            + b"\x86\x84\x02iI\x01\x10\x92\x84\x84\x84\x0cNSDictionary\x00")


class FakeChat:
    """A chat.db with the tables and columns AJAP reads, in WAL mode, the
    writer kept open (as Messages keeps it) while AJAP reads."""

    def __init__(self, path):
        self.path = str(path)
        self.conn = sqlite3.connect(self.path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript("""
            CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
                                 id TEXT, service TEXT);
            CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
                               guid TEXT, chat_identifier TEXT, style INTEGER,
                               service_name TEXT);
            CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT,
                                  guid TEXT, text TEXT, attributedBody BLOB,
                                  handle_id INTEGER DEFAULT 0,
                                  is_from_me INTEGER DEFAULT 0, date INTEGER,
                                  service TEXT,
                                  associated_message_type INTEGER DEFAULT 0,
                                  item_type INTEGER DEFAULT 0);
            CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER,
                                            message_date INTEGER);
            CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        """)
        self.chats, self.handles = {}, {}
        self.conn.commit()

    def chat(self, *members):
        key = tuple(members)
        if key in self.chats:
            return self.chats[key]
        cur = self.conn.execute(
            "INSERT INTO chat (guid, chat_identifier, style) VALUES (?,?,?)",
            (f"iMessage;-;{members[0]}",
             members[0] if len(members) == 1 else "chat123",
             45 if len(members) == 1 else 43))
        chat = cur.lastrowid
        for member in members:
            if member not in self.handles:
                self.handles[member] = self.conn.execute(
                    "INSERT INTO handle (id, service) VALUES (?, 'iMessage')",
                    (member,)).lastrowid
            self.conn.execute("INSERT INTO chat_handle_join VALUES (?,?)",
                              (chat, self.handles[member]))
        self.conn.commit()
        self.chats[key] = chat
        return chat

    def add(self, who, text=None, from_me=False, when=None, body=None,
            group=None):
        """A message in the 1:1 chat with `who` (or the group `group`)."""
        chat = self.chat(*(group or (who,)))
        when = time.time() + 1 if when is None else when
        date = int((when - chatdb.APPLE_EPOCH) * 1e9)
        rowid = self.conn.execute(
            "INSERT INTO message (guid, text, attributedBody, handle_id, "
            "is_from_me, date, service) VALUES (?,?,?,?,?,?, 'iMessage')",
            (f"G{time.monotonic_ns()}", text, body,
             0 if from_me else self.handles[who], int(from_me), date)).lastrowid
        self.conn.execute("INSERT INTO chat_message_join VALUES (?,?,?)",
                          (chat, rowid, date))
        self.conn.commit()
        return rowid


class FakeClaude:
    """claudecode.run_text, answering by which prompt it was given."""

    def __init__(self):
        self.calls = []
        self.interpret = {"actions": [{"type": "unrelated"}], "clarify": ""}
        self.suggestion = "Job board"
        self.written = "At Xfirm I built the data pipeline for trading."

    def __call__(self, prompt, system, model="", timeout=0):
        self.calls.append((system, prompt))
        if system is replies.INTERPRET_SYSTEM:
            return json.dumps(self.interpret)
        if system is localai.SUGGEST_SYSTEM:
            return json.dumps({"suggestion": self.suggestion, "why": "guess"})
        if system is localai.INSTRUCT_SYSTEM:
            return json.dumps({"answer": self.written, "why": "as told"})
        return json.dumps({"answer": None})

    def of(self, system):
        return [p for s, p in self.calls if s is system]


@pytest.fixture
def chat(tmp_path, monkeypatch):
    fake = FakeChat(tmp_path / "chat.db")
    monkeypatch.setenv("AJAP_CHAT_DB", fake.path)
    chatdb.clear_cache()
    yield fake
    fake.conn.close()


@pytest.fixture
def osa(monkeypatch, chat):
    """Records sends, and — as Messages does — puts each sent text in the
    chat as a message from this Mac (and, for a chat with yourself, the
    received copy too)."""
    fake = FakeOsascript({"Sam Lee": SAM, "Alex Rivera": ALEX})
    real = fake.__call__

    def run(script, args, timeout):
        ok, out = real(script, args, timeout)
        if ok and script is imessage.SEND_SCRIPT:
            handle, text = args
            chat.add(handle, text, from_me=True, when=time.time())
        return ok, out
    monkeypatch.setattr(imessage, "_run_osascript", run)
    return fake


@pytest.fixture
def claude(monkeypatch):
    fake = FakeClaude()
    monkeypatch.setattr(claudecode, "available", lambda: True)
    monkeypatch.setattr(claudecode, "run_text", fake)
    return fake


def person(tmp_path, pid):
    cfg = AppConfig(person_id=pid, data_dir=str(tmp_path / pid),
                    review_base_url="http://mac.tail.ts.net:38766",
                    use_local_ai=True)
    return cfg, Store.for_config(cfg)


LISTING = {"id": "L1", "source": "test", "company": "Acme",
           "title": "SWE Intern", "url": "https://jobs.example.com/1"}


def waiting(store, listing=LISTING, status="awaiting_approval",
            question="How did you hear about us?", options=OPTIONS,
            index=7):
    """An application the walk left waiting, with one question it deferred
    (as deterministic._defer and _file_leftover record it)."""
    store.upsert_listing(listing, status)
    store.save_application(listing["id"], review_state="pending"
                           if status == "awaiting_approval" else "none")
    field = {"label": question, "kind": "select" if options else "textarea",
             "options": options, "required": True, "index": index}
    replies.defer_question(store, listing["id"], field,
                           {"page": 1, "index": index}, "We build robots.")
    context = "options: " + " | ".join(options) if options else ""
    store.add_review_item(listing["id"], f"{question} (required)", context,
                          kind="question")
    return replies._question_row(store, listing["id"], question)


def texts(osa, handle=None):
    return [t for h, t in osa.sends if handle is None or h == handle]


@pytest.fixture
def sam(tmp_path, chat, osa, claude):
    cfg, store = person(tmp_path, "me")
    row = waiting(store)
    replies.poll(cfg, store)                  # first look: start from now
    yield cfg, store, row
    store.close()


# ------------------------------------------------------ suggest and ask

def test_the_question_is_texted_with_a_suggestion_and_not_filled(sam, osa,
                                                                 claude):
    cfg, store, row = sam
    assert replies.send_questions(cfg, store) == 1
    [(handle, text)] = osa.sends
    q = replies.code(row, store)
    assert handle == SAM
    assert "AJAP — #1 Acme · SWE Intern" in text
    assert (f"{q}: How did you hear about us? (required) "
            "(LinkedIn / Referral / Job board / Other)") in text
    assert "Suggested (a guess): Job board" in text
    assert f'Reply "{q} ok"' in text
    assert "http" not in text, "no review-page link in texts"
    # A separate call from the grounded answer, with the posting in it.
    [prompt] = claude.of(localai.SUGGEST_SYSTEM)
    assert "We build robots." in prompt and "Job board" in prompt
    # Never filled silently: the question is still open, the recap unchanged.
    assert [i for i in store.review_items("L1", unresolved_only=True)
            if i["kind"] == "question"]
    assert store.application("L1")["answers"] == []
    assert replies._row(store, row["id"])["state"] == "sent"
    # Asked once.
    assert replies.send_questions(cfg, store) == 0


def test_questions_wait_until_the_application_waits(tmp_path, chat, osa,
                                                    claude):
    cfg, store = person(tmp_path, "me")
    waiting(store, status="applying")
    assert replies.send_questions(cfg, store) == 0
    store.set_status("L1", "awaiting_approval")
    assert replies.send_questions(cfg, store) == 1


def test_several_questions_go_in_one_message(tmp_path, chat, osa, claude):
    cfg, store = person(tmp_path, "me")
    waiting(store)
    waiting(store, question="Why Acme?", options=[], index=9)
    assert replies.send_questions(cfg, store) == 2
    [(_h, text)] = osa.sends
    assert "2 questions" in text and "Why Acme?" in text


def test_without_full_disk_access_the_text_points_to_the_review_page(
        tmp_path, chat, osa, claude, monkeypatch):
    monkeypatch.setattr(chatdb, "cached_access",
                        lambda *a, **k: (chatdb.DENIED, "blocked"))
    cfg, store = person(tmp_path, "me")
    waiting(store)
    replies.send_questions(cfg, store)
    [(_h, text)] = osa.sends
    assert "Reply" not in text and "AJAP on the Mac" in text
    assert "http" not in text


# ------------------------------------------------------ replies back

def test_ok_uses_the_suggestion_like_a_typed_answer(sam, chat, osa):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    q = replies.code(row, store)
    # This Mac is Donna's own Apple ID: Sam's reply arrives from her handle.
    chat.add(SAM, f"{q} ok")
    assert replies.poll(cfg, store) >= 1
    # The question is resolved and remembered, as on the review page.
    assert not [i for i in store.review_items("L1", unresolved_only=True)
                if i["kind"] == "question"]
    assert store.qa_lookup("How did you hear about us?") == "Job board"
    # The field's recap entry is what approval writes into the held tab.
    [entry] = store.application("L1")["answers"]
    assert entry == {"label": "How did you hear about us?",
                     "value": "Job board", "source": "user", "flagged": False,
                     "required": True, "field": {"page": 1, "index": 7}}
    reply = texts(osa)[-1]
    assert reply.startswith("AJAP: ✓ " + q + " saved: “Job board”")
    assert '"approve 1" to submit' in reply


def test_ajaps_own_texts_are_never_read_as_replies(sam, chat, osa, claude):
    cfg, store, row = sam
    replies.send_questions(cfg, store)       # lands in the chat as from_me
    replies.send_questions(cfg, store)
    assert replies.poll(cfg, store) == 1      # looked at, ignored
    assert len(osa.sends) == 1                # no reply to itself
    assert claude.of(replies.INTERPRET_SYSTEM) == []
    assert replies._row(store, row["id"])["state"] == "sent"
    own = texts(osa)[0]
    assert replies.handle_message(cfg, store, {"text": own, "is_from_me": True,
                                               "when": time.time() + 5}) is None
    # Safety net: its own text even arriving from the person's handle.
    assert replies.handle_message(cfg, store, {"text": own, "is_from_me": False,
                                               "sender": SAM,
                                               "when": time.time() + 6}) is None


def test_each_reply_is_handled_once(sam, chat, osa):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    chat.add(SAM, f"Q{row['id']} ok")
    replies.poll(cfg, store)
    sent = len(osa.sends)
    # Only the confirmation it sent (this Mac's own outgoing row).
    assert replies.poll(cfg, store) == 1
    assert len(osa.sends) == sent
    last = int(replies._meta(store, "imessage_last_rowid"))
    assert last == chat.conn.execute("SELECT MAX(ROWID) FROM message"
                                     ).fetchone()[0]


def test_history_before_the_first_look_is_ignored(tmp_path, chat, osa, claude):
    cfg, store = person(tmp_path, "me")
    row = waiting(store)
    replies.send_questions(cfg, store)
    chat.add(SAM, f"Q{row['id']} ok")
    assert replies.poll(cfg, store) == 0      # first look only sets the mark
    assert replies._row(store, row["id"])["state"] == "sent"


def test_a_reply_older_than_the_question_is_not_applied(sam, chat, osa):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    chat.add(SAM, f"Q{row['id']} ok",
             when=time.time() - 3600)
    replies.poll(cfg, store)
    assert replies._row(store, row["id"])["state"] == "sent"


def test_a_reply_only_in_attributed_body_is_read(sam, chat, osa):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    chat.add(SAM, None, body=body_blob(f"Q{row['id']} ok"))
    replies.poll(cfg, store)
    assert store.qa_lookup("How did you hear about us?") == "Job board"


def test_attributed_body_decoding():
    assert chatdb.decode_attributed_body(body_blob("Q12 ok")) == "Q12 ok"
    long = "x" * 300
    assert chatdb.decode_attributed_body(body_blob(long)) == long
    assert chatdb.decode_attributed_body(b"") is None
    assert chatdb.decode_attributed_body(b"no string here") is None


# ------------------------------------------------------ per person

def test_each_person_is_asked_and_heard_in_their_own_chat(tmp_path, chat, osa,
                                                           claude):
    me, me_store = person(tmp_path, "me")
    alex, alex_store = person(tmp_path, "alex")
    mine = waiting(me_store)
    his = waiting(alex_store, listing=dict(LISTING, id="M1", company="Globex",
                                            url="https://jobs.example.com/m"))
    for cfg, store in ((me, me_store), (alex, alex_store)):
        replies.poll(cfg, store)
        replies.send_questions(cfg, store)
    assert [h for h, _t in osa.sends] == [SAM, ALEX]
    assert "Globex" in texts(osa, ALEX)[0]

    # This Mac's own outgoing row in his chat is never a reply.
    chat.add(ALEX, f"Q{his['id']} LinkedIn", from_me=True)
    # Alex's reply arrives as an ordinary incoming message.
    chat.add(ALEX, f"Q{his['id']} referral")
    claude.interpret = {"actions": [{"type": "answer", "item": f"Q{his['id']}",
                                     "text": "referral"}]}
    # A group chat with Alex is never read.
    chat.add(ALEX, f"Q{his['id']} Other", group=(ALEX, "+15559999999"))
    replies.poll(me, me_store)
    replies.poll(alex, alex_store)
    assert alex_store.qa_lookup("How did you hear about us?") == "Referral"
    assert me_store.qa_lookup("How did you hear about us?") is None
    assert replies._row(me_store, mine["id"])["state"] == "sent"
    # The old code he typed still works; the answer names the new one.
    assert texts(osa, ALEX)[-1].startswith("AJAP: ✓ 1a saved")


def test_unrelated_chat_with_alex_is_ignored(tmp_path, chat, osa, claude):
    cfg, store = person(tmp_path, "alex")
    row = waiting(store)
    replies.poll(cfg, store)
    replies.send_questions(cfg, store)
    chat.add(ALEX, "want to get lunch tomorrow?")
    replies.poll(cfg, store)
    [prompt] = claude.of(replies.INTERPRET_SYSTEM)
    assert "<<<\nwant to get lunch tomorrow?\n>>>" in prompt
    assert len(osa.sends) == 1                  # nothing texted back
    assert replies._row(store, row["id"])["state"] == "sent"


def test_nothing_pending_means_nothing_is_read(tmp_path, chat, osa, claude):
    cfg, store = person(tmp_path, "alex")
    cfg.imessage_assistant = "off"
    replies.poll(cfg, store)
    chat.add(ALEX, "Q1 ok")
    replies.poll(cfg, store)
    assert claude.calls == [] and osa.sends == []


# ------------------------------------------------------ understanding

def _items(store, at=None):
    return replies.pending_items(store, at=(at or time.time()) + 5)


def test_plain_commands_parse_without_claude(sam):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    items = _items(store)
    q = replies.code(row, store)
    for text, kind in ((f"{q} ok", "use_suggestion"),
                       (f"q{row['id']} yes", "use_suggestion"),
                       (f"Q {row['id']}: use it", "use_suggestion"),
                       (f"{q} skip", "skip")):
        [action] = replies.strict_parse(text, items)
        assert action["type"] == kind and action["item"] == q, text
    assert replies.strict_parse(f"{q} talk about my robotics lab", items) \
        is None                                  # for Claude to read
    assert replies.strict_parse("hello", items) is None
    [loose] = replies.strict_parse(f"{q} Referral", items, loose=True)
    assert loose == {"type": "answer", "item": q, "text": "Referral"}
    [unknown] = replies.strict_parse("Q99999 ok", items)
    assert unknown["type"] == "unknown_code"


def test_choice_matching():
    assert replies.choose_option("job board", OPTIONS) == "Job board"
    assert replies.choose_option("2", OPTIONS) == "Referral"
    assert replies.choose_option("a referral from a friend", OPTIONS) == \
        "Referral"
    assert replies.choose_option("carrier pigeon", OPTIONS) is None


def test_an_answer_that_is_not_an_option_asks_again(sam, chat, osa, claude):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    q = replies.code(row, store)
    claude.interpret = {"actions": [{"type": "answer", "item": q,
                                     "text": "carrier pigeon"}]}
    chat.add(SAM, f"{q} carrier pigeon")
    replies.poll(cfg, store)
    assert replies._row(store, row["id"])["state"] == "sent"
    assert "isn't one of the options" in texts(osa)[-1]


def test_an_instruction_writes_the_answer_and_texts_it_back(tmp_path, chat,
                                                            osa, claude):
    cfg, store = person(tmp_path, "me")
    row = waiting(store, question="Tell us about a project", options=[])
    replies.poll(cfg, store)
    replies.send_questions(cfg, store)
    q = replies.code(row, store)
    claude.interpret = {"actions": [{
        "type": "instruct", "item": q,
        "instruction": "talk about my work at xfirm"}]}
    chat.add(SAM, f"for {q.lower()} rtalk about my work at xxx firm",
             from_me=False)
    replies.poll(cfg, store)
    [prompt] = claude.of(localai.INSTRUCT_SYSTEM)
    assert "talk about my work at xfirm" in prompt
    assert store.application("L1")["answers"][0]["value"] == claude.written
    reply = texts(osa)[-1]
    assert f"✓ {q} → “{claude.written}” — reply to change it." in reply


def test_an_unclear_reply_gets_the_question_back(sam, chat, osa, claude):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    claude.interpret = {"actions": [{"type": "unclear"}],
                        "clarify": "Which question is that for?"}
    chat.add(SAM, "the second one")
    replies.poll(cfg, store)
    assert texts(osa)[-1] == "AJAP: Which question is that for?"
    assert replies._row(store, row["id"])["state"] == "sent"


def test_with_claude_down_plain_answers_still_work(sam, chat, osa,
                                                   monkeypatch):
    cfg, store, row = sam
    replies.send_questions(cfg, store)

    def down(*a, **k):
        raise RuntimeError("the `claude` CLI is not installed")
    monkeypatch.setattr(claudecode, "run_text", down)
    chat.add(SAM, f"Q{row['id']} Referral")
    replies.poll(cfg, store)
    assert store.qa_lookup("How did you hear about us?") == "Referral"


def test_skip_leaves_it_for_the_review_page(sam, chat, osa):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    chat.add(SAM, f"Q{row['id']} skip")
    replies.poll(cfg, store)
    assert replies._row(store, row["id"])["state"] == "skipped"
    assert [i for i in store.review_items("L1", unresolved_only=True)
            if i["kind"] == "question"]
    assert "left blank for you" in texts(osa)[-1]


# ------------------------------------------------------ approving

def _approvable(sam, osa):
    cfg, store, row = sam
    replies.send_questions(cfg, store)
    line = replies.approval_line(cfg, store, "L1")
    assert line == 'Reply "approve 1" to submit it, or "skip 1".'
    return cfg, store, "1"


def test_approve_goes_through_the_review_page_action(sam, chat, osa,
                                                     monkeypatch):
    cfg, store, a = _approvable(sam, osa)
    store.set_answers("L1", [{"label": "Name", "value": "Sam",
                              "source": "profile", "remember": True}])
    calls = []
    real = webreview.apply_action

    def spy(cfg_, store_, app, fields):
        calls.append(fields)
        return real(cfg_, store_, app, fields)
    monkeypatch.setattr(webreview, "apply_action", spy)
    chat.add(SAM, f"approve {a}")
    replies.poll(cfg, store)
    [fields] = calls
    app = store.application("L1")
    assert fields["action"] == ["approve"]
    assert app["review_state"] == "approved" and app["approved_at"]
    assert app["answers"][0]["remember"] is True     # nothing edited by the way
    assert f"✓ #{a} approved" in texts(osa)[-1]


def test_approve_is_refused_when_the_page_would_refuse_it(sam, chat, osa):
    cfg, store, a = _approvable(sam, osa)
    store.save_application("L1", review_state="submitting")
    chat.add(SAM, f"{a} approve")
    replies.poll(cfg, store)
    assert store.application("L1")["review_state"] == "submitting"


def test_a_vague_approval_asks_which_one(sam, chat, osa, claude):
    cfg, store, a = _approvable(sam, osa)
    other = dict(LISTING, id="L2", company="Globex",
                 url="https://jobs.example.com/2")
    store.upsert_listing(other, "awaiting_approval")
    store.save_application("L2", review_state="pending")
    replies.approval_line(cfg, store, "L2")
    claude.interpret = {"actions": [{"type": "approve", "item": a,
                                     "confidence": "high"}]}
    chat.add(SAM, "yes submit it")
    replies.poll(cfg, store)
    assert store.application("L1")["review_state"] == "pending"
    assert f'reply "approve {a}"' in texts(osa)[-1]


def test_a_low_confidence_approval_is_not_acted_on(sam, chat, osa, claude):
    cfg, store, a = _approvable(sam, osa)
    claude.interpret = {"actions": [{"type": "approve", "item": a,
                                     "confidence": "low"}]}
    chat.add(SAM, "i guess acme is fine to submit?")
    replies.poll(cfg, store)
    assert store.application("L1")["review_state"] == "pending"


def test_accepting_a_suggestion_never_approves(sam, chat, osa, claude):
    cfg, store, a = _approvable(sam, osa)
    row = replies._question_row(store, "L1", "How did you hear about us?")
    claude.interpret = {"actions": [
        {"type": "use_suggestion", "item": f"Q{row['id']}"},
        {"type": "approve", "item": a, "confidence": "high"}]}
    chat.add(SAM, "looks good")
    replies.poll(cfg, store)
    assert store.application("L1")["review_state"] == "pending"


# ------------------------------------------------------ codes, resuming

def test_a_sign_in_code_by_reply(tmp_path, chat, osa, claude):
    cfg, store = person(tmp_path, "alex")
    store.upsert_listing(LISTING, "needs_review")
    store.add_review_item("L1", "Code", "", kind="sms")
    replies.poll(cfg, store)
    assert imessage.send_auth_request(cfg, store, "L1")
    [item] = store.review_items("L1", unresolved_only=True)
    c = replies.item_code(store, "C", "L1", str(item["id"]))
    assert c["state"] == "sent"
    assert 'Reply "1 <code>"' in texts(osa, ALEX)[0]
    assert texts(osa, ALEX)[0].startswith("AJAP — #1 Acme")
    chat.add(ALEX, "1 123456")
    replies.poll(cfg, store)
    item = store.review_item(item["id"])
    assert item["auth_state"] == "provided" and item["answer"] == "123456"
    assert "code received" in texts(osa, ALEX)[-1]


def test_a_parked_walk_carries_on_once_answered(tmp_path, chat, osa, claude):
    cfg, store = person(tmp_path, "me")
    row = waiting(store, status="needs_review")
    replies.poll(cfg, store)
    replies.send_questions(cfg, store)

    class Ctl:
        resumed = []

        def resume_application(self, lid):
            self.resumed.append(lid)
    ctl = Ctl()
    chat.add(SAM, f"Q{row['id']} ok")
    replies.poll(cfg, store, controller=ctl)
    assert ctl.resumed == ["L1"]
    assert "carrying on" in texts(osa)[-1]


# ------------------------------------------------------ the review page

def test_a_typed_review_page_answer_uses_the_same_path(tmp_path, chat, osa,
                                                       claude):
    cfg, store = person(tmp_path, "me")
    row = waiting(store)
    app = store.application("L1")
    [item] = [i for i in store.review_items("L1") if i["kind"] == "question"]
    fields = webreview.untouched_form(app)
    fields.update(action=["save"], **{f"q{item['id']}": ["Other"]})
    assert webreview.apply_action(cfg, store, app, fields) == "saved"
    assert replies._row(store, row["id"])["state"] == "answered"
    assert store.application("L1")["answers"][0]["value"] == "Other"
    assert replies.send_questions(cfg, store) == 0      # not texted about


# ------------------------------------------------------ recording (walk)

def test_the_walk_records_questions_but_not_blank_on_purpose_ones(tmp_path):
    from ajap.deterministic import AutofillAgent
    cfg, store = person(tmp_path, "me")
    cfg.use_local_ai = False
    agent = AutofillAgent(store, cfg, bridge=object())
    listing = {"id": "L1"}
    assert not agent._answer_leftover(
        listing, {"label": "Pronouns", "leave_blank": True, "index": 3}, 1)
    assert not agent._answer_leftover(
        listing, {"label": "Why us?", "kind": "textarea", "index": 4,
                  "required": True}, 2)
    rows = replies._rows(store, "SELECT * FROM msg_items")
    assert [r["label"] for r in rows] == ["Why us?"]
    assert json.loads(rows[0]["field"])["locator"] == {"page": 2, "index": 4}


# ------------------------------------------------------ Full Disk Access

def test_full_disk_access_denied_is_detected(chat, monkeypatch, caplog):
    def refuse(path):
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(chatdb, "_connect", refuse)
    status, _detail = chatdb.access()
    assert status == chatdb.DENIED
    chatdb.clear_cache()

    rows = []
    doctor._check_replies(AppConfig(), lambda s, n, d="", f="":
                          rows.append((s, n, d, f)))
    [(status, name, detail, fix)] = rows
    assert status == "fail" and "Full Disk Access" in detail + fix
    assert "Privacy & Security" in fix

    check = readiness.replies_check(AppConfig())
    assert check.status == "warn" and "Full Disk Access" in check.detail

    cfg = AppConfig(person_id="me")
    store = Store(db_path=str(chat.path) + ".ajap.db")
    with caplog.at_level(logging.WARNING, logger="ajap.replies"):
        assert replies.poll(cfg, store) == 0
        assert replies.poll(cfg, store) == 0
    warned = [r for r in caplog.records if "Full Disk Access" in r.getMessage()]
    assert len(warned) == 1                      # said once, not every poll
    store.close()


def test_a_missing_chat_db_is_not_a_permission_problem(tmp_path, monkeypatch):
    monkeypatch.setenv("AJAP_CHAT_DB", str(tmp_path / "nope.db"))
    assert chatdb.access()[0] == chatdb.MISSING


def test_a_readable_chat_db_is_ok_and_no_message_is_read(chat):
    assert chatdb.access() == (chatdb.OK, chat.path)
    rows = []
    doctor._check_replies(AppConfig(), lambda s, n, d="", f="":
                          rows.append(s))
    assert rows == ["ok"]


def test_handles_compare_across_formats():
    assert chatdb.normalize_handle("(555) 123-0000") == \
        chatdb.normalize_handle("+15551230000")
    assert chatdb.normalize_handle("Alex@iCloud.example") == ALEX


# ------------------------------------------------------ the thread

def test_the_controller_runs_the_reply_service_per_person(tmp_path,
                                                          monkeypatch):
    from ajap.controller import Controller
    seen = []
    monkeypatch.setattr(replies, "AUTO_START", True)
    monkeypatch.setattr(replies, "service",
                        lambda cfg, store, controller=None:
                        seen.append((cfg.person_id, controller)))
    cfg = AppConfig(person_id="alex", data_dir=str(tmp_path / "alex"),
                    enable_autofill_bridge=False)
    Store.for_config(cfg).close()          # an existing database, as in use
    ctl = Controller(lambda: None, lambda: None, cfg=cfg, make_bridge=False)
    try:
        ctl.start_review_service()
        deadline = time.time() + 5
        while not seen and time.time() < deadline:
            time.sleep(0.05)
        assert seen and seen[0] == ("alex", ctl)
        assert ctl._messages_thread.name == "ajap-messages-alex"
    finally:
        ctl.shutdown()
    ctl._messages_thread.join(5)
    assert not ctl._messages_thread.is_alive()


def test_no_reply_thread_when_messages_is_not_the_channel(tmp_path,
                                                         monkeypatch):
    from ajap.controller import Controller
    monkeypatch.setattr(replies, "AUTO_START", True)
    cfg = AppConfig(notify_channel="off", data_dir=str(tmp_path / "x"),
                    enable_autofill_bridge=False)
    ctl = Controller(lambda: None, lambda: None, cfg=cfg, make_bridge=False)
    try:
        ctl.start_review_service()
        assert getattr(ctl, "_messages_thread", None) is None
    finally:
        ctl.shutdown()


def test_a_suggestion_is_held_to_the_options(claude):
    answerer = localai.LocalAnswerer(resume_text="Robotics lab")
    field = {"label": "How did you hear about us?", "options": OPTIONS}
    claude.suggestion = "carrier pigeon"
    assert answerer.suggest(field) is None
    claude.suggestion = "job board"
    assert answerer.suggest(field)["suggestion"] == "Job board"
    claude.suggestion = None
    assert answerer.suggest({"label": "Visa status"}) is None
