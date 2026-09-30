"""One number per job, the same in every text (ajap/jobnums.py).

Sam got a batch list numbered 1, 2 ("skip 2", "approve 1") and, for the
same jobs, AJAP texts with codes like A82, C89, Q7 — and the numbers moved.
Now a waiting job has one number: the batch list, the question / sign-in /
approval texts, the digest and the packet all show it, and a bare number in
a reply always means that job — never a msg_items row.
"""
import re
import time
import types

import pytest

from ajap import imessage, jobnums, packet, replies
from ajap.db import Store
from donna import ajap_ops

from .test_replies import (LISTING, SAM, chat, claude, osa,  # noqa: F401
                           person, texts, waiting)


def _listing(i, company):
    return dict(LISTING, id=f"L{i}", company=company,
                url=f"https://jobs.example.com/{i}")


class _KB:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


def _ops(cfg):
    """donna.ajap_ops.Ops over this person's database, without the host."""
    kb = _KB()
    host = types.SimpleNamespace(
        household=types.SimpleNamespace(require=lambda pid: types.
                                        SimpleNamespace(
                                            store=lambda: Store.for_config(
                                                cfg))),
        cfg=lambda pid: cfg, _state=lambda pid: {})
    hub = types.SimpleNamespace(kb=lambda pid: kb)
    return ajap_ops.Ops(host, hub)


# ------------------------------------------------------------ numbering

def test_numbers_are_stable_and_not_reused_too_soon(tmp_path):
    cfg, store = person(tmp_path, "me")
    now = 1_000_000.0
    for i, company in enumerate(("Globex", "Initech", "Acme")):
        store.upsert_listing(_listing(i, company), "awaiting_approval")
    assert jobnums.number(store, "L0", now=now) == 1
    assert jobnums.number(store, "L1", now=now) == 2
    # Asked again, anywhere: the same number.
    assert jobnums.number(store, "L0", now=now + 5) == 1
    assert jobnums.listing_for(store, 2, now=now) == "L1"
    # #1 is done: #2 stays #2, and a new job doesn't take #1 back yet.
    store.set_status("L0", "applied")
    assert jobnums.number(store, "L1", now=now + 10) == 2
    assert jobnums.number(store, "L2", now=now + 10) == 3
    # A late "skip 1" still names the job that was #1 (it says it's done).
    assert jobnums.listing_for(store, 1, now=now + 60) == "L0"
    assert jobnums.number(store, "L0", assign=False, now=now + 60) == 1
    # Long after, with nothing waiting, counting starts again at 1.
    store.set_status("L1", "skipped")
    store.set_status("L2", "applied")
    assert jobnums.number(store, "L2", assign=False, now=now + 20) == 3
    later = now + jobnums.REUSE_SECS + 100
    assert jobnums.listing_for(store, 1, now=later) is None
    store.upsert_listing(_listing(9, "Roverly"), "needs_review")
    assert jobnums.number(store, "L9", now=later) == 1
    store.close()


def test_a_job_that_comes_back_keeps_its_number(tmp_path):
    cfg, store = person(tmp_path, "me")
    store.upsert_listing(_listing(0, "Globex"), "awaiting_approval")
    store.upsert_listing(_listing(1, "Initech"), "needs_review")
    assert jobnums.number(store, "L0") == 1
    assert jobnums.number(store, "L1") == 2
    store.set_status("L1", "queued")            # re-filled
    store.set_status("L1", "awaiting_approval")
    assert jobnums.number(store, "L1") == 2
    # Still being filled after a reply: it keeps its number meanwhile.
    store.set_status("L1", "applying")
    assert jobnums.number(store, "L1") == 2
    store.close()


def test_letters():
    assert [jobnums.letter(i) for i in (0, 1, 25, 26)] == \
        ["a", "b", "z", "aa"]


# ------------------------------------------------------------ one number in every text

def test_every_text_about_a_job_uses_its_one_number(tmp_path, chat, osa,
                                                    claude):
    cfg, store = person(tmp_path, "me")
    # Some rows first, so row ids and job numbers differ (the old A82 / Q7).
    for i in range(5):
        replies.item_code(store, "A", f"old{i}")
    store.upsert_listing(_listing(0, "Globex"), "awaiting_approval")
    store.save_application("L0", review_state="pending")
    q = waiting(store, listing=_listing(1, "Initech"))
    replies.poll(cfg, store)
    assert jobnums.number(store, "L0") == 1

    replies.send_questions(cfg, store)
    ask = texts(osa)[-1]
    assert ask.startswith("AJAP — #2 Initech")
    assert "2a: How did you hear about us?" in ask and '"2a ok"' in ask
    assert f"Q{q['id']}" not in ask

    assert replies.approval_line(cfg, store, "L0") == \
        'Reply "approve 1" to submit it, or "skip 1".'
    recap = imessage.recap_text(cfg, store, "L0")
    assert "#1 Globex" in recap and '"approve 1"' in recap
    digest, _ = imessage.digest_text(cfg, store)
    assert "- #1 Globex" in digest and "- #2 Initech" in digest
    assert packet.build(cfg, store, "L1")["job"] == 2

    lines = _ops(cfg).pending("me").splitlines()
    assert lines[0].startswith("#1 Globex")
    assert lines[1].startswith("#2 Initech")
    for text in [ask, recap, digest] + lines:
        assert not re.search(r"\b[QCA]\d+\b", text), text
    store.close()


# ------------------------------------------------------------ replies

def _two_jobs(tmp_path, chat, osa):
    """#1 Globex waits for approval; #2 Initech has a question. The
    question's msg_items row id is 2 — the number that used to collide."""
    cfg, store = person(tmp_path, "me")
    store.upsert_listing(_listing(0, "Globex"), "awaiting_approval")
    store.save_application("L0", review_state="pending")
    replies.item_code(store, "A", "L0")               # row 1
    row = waiting(store, listing=_listing(1, "Initech"))
    assert row["id"] == 2
    replies.poll(cfg, store)
    assert jobnums.number(store, "L0") == 1
    assert jobnums.number(store, "L1") == 2
    replies.send_questions(cfg, store)
    replies.approval_line(cfg, store, "L0")
    return cfg, store, row


def _items(store):
    return replies.pending_items(store, at=time.time() + 5)


def test_skip_n_is_the_job_never_a_row(tmp_path, chat, osa, claude):
    cfg, store, row = _two_jobs(tmp_path, chat, osa)
    items = _items(store)
    # "skip 1": job #1's approval, by the plain form.
    assert replies.strict_parse("skip 1", items) == [
        {"type": "skip_application", "item": "1", "confidence": "high",
         "explicit": True}]
    assert replies.strict_parse("1 approve", items)[0]["type"] == "approve"
    assert replies.strict_parse("approve #1", items)[0]["type"] == "approve"
    # A bare 2 never finds row 2 (job #2's question): only "2a" does.
    assert replies._find(items, "2", "skip_application") is None
    assert replies._find(items, "2a", "skip")["row"]["id"] == row["id"]
    assert replies._find(items, "2", "answer")["row"]["id"] == row["id"]
    # "skip 2": job #2 has no approval here, so it isn't AJAP's to read —
    # Donna skips job #2 by the same number.
    assert replies.not_for_items("skip 2", items)
    assert replies.not_for_items("Skip 2 and don’t apply again", items)
    assert not replies.not_for_items("skip 1", items)
    assert not replies.not_for_items("2a skip", items)
    out = replies.handle_message(
        cfg, store, {"text": "skip 2", "sender": SAM,
                     "when": time.time() + 5})
    assert out is None, "left to Donna"
    assert claude.of(replies.INTERPRET_SYSTEM) == []
    assert replies._row(store, row["id"])["state"] == "sent"
    assert store.application("L0")["review_state"] == "pending"
    ops = _ops(cfg)
    assert ops.resolve("me", ["2"], store)[0] == ["L1"]
    assert ops.resolve("me", ["#1", "job 2"], store)[0] == ["L0", "L1"]
    store.close()


def test_skip_1_by_text_skips_job_1(tmp_path, chat, osa, claude):
    cfg, store, row = _two_jobs(tmp_path, chat, osa)
    chat.add(SAM, "skip 1")
    replies.poll(cfg, store)
    assert texts(osa)[-1].startswith("AJAP: ✓ #1 skipped — not applying to "
                                     "Globex")
    assert store.get_listing("L0")["status"] == "skipped"
    assert store.get_listing("L1")["status"] == "awaiting_approval"
    assert replies._row(store, row["id"])["state"] == "sent"
    store.close()


def test_question_and_code_replies_by_job_number(tmp_path, chat, osa,
                                                 claude):
    cfg, store, row = _two_jobs(tmp_path, chat, osa)
    chat.add(SAM, "2a ok")
    replies.poll(cfg, store)
    assert replies._row(store, row["id"])["answer"] == "Job board"
    assert texts(osa)[-1].startswith("AJAP: ✓ 2a saved")
    # A sign-in code for #2: "2 123456".
    store.set_status("L1", "needs_review")
    store.add_review_item("L1", "Code", "", kind="verify")
    assert imessage.send_auth_request(cfg, store, "L1")
    assert 'Reply "2 <code>"' in texts(osa)[-1]
    items = _items(store)
    assert replies.strict_parse("2 123456", items) == [
        {"type": "code", "item": "2", "code": "123456"}]
    assert replies.strict_parse("2a 150k", items, loose=True) == [
        {"type": "answer", "item": "2a", "text": "150k"}]
    store.close()


def test_old_codes_still_work(tmp_path, chat, osa, claude):
    """Texts sent before the change said A82 / Q7: those replies still land."""
    cfg, store, row = _two_jobs(tmp_path, chat, osa)
    items = _items(store)
    a = replies.item_code(store, "A", "L0")
    [act] = replies.strict_parse(f"A{a['id']} approve", items)
    assert act["type"] == "approve"
    assert replies._find(items, act["item"], "approve")["listing"]["id"] == \
        "L0"
    [act] = replies.strict_parse(f"Q{row['id']} ok", items)
    assert act == {"type": "use_suggestion", "item": "2a"}
    assert replies.strict_parse("Q999 ok", items) == [
        {"type": "unknown_code", "item": "Q999"}]
    store.close()


@pytest.mark.parametrize("text, want", [
    ("skip 2", ("skip", [2], "")),
    ("Skip 2 and don’t apply again", ("skip", [2], "and don't apply again")),
    ("approve 1 and 3", ("approve", [1, 3], "")),
    ("approve #1, #3", ("approve", [1, 3], "")),
    ("2 skip", ("skip", [2], "")),
    ("#4 approve it", ("approve", [4], "it")),
    ("don't apply to 5", ("skip", [5], "")),
    ("2a skip", None),
    ("skip 2a", None),
    ("show me 2", None),
    ("123456", None),
    ("A82 approve", None),
])
def test_job_commands(text, want):
    assert replies.job_command(text) == want


# ------------------------------------------------------------ Donna's lists

def test_numbers_after_a_history_list_are_positions_for_a_while(tmp_path):
    cfg, store = person(tmp_path, "me")
    for i, company in enumerate(("Globex", "Initech", "Acme")):
        store.upsert_listing(_listing(i, company), "awaiting_approval")
        jobnums.number(store, f"L{i}")
    ops = _ops(cfg)
    ops.remember("me", "history", ["L2"])
    assert ops.resolve("me", ["1"], store)[0] == ["L2"]
    kb = ops.hub.kb("me")
    kb.data[ajap_ops.LIST_KEY]["at"] -= ajap_ops.LIST_POSITION_SECS + 1
    assert ops.resolve("me", ["1"], store)[0] == ["L0"]
    ops.remember("me", "pending", ["L1", "L0"])     # order doesn't matter
    assert ops.resolve("me", ["1"], store)[0] == ["L0"]
    assert ops.resolve("me", ["7"], store) == ([], ["7"])
    store.close()
