"""The review packet (packet.py): a PDF of everything in an application,
texted to its person whenever the application waits on them; and the first-N
approval warm-up. osascript is always faked (conftest blocks the real one);
the PDF is really drawn and read back with pypdf."""
import http.client
import io
import os
import time

import pypdf
import pytest

from ajap import imessage, packet, replies, tailscale, webreview
from ajap.config import AppConfig
from ajap.db import Store

from .pipeline_fakes import ScriptBridge, form, listing, make_controller, posting

LETTER = ("Dear Hiring Team,\n\nI build motion planners for warehouse robots "
          "in my lab.\n\nSincerely,\nSam Lee")
ANSWERS = [
    {"label": "First Name", "value": "Sam", "source": "profile",
     "flagged": False, "required": True, "field": {"page": 1, "index": 0}},
    {"label": "Resume/CV", "value": "Sam Lee Resume.pdf",
     "source": "profile", "flagged": False, "required": True,
     "field": {"page": 1, "kind": "file"}},
    {"label": "Cover Letter", "value": LETTER, "source": "cover_letter",
     "flagged": True, "required": False, "field": {"page": 1, "kind": "file"}},
    {"label": "How did you hear about us?", "value": "LinkedIn",
     "source": "closest", "flagged": True, "required": True,
     "field": {"page": 2}},
    {"label": "Why Acme?", "value": "Your robots match my research.",
     "source": "model", "flagged": True, "required": True,
     "field": {"page": 2}},
    {"label": "Work authorization", "value": "Yes", "source": "qa",
     "flagged": False, "required": True, "field": {"page": 2}},
    {"label": "LinkedIn Profile", "value": "", "source": "profile",
     "flagged": False, "required": True, "field": {"page": 2}},
]


@pytest.fixture(autouse=True)
def no_tailscale(monkeypatch):
    monkeypatch.setattr(tailscale, "status",
                        lambda refresh=False: {"ip": None, "dns_name": None})


@pytest.fixture
def pstore(tmp_path):
    s = Store(db_path=str(tmp_path / "ajap.db"), data_dir=str(tmp_path))
    s.upsert_listing({"id": "L1", "source": "test", "company": "Acme Robotics",
                      "title": "Software Intern", "location": "Boston, MA",
                      "url": "https://boards.greenhouse.io/acme/jobs/1"},
                     "awaiting_approval")
    s.save_application("L1", answers=ANSWERS, cover_letter=LETTER,
                       review_state="pending")
    s.add_review_item("L1", "Expected salary? (required)", "free text",
                      kind="question")
    s.add_review_item("L1", "Form error: Phone is invalid", "", kind="blocker")
    s.add_review_item("L1", "Agreed on your behalf: privacy policy",
                      "ticked automatically", kind="note")
    yield s
    s.close()


def _cfg(tmp_path, **kw):
    base = dict(notify_channel="imessage", imessage_handle="+15550001111",
                imessage_contact="Sam Lee", person_id="me",
                person_name="Sam Lee", data_dir=str(tmp_path),
                review_base_url="http://mac.test:38766", submit_mode="auto")
    base.update(kw)
    return AppConfig(**base)


def _text(pdf: bytes) -> str:
    reader = pypdf.PdfReader(io.BytesIO(pdf))
    return "\n".join(page.extract_text() for page in reader.pages)


def _approved(store, n):
    for i in range(n):
        lid = f"old{i}"
        store.upsert_listing({"id": lid, "source": "test", "company": "Old",
                              "title": "Intern", "url": f"https://x/{i}"},
                             "applied")
        store.save_application(lid, review_state="submitted",
                               approved_at=time.time(),
                               submitted_at=time.time())


@pytest.fixture
def messages(monkeypatch):
    """Fake osascript: Contacts finds the handle, sends are recorded."""
    sent = {"texts": [], "files": []}

    def run(script, args, timeout):
        if script == imessage.LOOKUP_SCRIPT:
            return True, "+15550001111"
        if script == imessage.SEND_SCRIPT:
            sent["texts"].append((args[0], args[1]))
            return True, "sent"
        if script == imessage.SEND_FILE_SCRIPT:
            assert os.path.isfile(args[1]), "the staged copy exists"
            sent["files"].append((args[0], args[1]))
            return True, "sent"
        return False, "unexpected script"
    monkeypatch.setattr(imessage, "_run_osascript", run)
    return sent


# ------------------------------------------------------------ content

def test_packet_has_every_field_marked_and_the_letter(tmp_path, pstore):
    model = packet.build(_cfg(tmp_path), pstore, "L1")
    kinds = [n["kind"] for n in model["needs"]]
    # cover letter + closest + AI-written + empty required, question, error
    assert kinds.count("answer") == 4
    assert "question" in kinds and "blocker" in kinds
    assert [p for p, _ in model["pages"]] == [1, 2]
    assert model["documents"][0] == {"label": "Resume/CV",
                                     "name": "Sam Lee Resume.pdf"}
    text = _text(packet.render(model))
    for needle in ("Acme Robotics", "Software Intern", "For: Sam Lee",
                   "https://boards.greenhouse.io/acme/jobs/1",
                   "NEEDS YOU: 6 items", "REVIEW", "First Name", "Sam",
                   "from: Profile", "from: Closest match", "from: AI-written",
                   "Closest dropdown match", "AI-written - check it",
                   "Required but empty", "(left empty)",
                   "Expected salary?", "Form error: Phone is invalid",
                   "Documents uploaded", "Sam Lee Resume.pdf",
                   "I build motion planners", "Attached as a file",
                   "Agreed on your behalf", "FORM PAGE 2",
                   "Approval required: 1 of first 5",
                   "open AJAP on the Mac"):
        assert needle in text, needle
    assert "http://mac.test" not in text, "no review link unless asked for"
    linked = _text(packet.render(packet.build(
        _cfg(tmp_path, text_review_links=True), pstore, "L1")))
    assert "http://mac.test:38766/app/" in linked
    # Every field is in, in form order.
    body = text[text.index("Everything filled in"):]
    assert body.index("1. First Name") < body.index("How did you hear") \
        < body.index("LinkedIn Profile") < body.index("Documents uploaded")


def test_codes_are_shown_when_replies_are_on(tmp_path, pstore, monkeypatch):
    row = replies.item_code(pstore, "Q", "L1",
                            replies.question_key("Expected salary?"))
    pstore.conn.execute("UPDATE msg_items SET state='sent', sent_at=?, "
                        "suggestion='$40/hour' WHERE id=?",
                        (time.time(), row["id"]))
    pstore.conn.commit()
    model = packet.build(_cfg(tmp_path), pstore, "L1")
    # One number for the job: the approval is "approve 1", its question 1a.
    assert model["job"] == 1 and model["approve_code"] == "1"
    text = _text(packet.render(model))
    assert "#1" in text and "job #1" in text
    assert 'Reply "approve 1" to submit it, or "skip 1"' in text
    assert replies.code(row, pstore) == "1a"
    assert '"1a ok"' in text and "Suggested: $40/hour" in text
    assert f"Q{row['id']}" not in text


def test_nothing_flagged_says_so(tmp_path, pstore):
    pstore.save_application("L1", answers=ANSWERS[:2], cover_letter="")
    pstore.clear_review_items("L1")
    model = packet.build(_cfg(tmp_path, notify_channel="off"), pstore, "L1")
    assert model["needs"] == [] and model["approve_code"] == ""
    text = _text(packet.render(model))
    assert "Nothing flagged" in text and "REVIEW" not in text.replace(
        "REVIEW PACKET", "")
    assert "No cover letter" in text


def test_long_application_spans_pages(tmp_path, pstore):
    many = [dict(ANSWERS[4], label=f"Essay {i}", value="word " * 120,
                 field={"page": 1 + i // 10}) for i in range(40)]
    pstore.save_application("L1", answers=many)
    pdf = packet.render(packet.build(_cfg(tmp_path), pstore, "L1"))
    reader = pypdf.PdfReader(io.BytesIO(pdf))
    assert len(reader.pages) > 5
    text = _text(pdf)
    assert "Essay 0" in text and "Essay 39" in text
    assert f"page {len(reader.pages)} of {len(reader.pages)}" in text


def test_write_replaces_the_old_file(tmp_path, pstore):
    cfg = _cfg(tmp_path)
    first = packet.write(cfg, pstore, "L1")
    assert first.startswith(str(tmp_path)) and first.endswith(" - Review.pdf")
    pstore.conn.execute("UPDATE listings SET title='Robotics Intern'")
    pstore.conn.commit()
    second = packet.write(cfg, pstore, "L1")
    assert os.listdir(os.path.dirname(second)) == [os.path.basename(second)]


# ------------------------------------------------------------ delivery

def test_deliver_texts_the_packet_once_per_change(tmp_path, pstore, messages,
                                                  monkeypatch):
    monkeypatch.setattr(imessage, "ATTACH_DIR", str(tmp_path / "attach"))
    cfg = _cfg(tmp_path)
    assert packet.deliver(cfg, pstore, "L1") is True
    assert len(messages["files"]) == 1
    handle, staged = messages["files"][0]
    assert handle == "+15550001111", "only ever to the person's own handle"
    assert staged.startswith(str(tmp_path / "attach"))
    assert messages["texts"] == [], "the recap text already said it all"
    # The approve code printed in the packet can be used by a reply.
    row = replies.item_code(pstore, "A", "L1")
    assert row["state"] == "sent"

    # Same content: not sent again.
    assert packet.deliver(cfg, pstore, "L1") is False
    assert len(messages["files"]) == 1
    # Changed (a revision): sent again.
    pstore.save_application("L1", cover_letter=LETTER + "\nP.S. new")
    assert packet.deliver(cfg, pstore, "L1") is True
    assert len(messages["files"]) == 2


def test_needs_review_caption_says_why(tmp_path, pstore, messages,
                                       monkeypatch):
    monkeypatch.setattr(imessage, "ATTACH_DIR", str(tmp_path / "attach"))
    pstore.set_status("L1", "needs_review", reason="CAPTCHA on the page")
    assert packet.deliver(_cfg(tmp_path), pstore, "L1") is True
    caption = messages["texts"][-1][1]
    assert "needs you: CAPTCHA on the page" in caption
    assert "6 marked REVIEW" in caption and "Approval required" not in caption


def test_no_packet_texted_on_email_or_when_off(tmp_path, pstore, messages):
    for cfg in (_cfg(tmp_path, notify_channel="email", email_enabled=True),
                _cfg(tmp_path, review_packet=False)):
        assert packet.deliver(cfg, pstore, "L1") is False
    assert messages["files"] == [] and messages["texts"] == []
    # Email still gets the file written (for the review page download).
    assert os.listdir(packet.packet_dir("L1", str(tmp_path)))


def test_failed_send_is_retried_next_time(tmp_path, pstore, monkeypatch):
    monkeypatch.setattr(imessage, "ATTACH_DIR", str(tmp_path / "attach"))
    # conftest's blocked osascript: every send fails.
    assert packet.deliver(_cfg(tmp_path, imessage_contact="x"), pstore,
                          "L1") is False
    assert pstore.meta_get(packet.META_SENT + "L1", "") == ""


# ------------------------------------------------------------ first N

def test_warmup_counts_approved_submissions(tmp_path, pstore):
    cfg = _cfg(tmp_path, approval_warmup_count=3)
    assert packet.warmup(cfg, pstore).line() == \
        "Approval required: 1 of first 3 (0 approved so far)"
    _approved(pstore, 2)
    # Submitted without an approval (auto) does not count.
    pstore.save_application("L1", review_state="submitted")
    w = packet.warmup(cfg, pstore)
    assert (w.required, w.nth, w.total) == (True, 3, 3)
    _approved(pstore, 3)
    assert packet.warmup(cfg, pstore).required is False
    assert packet.warmup(_cfg(tmp_path, approval_warmup_count=0),
                         Store(db_path=str(tmp_path / "e.db"))).required \
        is False


def test_auto_mode_holds_the_first_applications(monkeypatch, tmp_path, store):
    events = []
    bridge = ScriptBridge([posting(), form()])
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events,
                          submit_mode="auto", approval_warmup_count=2)
    _approved(store, 1)
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    assert store.get_listing("L1")["status"] == "awaiting_approval"
    assert bridge.sent("submit") == []
    assert any("approval required: 2 of first 2" in (e.get("message") or "")
               for e in events)
    assert store.application("L1")["confident"] == 1


def test_auto_mode_submits_once_warmed_up(monkeypatch, tmp_path, store):
    bridge = ScriptBridge([posting(), form()])
    ctl = make_controller(monkeypatch, tmp_path, store, bridge,
                          submit_mode="auto", approval_warmup_count=2)
    _approved(store, 2)
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    assert store.get_listing("L1")["status"] == "applied"


def test_controller_texts_a_packet_when_parked(monkeypatch, tmp_path, store,
                                               messages):
    monkeypatch.setattr(imessage, "ATTACH_DIR", str(tmp_path / "attach"))
    bridge = ScriptBridge([posting(), form()], replay_on_arm=False)
    ctl = make_controller(monkeypatch, tmp_path, store, bridge,
                          notify_channel="imessage",
                          imessage_handle="+15550001111",
                          data_dir=str(tmp_path / "person"))
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    assert store.get_listing("L1")["status"] == "awaiting_approval"
    assert len(messages["files"]) == 1
    assert messages["files"][0][1].endswith(" - Review.pdf")


def test_recap_mentions_the_warmup(tmp_path, pstore):
    from ajap import mailer
    _subject, text, _html = mailer.build_recap(_cfg(tmp_path), pstore, "L1")
    assert "Approval required: 1 of first 5" in text


# ------------------------------------------------------------ review page

def test_review_page_links_and_serves_the_packet(tmp_path, pstore):
    password = "correct horse battery"
    cfg = AppConfig(review_password_hash=webreview.hash_password(password))
    srv = webreview.ReviewServer(cfg, store_factory=lambda: Store(
        db_path=pstore.db_path, data_dir=str(tmp_path)),
        port=0, bind_tailscale=False).start()
    try:
        from urllib.parse import urlencode

        def req(method, path, body=None, cookie=""):
            conn = http.client.HTTPConnection("127.0.0.1", srv.port,
                                              timeout=10)
            headers = {"Host": f"127.0.0.1:{srv.port}"}
            if cookie:
                headers["Cookie"] = cookie
            if body is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                headers["Origin"] = f"http://127.0.0.1:{srv.port}"
                body = urlencode(body)
            conn.request(method, path, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
            conn.close()
            return r, data

        token = pstore.application("L1")["review_token"]
        r, _ = req("GET", f"/app/{token}/packet.pdf")
        assert r.status == 303 or r.status == 302, "login first"
        r, _ = req("POST", "/login", {"password": password, "next": "/"})
        cookie = r.getheader("Set-Cookie").split(";", 1)[0]
        r, page = req("GET", f"/app/{token}", cookie=cookie)
        assert f"/app/{token}/packet.pdf" in page.decode()
        r, pdf = req("GET", f"/app/{token}/packet.pdf", cookie=cookie)
        assert r.status == 200
        assert r.getheader("Content-Type") == "application/pdf"
        assert "Acme Robotics" in _text(pdf)
        r, _ = req("GET", "/app/" + "x" * 30 + "/packet.pdf", cookie=cookie)
        assert r.status == 404
    finally:
        srv.stop()


def test_password_fields_are_never_printed(tmp_path, pstore):
    pstore.save_application("L1", answers=ANSWERS + [
        {"label": "Create a password", "value": "hunter2-secret",
         "source": "account", "flagged": False, "required": True,
         "field": {"page": 1}}])
    text = _text(packet.render(packet.build(_cfg(tmp_path), pstore, "L1")))
    assert "Create a password" in text and "hunter2-secret" not in text


def test_long_digest_goes_as_a_pdf(tmp_path, pstore, messages, monkeypatch):
    monkeypatch.setattr(imessage, "ATTACH_DIR", str(tmp_path / "attach"))
    for i in range(8):
        lid = f"W{i}"
        pstore.upsert_listing({"id": lid, "source": "test",
                               "company": f"Company {i}", "title": "Intern",
                               "url": f"https://x/{i}"}, "awaiting_approval")
        pstore.save_application(lid, answers=ANSWERS[:2],
                                review_state="pending")
    assert imessage.send_digest(_cfg(tmp_path), pstore) is True
    [(_h, text)] = messages["texts"]
    assert "9 applications waiting on you" in text
    assert "all 9 are in the PDF" in text and "http" not in text
    [(_h, staged)] = messages["files"]
    with open(staged, "rb") as fh:
        pdf = _text(fh.read())
    assert "Company 7" in pdf and "Acme Robotics" in pdf
    assert "approve" in pdf
