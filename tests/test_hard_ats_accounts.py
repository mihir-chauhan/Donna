"""The account wall's decisions (deterministic._sign_in), against a scripted
portal: what the page says after each sign-in step, and what AJAP does next.

The browser side of the same flows is tests/test_hard_ats_live.py; this file
covers the branches that need an inbox or a particular refusal, without one.
"""
import time

import pytest

from ajap import deterministic, inbox as inbox_mod, notify
from ajap.config import AppConfig
from ajap.deterministic import AutofillAgent

URL = "https://birchtech.wd5.myworkdayjobs.com/en-US/BirchTech/job/R7031/apply"
SITE = "myworkdayjobs.com/birchtech"
FORM = {"auth": None, "controls": [{"label": "Submit"}], "field_count": 0,
        "submit_label": "Submit", "errors": [], "url": URL + "/form"}


def _auth(kind, errors=(), url=URL, **kw):
    label = "Create Account" if kind == "signup" else "Sign In"
    return dict({"auth": kind, "controls": [{"label": label}], "field_count": 3,
                 "errors": list(errors), "url": url}, **kw)


class Portal:
    """`state` is what page_state returns; `on_login(payload)` plays the site:
    it may change `state`/`text` and returns fill_login's answer."""

    def __init__(self, state, on_login, text=""):
        self.state, self.text, self.on_login = state, text, on_login
        self.logins, self.opened, self.typed = [], [], []

    def run_command(self, name, payload=None, timeout=30.0):
        payload = dict(payload or {})
        if name == "page_state":
            return dict(self.state) if self.state else None
        if name == "fill_login":
            self.logins.append(payload)
            return self.on_login(self, payload)
        if name == "page_text":
            return {"text": self.text}
        if name == "navigate":
            self.opened.append(payload["url"])
            nav = getattr(self, "on_navigate", None)
            if nav:
                nav(self, payload["url"])
            return {"clicked": True}
        if name == "read_form":
            return {"fields": [{"idx": 0, "label": "Verification code", "type": "text"}]}
        if name == "fill_field":
            self.typed.append(payload["value"])
            return {"applied": True}
        if name == "click_control":
            code = getattr(self, "on_click", None)
            if code:
                code(self, payload)
            return {"clicked": True}
        return {}

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass

    def wait_for_report(self, timeout):
        return None


class Box:
    def __init__(self, code=""):
        self.code, self.asked = code, []

    def wait_for_code(self, since, **kw):
        self.asked.append("code")
        return self.code


def _run(store, monkeypatch, portal, box=None, **cfg):
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    monkeypatch.setattr(deterministic.time, "sleep", lambda s: None)
    monkeypatch.setattr(inbox_mod, "from_config", lambda c: box)
    listing = {"id": "L1", "url": URL, "company": "BirchTech", "title": "Intern"}
    store.upsert_listing(listing, "queued")
    store.profile_set_many({"email": "sam@example.com", "first_name": "Sam",
                            "last_name": "Lee"})
    base = dict(enable_autofill_bridge=False, walk_pages=True, page_load_secs=0,
                autofill_wait_secs=1, page_arrive_secs=1, auth_result_secs=0,
                use_local_ai=False, cover_letter_engine="off", use_pilot=False,
                navigator_max_steps=0)
    base.update(cfg)
    return AutofillAgent(store, AppConfig(**base), portal).apply(listing)


def _status(store):
    return (store.get_credentials(SITE) or {}).get("status")


# ------------------------------------------------------------ the regex


@pytest.mark.parametrize("text", [
    "Already have an account? Sign In",
    "Already have an account? Log in here",
    "Create Account Already have an account?Sign In Forgot your password?",
])
def test_the_sign_in_link_on_every_sign_up_page_is_not_a_refusal(text):
    assert not deterministic._EXISTS_RE.search(text)


@pytest.mark.parametrize("text", [
    "An account with this email address already exists.",
    "The user already exists.",
    "This email is already registered",
    "Email address is already in use",
    "That username is already taken",
    "An account is already associated with this email",
])
def test_a_real_refusal_is_recognised(text):
    assert deterministic._EXISTS_RE.search(text)


@pytest.mark.parametrize("text", [
    "Please check your email to verify your account before signing in.",
    "Still can't sign in? Be sure to check your spam folder, your account may need verification",
    "Resend Account Verification",
    "Your account has not been verified",
    "We sent you an email with a link to activate your account",
])
def test_verify_wording(text):
    assert deterministic._VERIFY_LINK_RE.search(text)


# ---------------------------------------------------------- the decisions


def test_sign_up_page_text_alone_never_switches_to_sign_in(store, monkeypatch):
    # BirchTech, 2026-09-30: the sign-up worked, but "Already have an
    # account?" on the page was read as "exists" and the walk went to a
    # sign-in that could not work.
    def site(p, payload):
        p.state = dict(FORM)
        return {"clicked": "Create Account"}

    portal = Portal(_auth("signup"), site,
                    text="Create Account Already have an account? Sign In")
    result = _run(store, monkeypatch, portal)
    assert result.at_submit, result.reason
    assert [l["mode"] for l in portal.logins] == ["signup"]
    assert _status(store) == "created"


def test_sign_up_sends_the_name_for_forms_that_ask_it(store, monkeypatch):
    def site(p, payload):
        p.state = dict(FORM)
        return {"clicked": "Create Account"}

    portal = Portal(_auth("signup"), site)
    _run(store, monkeypatch, portal)
    assert portal.logins[0]["first_name"] == "Sam"
    assert portal.logins[0]["last_name"] == "Lee"


def test_small_print_about_a_verify_email_is_not_the_site_saying_it_sent_one(
        store, monkeypatch):
    # Still on the sign-up form, with its own error: not "tap the link".
    def site(p, payload):
        p.state = _auth("signup", errors=["Password must contain a special character"])
        return {"clicked": "Create Account"}

    portal = Portal(_auth("signup"), site,
                    text="We will email you a link to verify your account.")
    result = _run(store, monkeypatch, portal)
    assert "did not go through" in result.reason
    assert "special character" in result.reason
    assert _status(store) in ("", None)


def test_workday_verify_then_login_page_waits_for_the_link(store, monkeypatch):
    def site(p, payload):
        p.state = _auth("login", url=URL.replace("/apply", "/login"))
        p.text = ("Sign In Your account has been created. Please check your "
                  "email to verify your account before signing in.")
        return {"clicked": "Create Account"}

    portal = Portal(_auth("signup"), site)
    result = _run(store, monkeypatch, portal)
    assert result.status == "needs_review" and "tap the link" in result.reason
    assert _status(store) == "unverified"
    assert len(portal.logins) == 1


def test_a_sign_in_that_needs_verification_is_not_a_bad_password(store, monkeypatch):
    store.get_or_create_credentials(SITE, "sam@example.com")
    store.update_credentials(SITE, status="created")

    def site(p, payload):
        p.state = _auth("login", errors=["You may have entered the wrong email "
                                         "address or password or your account "
                                         "might be locked."])
        p.text = ("Still can't sign in? Be sure to check your spam folder, your "
                  "account may need verification Resend Account Verification")
        return {"clicked": "Sign In"}

    result = _run(store, monkeypatch, Portal(_auth("login"), site))
    assert "verify" in result.reason and "tap the link" in result.reason
    assert _status(store) == "unverified"


def test_a_never_used_password_prefers_the_sign_up_link(store, monkeypatch):
    def site(p, payload):
        if payload["mode"] == "login" and payload.get("prefer_signup"):
            p.state = _auth("signup")
            return {"switched": "Create Account", "to": "sign-up"}
        p.state = dict(FORM)
        return {"clicked": "Create Account"}

    portal = Portal(_auth("login"), site)
    result = _run(store, monkeypatch, portal)
    assert result.at_submit, result.reason
    assert [l["mode"] for l in portal.logins] == ["login", "signup"]
    assert _status(store) == "created"


def test_a_password_that_worked_before_is_not_sent_to_sign_up(store, monkeypatch):
    store.get_or_create_credentials(SITE, "sam@example.com")
    store.update_credentials(SITE, status="signed_in")

    def site(p, payload):
        assert not payload.get("prefer_signup")
        p.state = dict(FORM)
        return {"clicked": "Sign In"}

    result = _run(store, monkeypatch, Portal(_auth("login"), site))
    assert result.at_submit, result.reason


def test_exists_then_wrong_password_asks_for_it_without_an_inbox(store, monkeypatch):
    def site(p, payload):
        if payload["mode"] == "signup":
            p.state = _auth("signup", errors=["The user already exists."])
            return {"clicked": "Create Account"}
        if p.state["auth"] == "signup":           # follow the form's Sign in link
            p.state = _auth("login")
            return {"switched": "Log in", "to": "sign-in"}
        p.state = _auth("login", errors=["Wrong username or password"])
        return {"clicked": "Sign In"}

    portal = Portal(_auth("signup"), site)
    result = _run(store, monkeypatch, portal)
    assert result.status == "needs_review"
    assert "already has an account" in result.reason
    assert "Forgot password" in result.reason
    creds = store.get_credentials(SITE)
    assert creds["status"] == "failed" and "before AJAP" in creds["notes"]
    items = store.review_items("L1")
    assert any(i["kind"] == "login" for i in items)


def test_an_emailed_code_is_typed_from_the_inbox(store, monkeypatch):
    code_page = {"auth": "verify_code", "controls": [{"label": "Verify"}],
                 "field_count": 1, "errors": [], "url": URL + "/code"}
    portal = Portal(dict(code_page), lambda p, payload: {})
    # The application's own page, with a field on it (a bare Submit on a
    # page where nothing was ever filled is not taken for the last page).
    portal.on_click = lambda p, payload: setattr(p, "state", dict(FORM, field_count=1))
    result = _run(store, monkeypatch, portal, box=Box(code="482913"))
    assert result.at_submit, result.reason
    assert portal.typed == ["482913"]


def test_an_emailed_code_without_an_inbox_goes_to_you(store, monkeypatch):
    code_page = {"auth": "verify_code", "controls": [{"label": "Verify"}],
                 "field_count": 1, "errors": [], "url": URL + "/code"}
    portal = Portal(dict(code_page), lambda p, payload: {})
    result = _run(store, monkeypatch, portal)
    assert result.status == "needs_review"
    assert any(i["kind"] == "verify" for i in store.review_items("L1"))
    assert portal.typed == []


def test_a_sign_in_waits_for_a_slow_page_instead_of_calling_it_failed(store, monkeypatch):
    # Workday answers the register call seconds after the click; one fixed
    # pause read the still-unchanged page as a sign-up that went nowhere.
    clock = {"t": 1000.0}
    monkeypatch.setattr(deterministic.time, "time", lambda: clock["t"])
    polls = {"n": 0}

    class Slow(Portal):
        def run_command(self, name, payload=None, timeout=30.0):
            if name == "page_state" and self.logins:
                polls["n"] += 1
                clock["t"] += 2
                if polls["n"] >= 4:
                    self.state = dict(FORM)
            return Portal.run_command(self, name, payload, timeout)

    portal = Slow(_auth("signup"), lambda p, payload: {"clicked": "Create Account"})
    result = _run(store, monkeypatch, portal, auth_result_secs=20)
    assert result.at_submit, result.reason
    assert polls["n"] >= 4 and _status(store) == "created"


# ------------------------------------------------- getting to the form


def test_arrows_around_a_label_are_decoration():
    from ajap import flow
    assert flow.classify("Next →") == "next"
    assert flow.classify("Apply now »") == "open"
    assert flow.classify("Continue ›") == "next"
    assert flow.classify("« Submit »") == "stop"
    assert flow.plain("→") == "→"
    page = {"controls": [{"label": "Add Cover Letter"}, {"label": "Next →"}],
            "field_count": 5, "unfilled_required": 0}
    assert flow.decide(page) == flow.Decision(flow.CLICK, "Next →")


class _Posting:
    """A posting whose only "field" is not an application (Eightfold's resume
    matcher), then the real form behind Apply Now."""

    def __init__(self, fill=None, fields=1, required=0, held="", controls=None,
                 readable=True, kind="file"):
        self.page, self.clicks, self.presses = 0, [], []
        self.kind = kind
        self.fill, self.fields, self.required = fill or {}, fields, required
        self.held, self.readable = held, readable
        self.controls = controls or [{"label": "Apply Now"}]

    def run_command(self, name, payload=None, timeout=30.0):
        if name == "page_state":
            if self.page == 0:
                return {"url": URL, "controls": list(self.controls),
                        "field_count": self.fields, "errors": [],
                        "unfilled_required": self.required}
            return dict(FORM, field_count=1)
        if name == "read_form":
            if not self.readable:
                return None
            return {"fields": [{"idx": 0, "label": "Upload your resume",
                                "type": self.kind, "value": self.held}]}
        if name == "autofill_now":
            return self.fill if self.page == 0 else {}
        if name == "click_control":
            self.clicks.append(payload["label"])
            self.presses.append(dict(payload))
            self.page += 1
            return {"clicked": True}
        if name == "page_text":
            return {"text": ""}
        return {}

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass

    def wait_for_report(self, timeout):
        return None


@pytest.fixture
def matcher_site(monkeypatch):
    """The page is on a site known to put a resume matcher beside its Apply
    (ats.APPLY_BESIDE_UPLOAD); the scripted pages have no such host."""
    monkeypatch.setattr(deterministic, "_matcher_site", lambda url: True)


def test_apply_beside_an_upload_is_pressed_only_on_the_sites_known_for_it(
        store, monkeypatch):
    from ajap import ats
    assert deterministic._matcher_site("https://prairietractor.eightfold.ai/careers/job/1")
    assert not deterministic._matcher_site("https://careers.acme.com/job/1")
    assert not deterministic._matcher_site("https://eightfold.ai.evil.example/job/1")
    assert ats.APPLY_BESIDE_UPLOAD == {"eightfold"}
    portal = _Posting()                 # every other condition holds; the site does not
    result = _run(store, monkeypatch, portal)
    assert portal.clicks == [] and "Apply Now" in result.reason


def test_apply_beside_a_field_that_is_not_an_application_opens_the_form(
        store, monkeypatch, matcher_site):
    portal = _Posting()
    result = _run(store, monkeypatch, portal)
    assert portal.clicks == ["Apply Now"]
    # Pressed as navigation only: the extension grants it no submit pass.
    assert portal.presses[0].get("navigation_only") is True
    assert result.at_submit and "Submit" in result.reason


def test_apply_beside_a_box_to_type_in_is_never_pressed(store, monkeypatch,
                                                        matcher_site):
    # One optional box AJAP has no answer for and an Apply: that can be a
    # whole application ("your LinkedIn URL"), so Apply stays the submit.
    portal = _Posting(kind="text")
    result = _run(store, monkeypatch, portal)
    assert portal.clicks == [] and "Apply Now" in result.reason


def test_apply_on_a_page_ajap_filled_is_still_the_submit(store, monkeypatch,
                                                         matcher_site):
    fill = {"filled": [{"label": "First name", "value": "Sam", "source": "profile",
                        "index": 0}], "unfilled": []}
    portal = _Posting(fill=fill, fields=1)
    result = _run(store, monkeypatch, portal)
    assert portal.clicks == [] and result.at_submit
    assert "Apply Now" in result.reason


def test_apply_on_a_real_but_unanswered_form_is_never_pressed(store, monkeypatch,
                                                              matcher_site):
    # More than two fields, or a required one left empty: that is a form.
    for portal in (_Posting(fields=6), _Posting(fields=2, required=1)):
        result = _run(store, monkeypatch, portal)
        assert portal.clicks == [], result.reason


def test_a_refused_sign_in_answered_from_another_url_is_still_refused(store, monkeypatch):
    # Taleo (Aerotex) reloads its login at another address with the error;
    # that is not "signed in".
    store.get_or_create_credentials(SITE, "sam@example.com")
    store.update_credentials(SITE, status="created")

    def site(p, payload):
        p.state = _auth("login", url=URL + "?again=1", errors=[
            "The user name and password combination you entered does not "
            "correspond to a registered user."])
        return {"clicked": "Login"}

    portal = Portal(_auth("login"), site)
    result = _run(store, monkeypatch, portal)
    assert result.status == "needs_review" and len(portal.logins) == 1
    assert _status(store) == "failed"


def test_a_lost_click_is_pressed_again_before_anything_is_concluded(store, monkeypatch):
    # Workday's Sign In just after the page loads: the first press does
    # nothing at all (no error, no new page); the second one signs in.
    store.get_or_create_credentials(SITE, "sam@example.com")
    store.update_credentials(SITE, status="created")

    def site(p, payload):
        if len(p.logins) >= 2:
            p.state = dict(FORM)
        return {"clicked": "Sign In"}

    portal = Portal(_auth("login"), site)
    result = _run(store, monkeypatch, portal)
    assert result.at_submit, result.reason
    assert len(portal.logins) == 2 and _status(store) == "signed_in"


def test_a_page_that_never_answers_is_not_a_bad_password(store, monkeypatch):
    store.get_or_create_credentials(SITE, "sam@example.com")
    store.update_credentials(SITE, status="signed_in")
    portal = Portal(_auth("login"), lambda p, payload: {"clicked": "Sign In"})
    result = _run(store, monkeypatch, portal)
    assert result.status == "needs_review" and "got no answer" in result.reason
    assert _status(store) == "signed_in", "a good password was marked as bad"


# ------------------------------------------ the first N on a kind of portal


def _submitted(store, lid, url, board_url=""):
    store.upsert_listing({"id": lid, "url": url, "board_url": board_url,
                          "company": "C", "title": "T"}, "applied")
    store.save_application(lid, review_state="submitted", approved_at=time.time())


def test_ats_vendor_names_the_site_behind_a_link():
    from ajap import ats
    assert ats.vendor("https://acme.wd5.myworkdayjobs.com/External/job/1") == "workday"
    assert ats.vendor("https://login.icims.eu/u/login") == "icims"
    assert ats.vendor("https://jobs.supplyhaus.com/job/x/1/?ats=successfactors") == "successfactors"
    assert ats.vendor("https://example.fa.us2.oraclecloud.com/hcmUI/CandidateExperience") == "oracle"
    assert ats.vendor("", None, "https://aerotex.taleo.net/careersection/x") == "taleo"
    assert ats.vendor("https://boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert ats.vendor("https://careers.acme.com/apply") == ""
    assert ats.is_portal("workday") and not ats.is_portal("greenhouse")


def test_the_first_five_on_a_portal_wait_even_after_the_general_warmup(store):
    from ajap import packet
    cfg = AppConfig(approval_warmup_count=2, portal_warmup_count=5, submit_mode="auto")
    for n in range(3):          # three approved Greenhouse applications
        _submitted(store, f"G{n}", f"https://boards.greenhouse.io/acme/jobs/{n}")
    assert not packet.warmup(cfg, store).required
    workday = {"id": "W1", "url": "https://acme.wd5.myworkdayjobs.com/x/job/1"}
    held = packet.hold(cfg, store, workday)
    assert held.required and "1 of first 5 on Workday" in held.line()
    # Greenhouse is not a portal: nothing more to wait for there.
    assert not packet.hold(cfg, store, {"id": "G9", "url":
                           "https://boards.greenhouse.io/acme/jobs/9"}).required
    # Five approved Workday applications later, Workday is trusted; Taleo is not.
    for n in range(5):
        _submitted(store, f"WD{n}", f"https://t{n}.wd1.myworkdayjobs.com/x/job/{n}")
    assert not packet.hold(cfg, store, workday).required
    taleo = {"id": "T1", "url": "https://aerotex.taleo.net/careersection/x/jobdetail.ftl"}
    assert "on Taleo" in packet.hold(cfg, store, taleo).line()
    assert not packet.hold(AppConfig(approval_warmup_count=0, portal_warmup_count=0),
                           store, taleo).required


def test_a_board_posting_filled_on_workday_counts_as_workday(store):
    from ajap import packet
    cfg = AppConfig(approval_warmup_count=0, portal_warmup_count=1)
    linkedin = {"id": "L1", "url": "https://www.linkedin.com/jobs/view/1"}
    # Its own link says LinkedIn; where the walk ended says Workday.
    assert packet.hold(cfg, store, linkedin,
                       "https://acme.wd5.myworkdayjobs.com/x/apply").required
    store.meta_set(packet.ATS_KEY + "L1", "workday")       # what the controller records
    assert packet.hold(cfg, store, linkedin).required
    _submitted(store, "L1", linkedin["url"])
    assert not packet.hold(cfg, store, {"id": "W2", "url":
                           "https://b.wd1.myworkdayjobs.com/x/job/2"}).required


def test_the_walk_waits_for_an_upload_before_looking_for_submit(store, monkeypatch):
    # Workable hides Submit while the resume uploads; a page read then looked
    # like a filled form with no way on.
    reads = {"n": 0}

    class Uploading:
        def run_command(self, name, payload=None, timeout=30.0):
            if name == "page_state":
                reads["n"] += 1
                busy = reads["n"] < 5
                return {"url": URL, "field_count": 3, "unfilled_required": 0,
                        "errors": [], "controls": [
                            {"label": "cancel uploading Resume.pdf"} if busy
                            else {"label": "Submit application"}],
                        "submit_label": None if busy else "Submit application"}
            if name == "autofill_now":
                return {"filled": [{"label": "First name", "value": "Sam",
                                    "source": "profile", "index": 0}], "unfilled": []}
            return {}

        def set_job(self, *a, **kw):
            pass

        def clear_job(self):
            pass

        def wait_for_report(self, timeout):
            return None

    result = _run(store, monkeypatch, Uploading())
    assert result.at_submit and "Submit application" in result.reason


def test_a_sign_up_sent_to_the_sign_in_form_proves_nothing_yet(store, monkeypatch):
    # Real Workday (BirchTech): registering an email that has an account
    # answers with the Sign In page and no error. If the password then
    # fails, the account is one from before AJAP, not a "rejected" one.
    def site(p, payload):
        if payload["mode"] == "signup":
            p.state = _auth("login", url=URL.replace("/apply", "/login"))
            return {"clicked": "Create Account"}
        p.state = _auth("login", url=URL.replace("/apply", "/login"),
                        errors=["You may have entered the wrong email address or "
                                "password or your account might be locked."])
        return {"clicked": "Sign In"}

    portal = Portal(_auth("signup"), site)
    result = _run(store, monkeypatch, portal)
    assert [l["mode"] for l in portal.logins] == ["signup", "login"]
    assert "already has an account" in result.reason
    assert not [a for a in result.answers if a.get("label") == "Account"]


def test_a_sign_up_sent_to_the_sign_in_form_then_signs_in(store, monkeypatch):
    def site(p, payload):
        if payload["mode"] == "signup":
            p.state = _auth("login", url=URL.replace("/apply", "/login"))
            return {"clicked": "Create Account"}
        p.state = dict(FORM)
        return {"clicked": "Sign In"}

    portal = Portal(_auth("signup"), site)
    result = _run(store, monkeypatch, portal)
    assert result.at_submit and _status(store) == "signed_in"
    assert len([a for a in result.answers if a.get("label") == "Account"]) == 1


def test_apply_is_not_pressed_when_the_page_holds_a_value_or_cannot_be_read(
        store, monkeypatch, matcher_site):
    # A value already on the page (a signed-in quick-apply), a page that
    # will not say what it holds, or two different ways in: not navigation.
    for portal in (_Posting(held="Resume.pdf"), _Posting(readable=False),
                   _Posting(controls=[{"label": "Apply Now"},
                                      {"label": "Easy Apply"}])):
        result = _run(store, monkeypatch, portal)
        assert portal.clicks == [], result.reason


# --------------------------------------------- the pilot on a filled form


def test_on_a_filled_form_the_pilot_may_only_press_a_next():
    from ajap import pilot
    state = {"url": URL, "field_count": 4}
    labels = ["Next", "Join", "Enviar", "Register", "Subscribe", "→", "Sign up"]
    view = {"marks": [{"i": i, "tag": "button", "label": l, "in_view": True}
                      for i, l in enumerate(labels)]}

    def pick(i, advance):
        return pilot.validate({"action": "click", "mark": i, "why": "w"}, state,
                              view, {}, (), advance=advance)

    assert pick(0, True) == ("mark", 0, "Next", "w")
    assert pick(5, True) is not None                    # a bare arrow
    for i in (1, 2, 3, 4, 6):
        assert pick(i, True) is None, labels[i]
    # ...and nothing is typed or opened from a filled form.
    assert pilot.validate({"action": "type", "mark": 0, "text": "x"}, state, view,
                          {}, (), advance=True) is None
    assert pilot.validate({"action": "open", "url": "https://x.example/"}, state,
                          dict(view, marks=[{"i": 0, "href": "https://x.example/",
                                             "label": "x", "tag": "a"}]),
                          {}, (), advance=True) is None
    assert not pilot.is_way_on("Submit →") and not pilot.is_way_on("Apply")


def test_the_walk_refuses_a_pilot_that_wants_to_join_on_a_filled_form(
        store, monkeypatch):
    from ajap import pilot

    class Filled:
        clicks = []

        def run_command(self, name, payload=None, timeout=30.0):
            if name == "page_state":
                return {"url": URL, "field_count": 2, "unfilled_required": 0,
                        "errors": [], "controls": [{"label": "Join"}]}
            if name == "autofill_now":
                return {"filled": [{"label": "Email", "value": "s@x.com",
                                    "source": "profile", "index": 0}], "unfilled": []}
            if name == "marks":
                return {"marks": [{"i": 0, "tag": "button", "label": "Join",
                                   "in_view": True}], "url": URL}
            if name in ("click_mark", "click_control"):
                self.clicks.append(payload)
                return {"clicked": True}
            return {}

        def set_job(self, *a, **kw):
            pass

        def clear_job(self):
            pass

        def wait_for_report(self, timeout):
            return None

    monkeypatch.setattr(pilot.Pilot, "available", lambda self: self.calls < 2)
    monkeypatch.setattr(pilot.Pilot, "_ask", lambda self, prompt, image:
                        '{"action": "click", "mark": 0, "why": "joins"}')
    portal = Filled()
    result = _run(store, monkeypatch, portal, use_pilot=True)
    assert portal.clicks == [] and result.status == "needs_review"


# ------------------------------------------------ answers nobody gave


def _radio(label, options=("Yes", "No")):
    return {"idx": 0, "tag": "input", "type": "radio", "label": label,
            "name": "q", "id": "q", "required": True,
            "options": [{"value": o, "text": o} for o in options]}


def test_a_usual_answer_that_is_not_in_the_profile_waits_for_review():
    from ajap import fieldmap
    field = _radio("Have you previously worked for Acme?")
    bare = fieldmap.plan([field], {"first_name": "Sam"})
    assert bare["actions"] and bare["actions"][0]["option_text"] == "No"
    assert bare["actions"][0].get("flagged") is True
    assert "not one from your profile" in bare["actions"][0]["note"]
    # Said by the person: theirs, and not flagged.
    own = fieldmap.plan([field], {"first_name": "Sam", "previously_employed": "No"})
    assert own["actions"][0]["option_text"] == "No"
    assert not own["actions"][0].get("flagged")


def test_a_country_code_box_still_takes_the_country_without_a_dialing_code():
    from ajap import fieldmap
    assert fieldmap.derived_profile({"country": "United States"})[
        "phone_country_code"] == "United States"
    assert fieldmap.derived_profile({"country": "United States",
                                     "phone_country_code": "+1"})[
        "phone_country_code"] == "+1"


# ------------------------------------------------------ smaller edges


def test_a_sign_in_that_went_through_is_not_parked_by_words_on_the_next_page(
        store, monkeypatch):
    store.get_or_create_credentials(SITE, "sam@example.com")
    store.update_credentials(SITE, status="created")

    def site(p, payload):
        p.state = dict(FORM)
        p.text = "Welcome back. We sent you an email about your last application."
        return {"clicked": "Sign In"}

    result = _run(store, monkeypatch, Portal(_auth("login"), site))
    assert result.at_submit and _status(store) == "signed_in"


def test_an_alert_that_was_already_on_the_page_is_not_the_sites_answer(
        store, monkeypatch):
    store.get_or_create_credentials(SITE, "sam@example.com")
    store.update_credentials(SITE, status="signed_in")
    banner = ["Our site will be down for maintenance on Sunday (required reading)"]
    portal = Portal(_auth("login", errors=banner),
                    lambda p, payload: {"clicked": "Sign In"})
    result = _run(store, monkeypatch, portal)
    # Nothing new was said, so the click was pressed again, and the password
    # is still not called bad.
    assert len(portal.logins) == 2
    assert _status(store) == "signed_in"


def test_an_account_wall_on_the_employers_own_site_counts_as_a_portal(store):
    from ajap import ats, packet
    cfg = AppConfig(approval_warmup_count=0, portal_warmup_count=5)
    job = {"id": "S1", "url": "https://jobs.supplyhaus.com/job/x/1"}
    assert not packet.hold(cfg, store, job).required          # nothing known yet
    store.meta_set(packet.ATS_KEY + "S1", ats.ACCOUNT)        # the controller's record
    held = packet.hold(cfg, store, job)
    assert held.required and "sites that need an account" in held.line()


def test_the_inbox_password_is_one_of_the_things_never_texted(store):
    from ajap import assistant
    cfg = AppConfig(imap_password="imap-app-secret-77")
    assert "imap-app-secret-77" in assistant._secrets(cfg, store)


def test_a_bare_arrow_on_a_submit_button_is_not_a_next():
    from ajap import pilot
    state = {"url": URL, "field_count": 4}
    view = {"marks": [{"i": 0, "tag": "button", "type": "submit", "label": "→",
                       "in_view": True},
                      {"i": 1, "tag": "button", "type": "submit", "label": "Next",
                       "in_view": True}]}
    click = lambda i: pilot.validate({"action": "click", "mark": i}, state, view,
                                     {}, (), advance=True)
    assert click(0) is None            # the form's own submit, drawn as an arrow
    assert click(1) is not None        # a real Next that posts its step

def test_no_link_from_an_email_is_ever_opened(store, monkeypatch):
    # Verify-your-account with an inbox connected: still yours to tap. The
    # walk reads codes from mail, never where a link in one leads.
    def site(p, payload):
        p.state = _auth("login", url=URL.replace("/apply", "/login"))
        p.text = "Please check your email to verify your account."
        return {"clicked": "Create Account"}

    portal = Portal(_auth("signup"), site)
    box = Box(code="123456")
    result = _run(store, monkeypatch, portal, box=box)
    assert "tap the link" in result.reason and portal.opened == []
    assert box.asked == [] and _status(store) == "unverified"


def test_an_account_from_before_ajap_is_asked_for_even_with_an_inbox(store, monkeypatch):
    def site(p, payload):
        p.state = _auth("login", errors=["Wrong username or password"])
        return {"clicked": "Sign In"}

    portal = Portal(_auth("login"), site)
    box = Box(code="123456")
    first = _run(store, monkeypatch, portal, box=box)
    assert "already has an account" in first.reason and portal.opened == []
    # The next visit asks again without spending another wrong attempt.
    again = Portal(_auth("login"), site)
    second = _run(store, monkeypatch, again, box=box)
    assert again.logins == [] and "already has an account" in second.reason


def test_sign_ins_that_get_no_answer_stop_after_two(store, monkeypatch):
    # A refusal the page words like an alert already on it reads as "no
    # answer"; pressing on at every job would lock the account.
    store.get_or_create_credentials(SITE, "sam@example.com")
    store.update_credentials(SITE, status="signed_in")
    quiet = lambda p, payload: {"clicked": "Sign In"}
    for _ in range(2):
        result = _run(store, monkeypatch, Portal(_auth("login"), quiet))
        assert "got no answer" in result.reason
    third = Portal(_auth("login"), quiet)
    result = _run(store, monkeypatch, third)
    assert third.logins == [] and "no answer from the page 2 times" in result.reason
    assert _status(store) == "signed_in"
    # A sign-in that goes through clears the count.
    store.meta_set("auth_silent:" + SITE, "1")

    def works(p, payload):
        p.state = dict(FORM)
        return {"clicked": "Sign In"}

    assert _run(store, monkeypatch, Portal(_auth("login"), works)).at_submit
    assert store.meta_get("auth_silent:" + SITE) == "0"
