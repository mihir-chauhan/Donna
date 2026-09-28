"""Recap emails: content, privacy, and SMTP handling (no network)."""
import smtplib

import pytest

from ajap import mailer, tailscale
from ajap.config import AppConfig

LISTING = {"id": "L1", "source": "test", "company": "Acme Robotics",
           "title": "Robotics Intern", "url": "https://jobs.example.com/1",
           "location": "Boston, MA"}


class FakeSMTP:
    """Records the conversation instead of speaking SMTP."""
    instances = []
    fail_login = False

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port
        self.calls, self.sent = [], []
        FakeSMTP.instances.append(self)

    def ehlo(self):
        self.calls.append("ehlo")

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))
        if FakeSMTP.fail_login:
            raise smtplib.SMTPAuthenticationError(535, b"bad credentials")

    def send_message(self, message):
        self.sent.append(message)

    def quit(self):
        self.calls.append("quit")


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch):
    FakeSMTP.instances, FakeSMTP.fail_login = [], False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(tailscale, "status",
                        lambda refresh=False: {"ip": None, "dns_name": None})
    return FakeSMTP


@pytest.fixture
def mail_cfg():
    return AppConfig(email_enabled=True, smtp_user="me@gmail.com",
                     smtp_password="app-pass", notify_email="",
                     review_base_url="http://mac.tail.ts.net:38766")


@pytest.fixture
def app_store(store):
    store.upsert_listing(LISTING, "awaiting_approval")
    store.save_application("L1", cover_letter="Dear Hiring Team,\n\n" +
                           "word " * 120, review_state="pending")
    store.set_answers("L1", [
        {"label": "Address", "value": "1 Secret Lane", "source": "profile",
         "flagged": False, "required": True},
        {"label": "Gender", "value": "Female", "source": "profile",
         "flagged": False, "required": False},
        {"label": "Why us?", "value": "Robots.", "source": "model",
         "flagged": True, "required": True},
        {"label": "Portfolio", "value": "", "source": "model",
         "flagged": True, "required": True},
    ])
    store.add_review_item("L1", "Solve the CAPTCHA", kind="captcha")
    store.add_review_item("L1", "Favourite colour?", kind="question")
    return store


def body_of(message, subtype):
    return message.get_body(preferencelist=(subtype,)).get_content()


def test_send_recap(mail_cfg, app_store, fake_smtp):
    assert mailer.send_recap(mail_cfg, app_store, "L1") is True
    smtp = fake_smtp.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.gmail.com", 587)
    assert smtp.calls[:4] == ["ehlo", "starttls", "ehlo",
                              ("login", "me@gmail.com", "app-pass")]
    message = smtp.sent[0]
    assert message["Subject"] == \
        "Needs you at the Mac: Robotics Intern at Acme Robotics"
    assert message["To"] == "me@gmail.com"      # notify_email blank
    token = app_store.application("L1")["review_token"]
    link = f"http://mac.tail.ts.net:38766/app/{token}"
    text, page = body_of(message, "plain"), body_of(message, "html")
    for body in (text, page):
        assert link in body
        assert "Solve the CAPTCHA" in body
        assert "2 flagged" in body
        assert "1 Secret Lane" not in body and "Female" not in body
    assert "Review &amp; approve" in page
    assert "1 required question(s) still empty" in text
    assert "Favourite colour?" not in text       # only blockers are listed
    assert app_store.application("L1")["emailed_at"]


def test_recap_goes_to_notify_email(mail_cfg, app_store, fake_smtp):
    mail_cfg.notify_email = "phone@example.com"
    mailer.send_recap(mail_cfg, app_store, "L1")
    assert fake_smtp.instances[0].sent[0]["To"] == "phone@example.com"


def test_recap_escapes_html(mail_cfg, store, fake_smtp):
    store.upsert_listing({**LISTING, "id": "L2", "url": "https://x/2",
                          "company": "<script>alert(1)</script>"}, "queued")
    store.save_application("L2", review_state="pending")
    assert mailer.send_recap(mail_cfg, store, "L2")
    page = body_of(fake_smtp.instances[0].sent[0], "html")
    assert "<script>" not in page and "&lt;script&gt;" in page


def test_header_injection_is_neutralised(mail_cfg, store, fake_smtp):
    store.upsert_listing({**LISTING, "id": "L3", "url": "https://x/3",
                          "title": "Intern\r\nBcc: victim@example.com"},
                         "queued")
    store.save_application("L3", review_state="pending")
    assert mailer.send_recap(mail_cfg, store, "L3")
    message = fake_smtp.instances[0].sent[0]
    assert message["Bcc"] is None
    assert "\n" not in message["Subject"]


def test_recap_not_sent_when_disabled_or_unconfigured(mail_cfg, app_store,
                                                      fake_smtp):
    mail_cfg.email_enabled = False
    assert mailer.send_recap(mail_cfg, app_store, "L1") is False
    mail_cfg.email_enabled, mail_cfg.smtp_password = True, ""
    assert mailer.send_recap(mail_cfg, app_store, "L1") is False
    assert fake_smtp.instances == []


def test_recap_for_unknown_listing(mail_cfg, store, fake_smtp):
    assert mailer.send_recap(mail_cfg, store, "nope") is False


def test_recap_never_raises(mail_cfg, app_store, monkeypatch):
    def refuse(*a, **k):
        raise ConnectionRefusedError("no route")
    monkeypatch.setattr(smtplib, "SMTP", refuse)
    assert mailer.send_recap(mail_cfg, app_store, "L1") is False
    assert not app_store.application("L1")["emailed_at"]


def test_recap_auth_failure(mail_cfg, app_store, fake_smtp):
    fake_smtp.fail_login = True
    assert mailer.send_recap(mail_cfg, app_store, "L1") is False
    assert "quit" in fake_smtp.instances[0].calls


def test_send_test(mail_cfg, fake_smtp):
    ok, message = mailer.send_test(mail_cfg)
    assert ok and "me@gmail.com" in message
    sent = fake_smtp.instances[0].sent[0]
    assert "http://mac.tail.ts.net:38766" in body_of(sent, "plain")


def test_send_test_explains_failures(mail_cfg, fake_smtp):
    fake_smtp.fail_login = True
    ok, message = mailer.send_test(mail_cfg)
    assert not ok and "App Password" in message
    ok, message = mailer.send_test(AppConfig())
    assert not ok and "not set" in message


def test_implicit_tls_port(mail_cfg, app_store, monkeypatch):
    used = []

    class FakeSSL(FakeSMTP):
        def __init__(self, host, port, timeout=None, context=None):
            super().__init__(host, port, timeout)
            used.append(self)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSSL)
    mail_cfg.smtp_port = 465
    assert mailer.send_recap(mail_cfg, app_store, "L1")
    assert "starttls" not in used[0].calls


# ------------------------------------------------------------ wave 2

def test_needs_you_recap_links_to_confirm_pages(mail_cfg, app_store, fake_smtp):
    mailer.send_recap(mail_cfg, app_store, "L1")
    message = fake_smtp.instances[0].sent[0]
    token = app_store.application("L1")["review_token"]
    base = f"http://mac.tail.ts.net:38766/app/{token}"
    text, page = body_of(message, "plain"), body_of(message, "html")
    for body in (text, page):
        assert f"{base}/at-mac" in body and f"{base}/later" in body
    assert "I&#x27;m at the Mac now" in page
    assert "Not now — come back later" in text


def test_plain_recap_has_no_presence_links(mail_cfg, app_store, fake_smtp):
    for item in app_store.review_items("L1"):
        app_store.resolve_review_item(item["id"], "done")
    mailer.send_recap(mail_cfg, app_store, "L1")
    message = fake_smtp.instances[0].sent[0]
    assert message["Subject"].startswith("Review: ")
    assert "/at-mac" not in body_of(message, "plain")


def test_per_application_mode(mail_cfg, app_store, fake_smtp):
    assert mailer.should_send_per_application(mail_cfg)
    mail_cfg.email_mode = "when_waiting"
    assert not mailer.should_send_per_application(mail_cfg)
    assert mailer.send_recap(mail_cfg, app_store, "L1") is False
    assert fake_smtp.instances == []
    mail_cfg.email_mode, mail_cfg.email_enabled = "per_application", False
    assert not mailer.should_send_per_application(mail_cfg)


def test_digest_groups_everything_waiting(mail_cfg, app_store, fake_smtp):
    other = dict(LISTING, id="L2", company="Beta Labs",
                 url="https://jobs.example.com/2")
    app_store.upsert_listing(other, "awaiting_approval")
    app_store.save_application("L2", review_state="pending")
    done = dict(LISTING, id="L3", company="Gamma", url="https://x.com/3")
    app_store.upsert_listing(done, "awaiting_approval")
    app_store.mark_submitted("L3")
    assert mailer.send_digest(mail_cfg, app_store) is True
    message = fake_smtp.instances[0].sent[0]
    assert message["Subject"] == "AJAP: 2 applications waiting on you"
    text, page = body_of(message, "plain"), body_of(message, "html")
    for body in (text, page):
        assert body.index("Needs your review") < body.index(
            "Needs you at the Mac") < body.index("Submitted (recent)")
        assert "Beta Labs" in body and "Gamma" in body
    token = app_store.application("L1")["review_token"]
    assert f"/app/{token}/at-mac" in text and f"/app/{token}/later" in text
    assert "1 Secret Lane" not in text and "Female" not in text
    assert app_store.application("L2")["emailed_at"]
    assert not app_store.application("L3")["emailed_at"]


def test_digest_not_sent_when_nothing_waits(mail_cfg, store, fake_smtp):
    assert mailer.send_digest(mail_cfg, store) is False
    mail_cfg.email_enabled = False
    assert mailer.send_digest(mail_cfg, store) is False
    assert fake_smtp.instances == []


def test_digest_never_raises(mail_cfg, app_store, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("network down")
    monkeypatch.setattr(mailer, "_send", boom)
    assert mailer.send_digest(mail_cfg, app_store) is False
