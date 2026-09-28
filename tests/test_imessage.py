"""The Messages (iMessage) channel: contact lookup, sending, routing.

osascript is never run for real here — conftest blocks it for every test,
and these tests replace it with a recorder. No message is ever sent.
"""
import pytest

from ajap import imessage, notify, people, tailscale
from ajap.config import AppConfig

from .pipeline_fakes import FakeMailer, install, make_controller

# The real runner, captured at import (before conftest blocks it per test).
REAL_RUN = imessage._run_osascript

LISTING = {"id": "L1", "source": "test", "company": "Acme Robotics",
           "title": "Robotics Intern", "url": "https://jobs.example.com/1",
           "location": "Boston, MA"}


class FakeOsascript:
    """Stands in for imessage._run_osascript: answers lookups from a
    phonebook and records sends."""

    def __init__(self, phonebook=None, send_ok=True):
        self.phonebook = phonebook or {}
        self.send_ok = send_ok
        self.lookups, self.sends = [], []

    def __call__(self, script, args, timeout):
        if script is imessage.LOOKUP_SCRIPT:
            self.lookups.append(args[0])
            return True, self.phonebook.get(args[0], "")
        assert script is imessage.SEND_SCRIPT
        self.sends.append(tuple(args))
        return (True, "sent") if self.send_ok else (False, "Messages said no")


@pytest.fixture
def osa(monkeypatch):
    fake = FakeOsascript({"Sam Lee": "+15551230000",
                          "Alex Rivera": "alex@icloud.example"})
    monkeypatch.setattr(imessage, "_run_osascript", fake)
    monkeypatch.setattr(tailscale, "status",
                        lambda refresh=False: {"ip": None, "dns_name": None})
    return fake


@pytest.fixture
def app_store(store):
    store.upsert_listing(LISTING, "awaiting_approval")
    store.save_application("L1", cover_letter="Dear team", review_state="pending")
    store.set_answers("L1", [
        {"label": "Address", "value": "1 Secret Lane", "source": "profile",
         "flagged": False, "required": True}])
    store.add_review_item("L1", "Solve the CAPTCHA", kind="captcha")
    return store


def cfg_for(person_id="me", **kw):
    base = dict(review_base_url="http://mac.tail.ts.net:38766",
                person_id=person_id)
    base.update(kw)
    return AppConfig(**base)


# ------------------------------------------------------------ the argv rule

def test_script_values_go_in_as_argv_never_into_the_source(monkeypatch):
    seen = []

    class Done:
        returncode, stdout, stderr = 0, "ok\n", ""

    def run(argv, **kw):
        seen.append(argv)
        return Done()
    # The real runner, over a fake subprocess.run: nothing is executed.
    monkeypatch.setattr(imessage.subprocess, "run", run)
    monkeypatch.setattr(imessage, "osascript_path", lambda: "/usr/bin/osascript")
    nasty = '"; do shell script "rm -rf ~" --'
    ok, out = REAL_RUN(imessage.SEND_SCRIPT,
                                      ["+1555", "-e " + nasty], 5)
    assert ok and out == "ok"
    argv = seen[0]
    assert argv[0] == "/usr/bin/osascript"
    assert argv[-3:] == ["ajap", "+1555", "-e " + nasty]
    script = "\n".join(argv[i + 1] for i, a in enumerate(argv[:-3])
                       if a == "-e")
    assert script == imessage.SEND_SCRIPT
    assert nasty not in script and "+1555" not in script
    assert "on run argv" in imessage.LOOKUP_SCRIPT


def test_a_timeout_is_reported_not_raised(monkeypatch):
    def run(argv, **kw):
        raise imessage.subprocess.TimeoutExpired(argv, 20)
    monkeypatch.setattr(imessage.subprocess, "run", run)
    monkeypatch.setattr(imessage, "osascript_path", lambda: "/usr/bin/osascript")
    ok, out = REAL_RUN(imessage.LOOKUP_SCRIPT, ["X"], 20)
    assert not ok and "timed out" in out


# ------------------------------------------------------------ who

def test_default_contacts_per_person():
    assert imessage.contact_for(cfg_for("me")) == "Sam Lee"
    assert imessage.contact_for(cfg_for("alex")) == "Alex Rivera"
    assert imessage.contact_for(AppConfig()) == "Sam Lee"   # single person
    assert imessage.contact_for(cfg_for("alex", imessage_contact="Mom")) == "Mom"


def test_people_json_without_the_fields_gets_the_defaults():
    me = people.Person.from_json({"id": "me"})
    alex = people.Person.from_json({"id": "alex", "email_enabled": False})
    assert (me.notify_channel, me.imessage_contact) == ("imessage", "Sam Lee")
    assert alex.imessage_contact == "Alex Rivera"
    cfg = alex.config(AppConfig())
    assert cfg.notify_channel == "imessage"
    assert cfg.imessage_contact == "Alex Rivera"


def test_contact_is_looked_up_once_then_cached(osa):
    cfg = cfg_for("alex")
    assert imessage.resolve_handle(cfg) == ("alex@icloud.example", "contact", "")
    assert imessage.resolve_handle(cfg)[0] == "alex@icloud.example"
    assert osa.lookups == ["Alex Rivera"]


def test_falls_back_to_the_typed_handle(osa):
    cfg = cfg_for("me", imessage_contact="Nobody Here",
                  imessage_handle="+15559990000")
    assert imessage.resolve_handle(cfg) == ("+15559990000", "handle", "")


def test_no_contact_and_no_handle_sends_nothing(osa):
    ok, detail = imessage.send_text(cfg_for("me", imessage_contact="Nobody"),
                                    "hi")
    assert not ok and "Nobody" in detail and osa.sends == []


def test_blocked_contacts_access_is_reported(no_real_messages):
    handle, how, error = imessage.resolve_handle(cfg_for("me"))
    assert handle == "" and "blocked" in error


# ------------------------------------------------------------ what

def test_recap_goes_to_the_persons_contact(osa, app_store):
    assert imessage.send_recap(cfg_for("me"), app_store, "L1") is True
    [(handle, text)] = osa.sends
    assert handle == "+15551230000"
    # No review-page link by default: the page is on the Mac, not the phone.
    assert "http" not in text and "Review" not in text
    assert "Acme Robotics: Robotics Intern" in text
    assert "Needs you at the Mac: Solve the CAPTCHA." in text
    assert "1 Secret Lane" not in text
    assert app_store.application("L1")["emailed_at"]


def test_recap_links_only_when_asked_for(osa, app_store):
    assert imessage.send_recap(cfg_for("me", text_review_links=True),
                               app_store, "L1") is True
    [(_handle, text)] = osa.sends
    token = app_store.application("L1")["review_token"]
    assert f"http://mac.tail.ts.net:38766/app/{token}" in text
    assert "Robotics Intern at Acme Robotics" in text


def test_no_text_carries_a_review_link(osa, app_store):
    cfg = cfg_for("me")
    app_store.add_review_item("L1", "Enter the code", kind="verify")
    imessage.send_recap(cfg, app_store, "L1")
    imessage.send_auth_request(cfg, app_store, "L1")
    imessage.send_test(cfg)
    app_store.set_status("L1", "needs_review")
    imessage.send_digest(cfg, app_store)
    assert len(osa.sends) == 4
    for _handle, text in osa.sends:
        assert "http" not in text and "127.0.0.1" not in text, text


def test_recap_waits_for_the_digest_in_when_waiting_mode(osa, app_store):
    assert not imessage.send_recap(cfg_for(email_mode="when_waiting"),
                                   app_store, "L1")
    assert osa.sends == []


def test_a_failed_send_is_false_and_unmarked(monkeypatch, app_store):
    fake = FakeOsascript({"Sam Lee": "+1"}, send_ok=False)
    monkeypatch.setattr(imessage, "_run_osascript", fake)
    assert imessage.send_recap(cfg_for(), app_store, "L1") is False
    assert not app_store.application("L1")["emailed_at"]


def test_digest(osa, app_store):
    app_store.set_status("L1", "needs_review")
    assert imessage.send_digest(cfg_for("alex"), app_store) is True
    [(handle, text)] = osa.sends
    assert handle == "alex@icloud.example" and "waiting on you" in text


def test_long_text_is_cut(osa):
    imessage.send_text(cfg_for(), "x" * 5000)
    assert len(osa.sends[0][1]) == imessage.MAX_CHARS


def test_send_test_names_the_recipient(osa):
    ok, message = imessage.send_test(cfg_for("alex"))
    assert ok and "Alex Rivera" in message and len(osa.sends) == 1


# ------------------------------------------------------------ routing

def test_channel_choice():
    assert notify.channel(AppConfig()) == "imessage"
    assert notify.channel(AppConfig(notify_channel="email")) == ""
    assert notify.channel(AppConfig(notify_channel="email",
                                    email_enabled=True)) == "email"
    assert notify.channel(AppConfig(notify_channel="off",
                                    email_enabled=True)) == ""


def test_controller_sends_through_messages_not_email(monkeypatch, tmp_path,
                                                     store):
    messages, mail = FakeMailer(), FakeMailer()
    install(monkeypatch, "imessage", messages)
    install(monkeypatch, "mailer", mail)
    ctl = make_controller(monkeypatch, tmp_path, store, None,
                          notify_channel="imessage", email_enabled=True)
    ctl._send_recap(store, "L1")
    assert messages.sent == ["L1"] and mail.sent == []

    ctl.cfg.notify_channel = "email"
    ctl._send_recap(store, "L1")
    assert mail.sent == ["L1"]

    ctl.cfg.notify_channel = "off"
    ctl._send_recap(store, "L1")
    assert messages.sent == ["L1"] and mail.sent == ["L1"]


def test_controller_digest_when_waiting_via_messages(monkeypatch, tmp_path,
                                                     store):
    messages = FakeMailer()
    install(monkeypatch, "imessage", messages)
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, None, events,
                          notify_channel="imessage", email_mode="when_waiting")
    ctl._start_waiting(store)
    assert messages.digests == 1
    assert any("messaged a digest" in (e.get("message") or "")
               for e in events)


# ------------------------------------------------------------ doctor

def _doctor_rows(cfg):
    from ajap import doctor
    rows = []
    doctor._check_messages(cfg, lambda s, n, d="", f="": rows.append((s, n, d)))
    # The reply check (Full Disk Access) has tests of its own (test_replies).
    return [r for r in rows if r[1] != "message replies"]


def test_doctor_resolves_the_contact_without_sending(osa):
    [(status, name, detail)] = _doctor_rows(cfg_for("alex"))
    assert status == "ok" and "Alex Rivera" in detail
    assert osa.sends == []


def test_doctor_fails_when_nothing_resolves(no_real_messages):
    [(status, _n, detail)] = _doctor_rows(cfg_for("me"))
    assert status == "fail" and "Sam Lee" in detail


def test_doctor_warns_when_falling_back(no_real_messages):
    [(status, _n, _d)] = _doctor_rows(cfg_for("me", imessage_handle="+1"))
    assert status == "warn"


def test_doctor_skips_messages_on_email(osa):
    assert _doctor_rows(cfg_for(notify_channel="email",
                                email_enabled=True)) == []


def test_a_not_running_app_is_started_hidden_and_retried(monkeypatch):
    calls, launched = [], []
    replies = iter([(False, "100:134: execution error: Contacts got an error: "
                            "Application isn’t running. (-600)"),
                    (True, "+15105550100")])
    monkeypatch.setattr(imessage, "_run_osascript",
                        lambda script, args, timeout: calls.append(args) or next(replies))
    monkeypatch.setattr(imessage, "_launch_hidden", launched.append)
    assert imessage.lookup_contact("Alex Rivera") == ("+15105550100", "")
    assert launched == ["Contacts"] and len(calls) == 2
