"""Sign-in steps finished from a phone: codes, split code boxes, passwords,
security answers — named, emailed, entered by the controller, and never leaked.

The controller tests drive the real autofill engine against `AuthBridge`, a
portal that asks for a code (or a password) before its one-page application.
"""
import logging
import re
import time

import pytest

from ajap import flow, mailer, remoteauth, webreview
from ajap import controller as controller_mod
from ajap.config import AppConfig
from ajap.db import Store

from .pipeline_fakes import kinds, listing, make_controller
from .test_webreview import (PASSWORD, Client, no_tailscale,  # noqa: F401
                             read)

URL = "https://boards.greenhouse.io/acme/jobs/1"
SITE_PASSWORD = "S3cret-Pa55word!"


# ------------------------------------------------------------ a portal

class AuthBridge:
    """The extension's side of a portal: a sign-in step, then a form.

    step: "verify_code" (a code, in `boxes` boxes) or "login".
    text: what the code page says (tells an emailed code from a texted one).
    """

    def __init__(self, step="verify_code", code="123456", boxes=1,
                 text="We emailed a 6-digit code to your address.",
                 password=SITE_PASSWORD, verify_label="Verify"):
        self.step, self.code, self.boxes = step, code, boxes
        self.text, self.password = text, password
        self.verify_label = verify_label
        self.page = step
        self.values, self.errors = {}, []
        self.calls, self.jobs = [], []
        self.alive, self.reopened, self.resent = True, 0, 0

    # -- the Python side
    def set_job(self, url, profile, **kw):
        self.jobs.append(url)

    def clear_job(self):
        pass

    def authorize_submit(self, url=""):
        return True

    def wait_for_report(self, timeout):
        return None

    def reopen(self):
        """A fresh tab: the portal shows its sign-in step again."""
        self.alive, self.page, self.values, self.errors = True, self.step, {}, []
        self.reopened += 1

    # -- the page
    def _fields(self):
        if self.page == "verify_code":
            if self.boxes == 1:
                return [{"idx": 0, "label": "Verification code", "type": "text",
                         "value": self.values.get(0, "")}]
            return [{"idx": i, "label": f"Digit {i + 1}", "type": "text",
                     "value": self.values.get(i, "")} for i in range(self.boxes)]
        if self.page == "login":
            return [{"idx": 0, "label": "Email", "type": "email", "value": ""},
                    {"idx": 1, "label": "Password", "type": "password",
                     "value": ""}]
        return [{"idx": 7, "label": "First name", "type": "text", "value": "Ada"}]

    def _state(self):
        if self.page in ("verify_code", "login"):
            controls = ([{"label": self.verify_label}, {"label": "Resend code"}]
                        if self.page == "verify_code" else [{"label": "Sign in"}])
            return {"url": URL + "/" + self.page, "auth": self.page,
                    "controls": controls, "field_count": len(self._fields()),
                    "errors": list(self.errors)}
        if self.page == "thanks":
            return {"url": URL + "/thanks", "controls": [], "field_count": 0,
                    "confirmation": True, "errors": []}
        return {"url": URL + "/apply", "auth": None, "field_count": 1,
                "controls": [{"label": "Submit Application"}],
                "submit_label": "Submit Application", "unfilled_required": 0,
                "errors": []}

    def run_command(self, name, payload=None, timeout=30.0):
        payload = dict(payload or {})
        self.calls.append((name, payload))
        if not self.alive:
            return None
        if name == "page_state":
            return self._state()
        if name == "read_form":
            return {"url": self._state()["url"], "fields": self._fields()}
        if name == "page_text":
            return {"text": self.text if self.page == "verify_code"
                    else "We build robots."}
        if name == "fill_field":
            self.values[payload["index"]] = payload["value"]
            return {"applied": True}
        if name == "click_control":
            label = payload.get("label")
            if label == "Resend code":
                self.resent += 1
                return {"clicked": True}
            if label == self.verify_label and self.page == "verify_code":
                typed = "".join(self.values.get(i, "") for i in range(self.boxes))
                if typed == self.code:
                    self.page, self.errors = "form", []
                else:
                    self.errors = [f"The code {typed} is not correct."]
                return {"clicked": True}
            return {"clicked": False, "why": "no such control"}
        if name == "fill_login":
            if payload.get("password") == self.password:
                self.page, self.errors = "form", []
            else:
                self.errors = ["Invalid email or password."]
            return {"filled": ["email", "password"], "clicked": "Sign in"}
        if name == "autofill_now":
            return {"filled": [{"label": "First name", "value": "Ada",
                                "source": "profile", "flagged": False,
                                "required": True, "index": 7}],
                    "unfilled": [], "file_slots": []}
        return {"error": "unknown command"}

    def sent(self, name):
        return [p for n, p in self.calls if n == name]


@pytest.fixture
def emails(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "send_auth_request",
                        lambda cfg, store, lid: sent.append(lid) or True)
    return sent


def _controller(monkeypatch, tmp_path, store, bridge, **cfg):
    events = []
    cfg.setdefault("email_enabled", True)
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events, **cfg)
    monkeypatch.setattr(remoteauth, "RESULT_SECS", 1.0)
    return ctl, events


def _park(store, ctl, lid="L1"):
    store.upsert_listing(listing(lid, URL), "queued")
    ctl._apply_one(store, listing(lid, URL))
    assert store.get_listing(lid)["status"] == "needs_review"
    [item] = [i for i in store.review_items(lid, unresolved_only=True)
              if i["kind"] in remoteauth.AUTH_KINDS]
    return item


# ------------------------------------------------------------ naming the step

@pytest.mark.parametrize("auth,text,kind", [
    ("verify_code", "We emailed a code to ada@example.com", "verify"),
    ("verify_code", "We sent a text message to your phone ending 42", "sms"),
    ("verify_code", "Enter the SMS code", "sms"),
    ("verify_code", "Open your authenticator app", "mfa"),
    ("verify_code", "Check your email. Questions? Call our phone line", "verify"),
    ("login", "", "login"),
    ("signup", "", "login"),
    (None, "Security question: What was your first pet's name?",
     "security_question"),
])
def test_classify_names_the_step(auth, text, kind):
    assert remoteauth.classify(auth, text) == kind


def test_code_fields_one_box_or_split_boxes_in_order():
    one = [{"idx": 3, "label": "Verification code", "type": "text"},
           {"idx": 4, "label": "Remember this device", "type": "checkbox"}]
    assert [f["idx"] for f in remoteauth.code_fields(one)] == [3]
    split = [{"idx": i, "label": "", "type": "tel"} for i in (15, 11, 12, 13, 14, 10)]
    assert [f["idx"] for f in remoteauth.code_fields(split)] == [10, 11, 12, 13, 14, 15]
    labelled = [{"idx": i, "label": f"Digit {i}", "type": "text"} for i in range(6)]
    assert len(remoteauth.code_fields(labelled)) == 6
    assert remoteauth.code_fields([{"idx": 1, "label": "First name"},
                                   {"idx": 2, "label": "Last name"}]) == []


def test_split_code():
    assert remoteauth.split_code(" 123-456 ", 6) == list("123456")
    assert remoteauth.split_code("123 456", 1) == ["123456"]
    assert remoteauth.split_code("12345", 6) is None


def test_auth_step_buttons_only_on_a_sign_in_page_without_application_fields():
    page = {"auth": "verify_code", "controls": [{"label": "Submit code"},
                                                {"label": "Resend code"}]}
    assert flow.auth_step_control(page, 0) == "Submit code"
    assert flow.is_safe_auth_click("Submit code", page, 0)
    # A form with application fields: never, whatever the button says.
    assert flow.auth_step_control(page, 3) is None
    assert not flow.is_safe_auth_click("Submit code", page, 3)
    # Not a sign-in step at all.
    assert flow.auth_step_control(dict(page, auth=None), 0) is None
    # The final submit of an application is never on the list.
    assert not flow.is_safe_auth_click("Submit application", page, 0)
    # Verify beats a generic Continue; two specific ones are ambiguous.
    both = {"auth": "verify_code", "controls": [{"label": "Continue"},
                                                {"label": "Verify"}]}
    assert flow.auth_step_control(both, 0) == "Verify"
    two = {"auth": "verify_code", "controls": [{"label": "Verify"},
                                               {"label": "Confirm"}]}
    assert flow.auth_step_control(two, 0) is None
    assert flow.resend_control(page) == "Resend code"
    assert flow.resend_control({"controls": [{"label": "Resend"},
                                             {"label": "Send again"}]}) is None


def test_redact_blanks_what_was_sent():
    assert remoteauth.redact("The code 123456 is wrong", "123456") == \
        "The code ••• is wrong"


# ------------------------------------------------------------ the controller

def test_a_parked_code_step_is_named_and_emailed(monkeypatch, tmp_path, store,
                                                  emails):
    bridge = AuthBridge(text="We sent a text message to your phone.")
    ctl, _ = _controller(monkeypatch, tmp_path, store, bridge,
                         email_mode="when_waiting")
    item = _park(store, ctl)
    assert item["kind"] == "sms"
    assert emails == ["L1"], "emailed at once, whatever email_mode says"


def test_a_code_accepted_carries_the_walk_on(monkeypatch, tmp_path, store,
                                             emails):
    bridge = AuthBridge()
    ctl, events = _controller(monkeypatch, tmp_path, store, bridge)
    item = _park(store, ctl)
    assert item["kind"] == "verify"

    assert remoteauth.provide_code(store, "L1", item["id"], "123456") == ""
    ctl._service_reviews(store)

    assert bridge.sent("fill_field")[0] == {"index": 0, "value": "123456"}
    assert {"label": "Verify", "auth_step": True} in bridge.sent("click_control")
    assert store.get_listing("L1")["status"] == "awaiting_approval"
    assert "awaiting_approval" in kinds(events)
    assert not [i for i in store.review_items("L1")
                if "123456" in (i.get("answer") or "")], "the code is not kept"


def test_a_rejected_code_goes_back_to_you_with_the_sites_error(
        monkeypatch, tmp_path, store, emails):
    bridge = AuthBridge()
    ctl, events = _controller(monkeypatch, tmp_path, store, bridge)
    item = _park(store, ctl)
    remoteauth.provide_code(store, "L1", item["id"], "999999")

    ctl._service_reviews(store)

    again = store.review_item(item["id"])
    assert again["resolved"] == 0 and again["auth_state"] == ""
    assert again["auth_error"] == "The code ••• is not correct."
    assert again["answer"] == ""
    assert emails == ["L1", "L1"], "asked again"
    assert store.get_listing("L1")["status"] == "needs_review"
    assert "auth_refused" in kinds(events)


def test_split_code_boxes_get_one_character_each(monkeypatch, tmp_path, store,
                                                 emails):
    bridge = AuthBridge(boxes=6, code="482915", verify_label="Submit code")
    ctl, _ = _controller(monkeypatch, tmp_path, store, bridge)
    item = _park(store, ctl)
    remoteauth.provide_code(store, "L1", item["id"], "482 915")

    ctl._service_reviews(store)

    assert bridge.sent("fill_field")[:6] == [
        {"index": i, "value": d} for i, d in enumerate("482915")]
    assert store.get_listing("L1")["status"] == "awaiting_approval"


def test_login_details_sign_in_and_are_never_logged(monkeypatch, tmp_path,
                                                    store, emails, caplog):
    caplog.set_level(logging.DEBUG)
    bridge = AuthBridge(step="login")
    ctl, _ = _controller(monkeypatch, tmp_path, store, bridge,
                         auto_accounts=False)
    item = _park(store, ctl)
    assert item["kind"] == "login"
    lst = store.get_listing("L1")

    assert remoteauth.provide_login(store, ctl.cfg, lst, item["id"],
                                    "ada@example.com", SITE_PASSWORD) == ""
    site = remoteauth.site_for(item, lst)
    assert store.get_credentials(site)["status"] == "user_provided"
    ctl._service_reviews(store)

    assert bridge.sent("fill_login")[0]["password"] == SITE_PASSWORD
    creds = store.get_credentials(site)
    assert creds["status"] == "signed_in" and creds["email"] == "ada@example.com"
    assert store.get_listing("L1")["status"] == "awaiting_approval"
    assert SITE_PASSWORD not in caplog.text
    rows = store.conn.execute("SELECT * FROM review_items").fetchall()
    assert all(SITE_PASSWORD not in str(tuple(r)) for r in rows)


def test_a_wrong_password_is_asked_for_again(monkeypatch, tmp_path, store,
                                             emails):
    bridge = AuthBridge(step="login")
    ctl, _ = _controller(monkeypatch, tmp_path, store, bridge,
                         auto_accounts=False)
    item = _park(store, ctl)
    lst = store.get_listing("L1")
    remoteauth.provide_login(store, ctl.cfg, lst, item["id"], "ada@example.com",
                             "wrong-password")

    ctl._service_reviews(store)

    again = store.review_item(item["id"])
    assert again["auth_error"] == "Invalid email or password."
    assert store.get_credentials(remoteauth.site_for(item, lst))["status"] == \
        "failed"
    assert emails == ["L1", "L1"]


def test_a_closed_tab_is_reopened_and_a_new_code_requested(
        monkeypatch, tmp_path, store, emails):
    bridge = AuthBridge()
    ctl, _ = _controller(monkeypatch, tmp_path, store, bridge)
    item = _park(store, ctl)
    bridge.alive = False                              # you closed the tab
    opened = bridge.reopened
    remoteauth.provide_code(store, "L1", item["id"], "123456")

    ctl._service_reviews(store)

    assert bridge.reopened == opened + 1 and bridge.resent == 1
    again = store.review_item(item["id"])
    assert again["auth_state"] == "" and again["resolved"] == 0
    assert "asked for a new code" in again["auth_error"]
    assert not bridge.sent("fill_field"), "the old code is useless now"
    assert emails == ["L1", "L1"]


def test_resend_presses_the_pages_resend_and_restarts_the_clock(
        monkeypatch, tmp_path, store, emails):
    bridge = AuthBridge()
    ctl, _ = _controller(monkeypatch, tmp_path, store, bridge)
    item = _park(store, ctl)
    store.update_review_item(item["id"], created_at=time.time() - 600)

    assert remoteauth.request_resend(store, "L1", item["id"]) == ""
    ctl._service_reviews(store)

    assert bridge.resent == 1
    again = store.review_item(item["id"])
    assert again["auth_state"] == "" and again["auth_error"] == ""
    assert again["created_at"] > time.time() - 60


def test_the_idle_review_service_enters_codes_too(monkeypatch, tmp_path, store,
                                                  emails):
    bridge = AuthBridge()
    ctl, _ = _controller(monkeypatch, tmp_path, store, bridge)
    item = _park(store, ctl)
    remoteauth.provide_code(store, "L1", item["id"], "123456")
    ctl.control.stopped.set()                        # no run going

    ctl.start_review_service()
    deadline = time.time() + 10
    while time.time() < deadline and \
            read_status(store) != "awaiting_approval":
        time.sleep(0.1)
    ctl.shutdown()
    assert read_status(store) == "awaiting_approval"


def read_status(store):
    return Store(db_path=store.db_path).get_listing("L1")["status"]


def test_a_security_question_is_never_answered_or_remembered(store):
    store.upsert_listing(listing("L1", URL), "needs_review")
    store.add_review_item("L1", "What was the name of your first pet?",
                          kind="security_question")
    [item] = store.review_items("L1")
    assert remoteauth.provide_code(store, "L1", item["id"], "Rex") == ""
    store.resolve_review_item(item["id"], "entered")
    assert store.qa_all() == []


def test_provide_refuses_what_does_not_fit(store):
    store.upsert_listing(listing("L1", URL), "needs_review")
    store.add_review_item("L1", "Enter the code", kind="verify")
    store.add_review_item("L1", "Solve the CAPTCHA", kind="captcha")
    code, captcha = store.review_items("L1")
    assert remoteauth.provide_code(store, "L1", code["id"], "  ") == "empty"
    assert remoteauth.provide_code(store, "L1", code["id"], "1" * 40) == "invalid"
    assert remoteauth.provide_code(store, "L2", code["id"], "123") == "gone"
    assert remoteauth.provide_code(store, "L1", captcha["id"], "123") == "gone"
    assert remoteauth.provide_code(store, "L1", "x", "123") == "gone"


# ------------------------------------------------------------ the email

def test_the_email_links_to_the_form_and_never_carries_the_code(store):
    cfg = AppConfig(review_base_url="https://mac.tailnet.ts.net")
    store.upsert_listing(listing("L1", URL), "needs_review")
    store.add_review_item("L1", "Enter the code", URL + "/verify", kind="sms")
    [item] = store.review_items("L1")
    store.update_review_item(item["id"], auth_error="The code ••• is not correct.")

    subject, text, html = mailer.build_auth_request(cfg, store, "L1")

    assert subject == "Code needed: Acme"
    assert f"#auth-{item['id']}" in text and f"#auth-{item['id']}" in html
    assert "not correct" in text

    remoteauth.provide_code(store, "L1", item["id"], "731902")
    assert mailer.build_auth_request(cfg, store, "L1") is None, \
        "nothing to ask while AJAP enters it"


def test_sign_in_email_subject(store):
    store.upsert_listing(listing("L1", URL), "needs_review")
    store.add_review_item("L1", "Sign in", URL, kind="login")
    subject, _t, _h = mailer.build_auth_request(AppConfig(), store, "L1")
    assert subject == "Sign-in needed: Acme"


# ------------------------------------------------------------ the web page

@pytest.fixture
def auth_db(tmp_path):
    path = str(tmp_path / "auth.db")
    s = Store(db_path=path)
    s.upsert_listing(listing("L1", URL), "needs_review")
    s.save_application("L1")
    s.add_review_item("L1", "The site sent a code", URL + "/verify", kind="verify")
    s.add_review_item("L1", "Sign in", URL + "/login", kind="login")
    s.close()
    return path


@pytest.fixture
def auth_server(auth_db):
    cfg = AppConfig(review_password_hash=webreview.hash_password(PASSWORD))
    srv = webreview.ReviewServer(cfg, store_factory=lambda: Store(db_path=auth_db),
                                 port=0, bind_tailscale=False).start()
    yield srv
    srv.stop()


def _items(path):
    return {i["kind"]: i for i in read(path, lambda s: s.review_items("L1"))}


def _page_path(path):
    return "/app/" + read(path, lambda s: s.application("L1")["review_token"])


def test_web_page_shows_a_code_form_and_a_login_form(auth_server, auth_db):
    client = Client(auth_server)
    client.login()
    page = client.get(_page_path(auth_db)).text
    items = _items(auth_db)
    assert f'id="auth-{items["verify"]["id"]}"' in page
    assert 'autocomplete="one-time-code"' in page
    assert 'value="auth_resend"' in page
    assert 'type="password"' in page and 'autocomplete="current-password"' in page
    assert "Asked at" in page


def test_web_code_is_stored_for_the_controller(auth_server, auth_db):
    client = Client(auth_server)
    client.login()
    path = _page_path(auth_db)
    item = _items(auth_db)["verify"]
    reply = client.post(path, {"csrf": client.csrf(path), "action": "auth_code",
                               "item": str(item["id"]), "code": "123456"})
    assert reply.status == 303
    assert reply.getheader("Location").endswith(f"#auth-{item['id']}")
    stored = _items(auth_db)["verify"]
    assert stored["auth_state"] == "provided" and stored["answer"] == "123456"
    page = client.get(path).text
    assert 'http-equiv="refresh"' in page, "shows the verdict by itself"
    assert "123456" not in page


def test_web_password_goes_to_the_credential_store_and_never_back(
        auth_server, auth_db, caplog):
    caplog.set_level(logging.DEBUG)
    client = Client(auth_server)
    client.login()
    path = _page_path(auth_db)
    item = _items(auth_db)["login"]
    client.post(path, {"csrf": client.csrf(path), "action": "auth_login",
                       "item": str(item["id"]), "email": "ada@example.com",
                       "password": SITE_PASSWORD})
    site = remoteauth.site_for(item, listing("L1", URL))
    creds = read(auth_db, lambda s: s.get_credentials(site))
    assert creds["password"] == SITE_PASSWORD
    assert creds["status"] == "user_provided"
    assert _items(auth_db)["login"]["auth_state"] == "provided"
    assert SITE_PASSWORD not in client.get(path).text
    assert SITE_PASSWORD not in caplog.text
    rows = read(auth_db, lambda s: s.conn.execute(
        "SELECT * FROM review_items").fetchall())
    assert all(SITE_PASSWORD not in str(tuple(r)) for r in rows)


def test_web_auth_needs_a_session_and_csrf(auth_server, auth_db):
    client = Client(auth_server)
    path = _page_path(auth_db)
    item = _items(auth_db)["verify"]
    form = {"action": "auth_code", "item": str(item["id"]), "code": "123456"}
    assert client.post(path, form).getheader("Location") == "/login"
    client.login()
    assert client.post(path, dict(form, csrf="forged")).status == 403
    assert _items(auth_db)["verify"]["auth_state"] == ""


def test_web_resend(auth_server, auth_db):
    client = Client(auth_server)
    client.login()
    path = _page_path(auth_db)
    item = _items(auth_db)["verify"]
    client.post(path, {"csrf": client.csrf(path), "action": "auth_resend",
                       "item": str(item["id"])})
    assert _items(auth_db)["verify"]["auth_state"] == "resend"


def test_web_shows_answer_notes_and_revisions(tmp_path):
    path = str(tmp_path / "notes.db")
    s = Store(db_path=path)
    s.upsert_listing(listing("L1", URL), "awaiting_approval")
    s.save_application("L1", review_state="pending")
    s.set_answers("L1", [{"label": "Worked at Acme before?", "value": "No",
                          "source": "profile", "flagged": True,
                          "note": "resume mentions Acme"},
                         {"label": "Why us?", "value": "Robots", "source": "model",
                          "flagged": True, "revised": True}])
    app = s.application("L1")
    page = webreview._app_page(s, app, "csrf")
    s.close()
    assert "resume mentions Acme" in page
    assert re.search(r"pill model\">Revised<", page)


# ------------------------------------------------------------ meta

def test_meta_get_and_set(store):
    assert store.meta_get("setup_done") == ""
    store.meta_set("setup_done", "1")
    store.meta_set("setup_done", "2")
    assert store.meta_get("setup_done") == "2"


def test_a_review_items_table_from_before_gains_the_auth_columns(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE review_items (id INTEGER PRIMARY KEY "
                 "AUTOINCREMENT, listing_id TEXT NOT NULL, question_norm TEXT "
                 "NOT NULL, question TEXT NOT NULL, context TEXT, kind TEXT "
                 "DEFAULT 'question', answer TEXT, resolved INTEGER DEFAULT 0, "
                 "created_at REAL, UNIQUE(listing_id, question_norm))")
    conn.commit()
    conn.close()
    s = Store(db_path=path)
    s.add_review_item("L1", "Enter the code", kind="verify")
    assert s.review_items("L1")[0]["auth_state"] == ""
    s.close()


def test_controller_module_uses_the_shared_blocking_kinds():
    assert set(remoteauth.AUTH_KINDS) <= set(controller_mod._BLOCKING_KINDS)


class _SwitchingBridge:
    """A sign-up form whose "Sign in" link must be followed first."""

    def __init__(self):
        self.calls = []
        self.page = "signup"            # signup -> login -> signed in (None)

    def run_command(self, name, payload, timeout=0):
        self.calls.append((name, dict(payload)))
        if name == "page_state":
            return {"auth": self.page, "errors": []}
        if name == "fill_login":
            if self.page == "signup":
                self.page = "login"
                return {"switched": True, "clicked": None, "filled": []}
            self.page = None
            return {"clicked": "Sign in", "filled": ["email", "password"]}
        return {}


def test_sign_in_from_a_signup_page_follows_the_link_then_fills():
    from ajap import remoteauth
    bridge = _SwitchingBridge()
    step = remoteauth.AuthStep(bridge, wait=lambda s: None, result_secs=1.0)
    assert step.sign_in("me@x.com", "pw-123456") == ""
    logins = [p for n, p in bridge.calls if n == "fill_login"]
    assert len(logins) == 2 and all(p["mode"] == "login" for p in logins)
