"""Sign-in steps as the fill meets them: which ones park the job and as what,
a sign-up form for an account that already exists, and the extension's side
(content.js has no DOM here; these pin its rules, and scripts/e2e_browser.py
runs them against the mock portals).
"""
import os
import re

import pytest

from ajap import flow, notify, remoteauth
from ajap.bridge import BridgeState
from ajap.config import AppConfig
from ajap.deterministic import BLOCKER_KINDS, AutofillAgent

from .test_deterministic import _listing

URL = "https://acme.wd5.myworkdayjobs.com/en-US/External/job/1"


def _content_js() -> str:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "extension", "content.js"), encoding="utf-8") as fh:
        return fh.read()


class Portal:
    """page_state from a list of pages; fill_login moves to the next one."""

    def __init__(self, pages, login_result=None):
        self.pages = list(pages)
        self.logins = []
        self.login_result = login_result or (lambda mode: {"clicked": "Sign in"})
        self.hits = {"job": 1}

    def run_command(self, name, payload=None, timeout=30.0):
        page = self.pages[0] if self.pages else None
        if name == "page_state":
            return dict(page, url=URL) if page else None
        if name == "fill_login":
            self.logins.append(payload["mode"])
            result = self.login_result(payload["mode"])
            if result.get("clicked") or result.get("switched"):
                self.pages.pop(0)
            return result
        if name == "page_text":
            return {"text": ""}
        return {"error": "unknown command"}

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass

    def wait_for_report(self, timeout):
        return None


def _walk(store, monkeypatch, portal):
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(url=URL), "queued")
    cfg = AppConfig(enable_autofill_bridge=False, walk_pages=True,
                    page_load_secs=0, autofill_wait_secs=1, auth_result_secs=1)
    return AutofillAgent(store, cfg, portal).apply(_listing(url=URL))


def _auth_page(auth):
    return {"auth": auth, "controls": [{"label": "Continue"}], "field_count": 1,
            "errors": []}


FORM = {"controls": [{"label": "Submit application"}], "field_count": 0,
        "submit_label": "Submit application", "errors": []}


# ------------------------------------------------------- parking on a step

@pytest.mark.parametrize("auth, kind", [("verify_code", "verify"), ("sms", "sms"),
                                        ("mfa", "mfa"),
                                        ("security_question", "security_question")])
def test_a_step_only_you_can_finish_parks_as_its_own_kind(store, monkeypatch,
                                                           auth, kind):
    result = _walk(store, monkeypatch, Portal([_auth_page(auth)]))
    assert result.status == "needs_review"
    items = [i for i in store.review_items("L1") if i["kind"] == kind]
    assert len(items) == 1 and "review page" in items[0]["question"]


def test_every_sign_in_kind_blocks_submitting():
    assert set(remoteauth.AUTH_KINDS) <= set(BLOCKER_KINDS)
    assert "blocker" in BLOCKER_KINDS


# ------------------------------------ a sign-up form for an existing account

def test_an_existing_account_signs_in_from_the_sign_up_form(store, monkeypatch):
    """Portals often open on "Create account". With an account on record the
    walk follows the form's "Sign in" link instead of registering again
    (which fails: "an account with this email already exists")."""
    from ajap import accounts
    site = accounts.site_key(URL)
    store.get_or_create_credentials(site, "me@example.com")
    store.update_credentials(site, status="created")

    def login(mode):
        return ({"filled": [], "clicked": None, "switched": "Sign in"}
                if len(portal.logins) == 1 else {"clicked": "Sign in"})

    portal = Portal([_auth_page("signup"), _auth_page("login"), FORM],
                    login_result=login)
    result = _walk(store, monkeypatch, portal)
    assert portal.logins == ["login", "login"], "never a second sign-up"
    assert result.status == "prepared"
    assert store.get_credentials(site)["status"] == "signed_in"


def test_a_new_account_still_signs_up(store, monkeypatch):
    portal = Portal([_auth_page("signup"), FORM])
    assert _walk(store, monkeypatch, portal).status == "prepared"
    assert portal.logins == ["signup"]


def test_a_sign_up_form_without_a_sign_in_link_is_handed_to_you(store,
                                                                 monkeypatch):
    from ajap import accounts
    site = accounts.site_key(URL)
    store.get_or_create_credentials(site, "me@example.com")
    store.update_credentials(site, status="signed_in")
    portal = Portal([_auth_page("signup")], login_result=lambda mode: {
        "filled": [], "clicked": None,
        "error": "this is a sign-up form and it has no Sign in link"})
    result = _walk(store, monkeypatch, portal)
    assert result.status == "needs_review"
    assert [i["kind"] for i in store.review_items("L1")
            if i["kind"] == "login"] == ["login"]


def test_following_the_sign_in_link_hands_the_job_to_the_next_page():
    state = BridgeState()
    state.set_job(URL, {})
    assert state.claim("tab-1")

    import threading

    def answer():
        cmd = state.take_command(5.0, "tab-1")
        state.deliver_result({"filled": [], "clicked": None,
                              "switched": "Sign in"}, cmd["id"])

    threading.Thread(target=answer).start()
    state.run_command("fill_login", {"mode": "login"}, timeout=5.0)
    assert state.owner == "", "the sign-in page must be able to claim the job"


# --------------------------------------------------------- the extension

def test_the_js_resend_words_match_flow_py():
    found = re.search(r"const JS_RESEND_RE =\s*/(.+)/i;", _content_js()).group(1)
    assert found == flow.RESEND_RE.pattern


def test_resend_links_are_controls_but_other_links_are_not():
    src = _content_js()
    controls = src[src.index("function collectControls"):src.index("function setNativeValue")]
    assert "concat(applyLinks(), resendLinks()" in controls
    find = src[src.index("function findControl"):src.index("function submitLabel")]
    assert ".concat(applyLinks(), resendLinks()" in find


@pytest.mark.parametrize("label", ["Verify", "Verify code", "Verify & continue",
                                   "Submit code", "Submit verification code",
                                   "Confirm", "Confirm code", "Continue", "Next",
                                   "Sign in", "Log in"])
def test_a_code_steps_button_can_be_pressed_only_as_an_auth_step(label):
    """The auth-step labels the stop words refuse are exactly the ones the
    extension lets an auth step press."""
    src = _content_js()
    js_auth = re.compile(re.search(r"const JS_AUTH_SUBMIT_RE = /(.+)/i;", src).group(1), re.I)
    assert flow.AUTH_STEP_RE.match(label)
    assert bool(flow.STOP_RE.search(label)) == bool(js_auth.match(label)), label


def test_submit_code_needs_the_auth_step_flag_a_sign_in_page_and_no_application():
    src = _content_js()
    gate = src[src.index("function authSubmitAllowed"):src.index("function clickControl")]
    for condition in ("payload.auth_step === true", "JS_AUTH_SUBMIT_RE.test(label)",
                      "!!authKind(collectControls())", "applicationFieldCount() === 0"):
        assert condition in gate
    click = src[src.index("function clickControl"):src.index("const JS_BACK_RE")]
    assert "JS_STOP_RE.test(label) && !authSubmitAllowed(label, payload)" in click
    assert "clickControl(payload.label, payload)" in src


def test_the_page_names_texted_authenticator_and_split_box_code_steps():
    src = _content_js()
    kind = src[src.index("function authKind"):src.index("const CAPTCHA_SRC")]
    for word in ('return "mfa"', 'return "sms"', 'return "verify_code"',
                 'return "security_question"', "codeBoxes(inputs).length"):
        assert word in kind
    boxes = src[src.index("function codeBoxes"):src.index("function visibleText")]
    assert "i.maxLength === 1" in boxes and "boxes.length >= 4" in boxes


def test_a_login_on_a_sign_up_form_follows_its_sign_in_link_first():
    src = _content_js()
    login = src[src.index("function fillLogin"):src.index("function submitApplication")]
    assert login.index('const kind = authKind(collectControls());') \
        < login.index('mode === "login" && kind === "signup"') \
        < login.index("fillText(")
    switch = src[src.index("function followFormLink"):src.index("function fillLogin")]
    assert "setTimeout(() => pointClick(link), 50)" in switch
    assert "switched: controlLabel(link)" in switch
    assert "followFormLink(TO_LOGIN_RE" in switch
