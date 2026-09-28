"""The mock ATS itself: the end-to-end harness is only as good as its employer.

Plain HTTP against a live server — no browser. What matters is that the mock
records exactly what it was sent, keeps multi-page state the way real sites do
(a session, Back re-filled from it, files kept), and enforces its account wall.
"""
from __future__ import annotations

import http.cookiejar
import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request

import pytest

from tests.mock_ats import MockATS
from tests.mock_ats import forms
from tests.mock_ats.server import parse_body


@pytest.fixture
def ats():
    server = MockATS().start()
    yield server
    server.stop()


class Browser:
    """A cookie-keeping client that follows redirects, like a browser tab."""

    def __init__(self, base: str, who: str = ""):
        self.base = base
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        if who:         # how a test browser is told apart (server.WHO_RE)
            self.opener.addheaders = [("User-Agent", f"Mozilla/5.0 AJAPE2E/{who}")]
        self.url = ""

    def get(self, path: str) -> str:
        with self.opener.open(self.base + path) as r:
            self.url = r.geturl()[len(self.base):]
            return r.read().decode()

    def post(self, path: str, fields: dict = None, files: dict = None) -> str:
        body, ctype = multipart(fields or {}, files or {})
        req = urllib.request.Request(self.base + path, data=body,
                                     headers={"Content-Type": ctype})
        with self.opener.open(req) as r:
            self.url = r.geturl()[len(self.base):]
            return r.read().decode()

    def json(self, path: str, data: dict = None):
        req = urllib.request.Request(
            self.base + path, data=None if data is None else json.dumps(data).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())


def multipart(fields: dict, files: dict) -> tuple:
    boundary = "----mock" + secrets.token_hex(8)
    out = []
    for name, value in fields.items():
        for v in (value if isinstance(value, list) else [value]):
            out.append(f'--{boundary}\r\nContent-Disposition: form-data; '
                       f'name="{name}"\r\n\r\n{v}\r\n'.encode())
    for name, (filename, data, ctype) in files.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                   f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode()
                   + data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


PDF = ("Resume.pdf", b"%PDF-1.4 mock resume", "application/pdf")


# ------------------------------------------------------------------ pages


@pytest.mark.parametrize("flavor", sorted(forms.FLAVORS))
def test_every_flavor_renders(ats, flavor):
    # An Ashby posting's form lives on its Application tab's route.
    suffix = "/application" if flavor == "ashby" else ""
    html = Browser(ats.url).get(f"/{flavor}/4242{suffix}")
    assert "<form" in html
    assert "/static/mock.js" in html


def test_jobs_page_links_every_flavor_with_an_apply_button(ats):
    html = Browser(ats.url).get("/jobs")
    for flavor in forms.FLAVORS:
        assert f'href="/{flavor}/' in html
    assert ">Apply</a>" in html


def test_gh_uses_every_label_pattern(ats):
    html = Browser(ats.url).get("/gh/4242")
    assert '<label for="f_first_name">' in html                  # label[for]
    assert 'aria-labelledby="f_email_lbl"' in html                 # aria
    assert 'placeholder="LinkedIn Profile"' in html                # placeholder only
    assert '<label class="wrap">Website' in html                   # wrapping label
    assert 'role="combobox"' in html and "select__input" in html   # react-select
    assert "iti__selected-country" in html                         # phone picker
    assert "size=invisible" in html                                # captcha noise
    # Last Name is required by asterisk alone: no attribute on the input.
    last = html.split('id="f_last_name"')[1].split(">")[0]
    assert "required" not in last


def test_gh_apply_hides_the_form_behind_a_button(ats):
    html = Browser(ats.url).get("/gh-apply/4242")
    assert "Apply for this job</button>" in html
    assert 'novalidate hidden>' in html


def test_ashby_hides_the_form_behind_an_application_tab(ats):
    tab = re.compile(r'<a class="_tab_mock" id="([\w-]+)" role="tab" '
                     r'aria-selected="(true|false)" href="([^"]+)">(\w+)</a>')
    browser = Browser(ats.url)
    overview = browser.get("/ashby/4242")
    assert "<form" not in overview and "<input" not in overview
    assert "Apply" not in overview.replace("Application", "")
    assert tab.findall(overview) == [
        ("job-overview", "true", "/ashby/4242", "Overview"),
        ("job-application-form", "false", "/ashby/4242/application", "Application")]
    application = browser.get("/ashby/4242/application")
    assert '<form id="application"' in application
    assert "Submit Application</button>" in application
    assert [t[1] for t in tab.findall(application)] == ["false", "true"]


def test_ashby_walk_decisions_follow_the_tabs(ats):
    """flow.decide on what the extension would report for each route: the
    overview's Application tab opens the form, and on the form the walk stops
    at Submit Application, never at a tab."""
    from ajap import flow
    tab = re.compile(r'role="tab" aria-selected="(true|false)" href="[^"]+">(\w+)</a>')
    browser = Browser(ats.url)

    def state(html):
        controls = [{"label": label, "type": "tab", "selected": sel == "true"}
                    for sel, label in tab.findall(html)]
        controls += [{"label": b, "type": "submit"}
                     for b in re.findall(r'<button type="submit"[^>]*>([^<]+)</button>', html)]
        return {"controls": controls,
                "field_count": len(re.findall(r"<(?:input|select|textarea)\b", html))}

    first = flow.decide(state(browser.get("/ashby/4242")))
    assert first == flow.Decision(flow.CLICK, "Application")
    assert flow.is_safe_to_click(first.label)
    last = flow.decide(state(browser.get("/ashby/4242/application")))
    assert last.intent == flow.STOP and last.final
    assert last.label == "Submit Application"


def test_ashby_submission_is_recorded(ats):
    browser = Browser(ats.url)
    browser.post("/ashby/4242/submit",
                 {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com"},
                 {"resume": PDF})
    assert browser.url.startswith("/ashby/4242/confirmation")
    status, subs = browser.json("/__submissions?job=4242")
    assert [s["flavor"] for s in subs["submissions"]] == ["ashby"]


def test_wizard_step_one_next_is_a_submit_button(ats):
    html = Browser(ats.url).get("/wizard/4242")
    step1 = html.split('data-step="1"')[1].split('data-step="2"')[0]
    assert '<button type="submit" class="btn primary">Next</button>' in step1


# ------------------------------------------------------------ submissions


def test_gh_submission_is_recorded_with_its_file(ats):
    b = Browser(ats.url)
    html = b.post("/gh/4242/submit", {"first_name": "Ada", "privacy_consent": "yes"},
                  {"resume": PDF})
    assert "Thank you for applying" in html
    assert b.url.startswith("/gh/4242/confirmation")
    [sub] = ats.submissions(job="4242")
    assert sub["flavor"] == "gh"
    assert sub["fields"]["first_name"] == "Ada"
    assert sub["files"]["resume"] == {"filename": "Resume.pdf", "size": len(PDF[1]),
                                      "content_type": "application/pdf"}


def test_empty_file_inputs_are_not_recorded_as_files(ats):
    Browser(ats.url).post("/gh/1/submit", {"first_name": "Ada"},
                          {"cover_letter": ("", b"", "application/octet-stream")})
    assert ats.submissions()[0]["files"] == {}


def test_submissions_hook_filters_by_job_and_reset_clears(ats):
    b = Browser(ats.url)
    b.post("/gh/1/submit", {"first_name": "A"})
    b.post("/evil/2/submit", {"first_name": "B"})
    assert len(b.json("/__submissions")[1]["submissions"]) == 2
    assert [s["flavor"] for s in b.json("/__submissions?job=2")[1]["submissions"]] == ["evil"]
    assert b.json("/__reset", {})[1] == {"ok": True}
    assert b.json("/__submissions")[1]["submissions"] == []


def test_wizard_validates_server_side_then_records(ats):
    b = Browser(ats.url)
    body, ctype = multipart({"first_name": "A"}, {})
    req = urllib.request.Request(ats.url + "/wizard/7/submit", data=body,
                                 headers={"Content-Type": ctype})
    with pytest.raises(urllib.error.HTTPError) as err:
        b.opener.open(req)
    assert err.value.code == 422
    assert "resume" in json.loads(err.value.read())["errors"]

    complete = {"first_name": "A", "last_name": "B", "email": "a@b.co", "phone": "1",
                "school": "su", "degree": "ba", "major": "CS", "grad_month": "May",
                "grad_year": "2027", "adult": "1", "project": "A robot."}
    body, ctype = multipart(complete, {"resume": PDF})
    req = urllib.request.Request(ats.url + "/wizard/7/submit", data=body,
                                 headers={"Content-Type": ctype})
    with b.opener.open(req) as r:
        data = json.loads(r.read())
    assert data["ok"] and "Thank you for applying" in data["html"]
    assert ats.submissions(job="7")[0]["fields"]["grad_month"] == "May"


def test_drafts_are_kept_per_page(ats):
    b = Browser(ats.url)
    b.json("/__draft", {"flavor": "multi", "job": "9", "page": 1,
                        "values": {"first_name": "Ada"}})
    b.json("/__draft", {"flavor": "multi", "job": "9", "page": 2,
                        "values": {"major": "CS"}})
    assert ats.drafts("multi", "9") == {"1": {"first_name": "Ada"},
                                        "2": {"major": "CS"}}
    assert b.json("/__drafts?job=9")[1]["drafts"]["multi/9"]["2"] == {"major": "CS"}


# ----------------------------------------------------------------- multi

PAGE1 = {"first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com",
         "phone": "5550100"}
PAGE2 = {"school": "2", "degree": "2", "major": "CS", "grad_date": "May 2027",
         "work_auth": "yes", "sponsorship": "no"}


def test_multi_requires_each_page_before_the_next(ats):
    b = Browser(ats.url)
    assert b.get("/multi/5") and b.url == "/multi/5/1"
    html = b.post("/multi/5/1", PAGE1)             # no resume
    assert b.url == "/multi/5/1"
    assert 'role="alert"' in html and "Resume is required" in html
    assert 'value="Ada"' in html                    # what you typed survives
    b.get("/multi/5/3")                             # cannot skip ahead
    assert b.url == "/multi/5/1"


def test_multi_back_is_prefilled_and_keeps_the_file(ats):
    b = Browser(ats.url)
    b.post("/multi/5/1", PAGE1, {"resume": PDF})
    assert b.url == "/multi/5/2"
    back = b.get("/multi/5/1")
    assert 'value="Lovelace"' in back
    assert "Current file: Resume.pdf" in back
    # With a file on record the input is no longer required, so going back and
    # forward without re-uploading works.
    b.post("/multi/5/1", dict(PAGE1, first_name="Augusta"))
    assert b.url == "/multi/5/2"


def test_multi_submission_merges_pages_and_reflects_later_edits(ats):
    b = Browser(ats.url)
    b.post("/multi/5/1", PAGE1, {"resume": PDF})
    b.post("/multi/5/2", PAGE2)
    b.post("/multi/5/3", {"gender": "f"})          # certify missing
    assert b.url == "/multi/5/3"
    b.get("/multi/5/1")                             # back, edit, forward again
    b.post("/multi/5/1", dict(PAGE1, first_name="Augusta"))
    b.post("/multi/5/2", PAGE2)
    html = b.post("/multi/5/3", {"gender": "f", "certify": "yes"})
    assert "Thank you for applying" in html
    [sub] = ats.submissions(job="5")
    assert sub["fields"]["first_name"] == "Augusta"
    assert sub["fields"]["major"] == "CS" and sub["fields"]["certify"] == "yes"
    assert sub["files"]["resume"]["filename"] == "Resume.pdf"
    # The session is spent: starting again starts from page 1.
    b.get("/multi/5/2")
    assert b.url == "/multi/5/1"


def test_multi_a_revisited_page_replaces_its_values(ats):
    """An unticked box or unanswered radio sends nothing — a re-POST of the
    page must clear what the earlier visit set, not keep it."""
    b = Browser(ats.url)
    b.post("/multi/6/1", PAGE1, {"resume": PDF})
    b.post("/multi/6/2", PAGE2)
    b.get("/multi/6/2")
    html = b.post("/multi/6/2", {k: v for k, v in PAGE2.items() if k != "sponsorship"})
    assert b.url == "/multi/6/2" and "is required" in html


# ---------------------------------------------------------------- portal

SIGNUP = {"email": "ada@example.com", "password": "S3cret-pass",
          "confirm_password": "S3cret-pass", "terms": "yes"}


def test_portal_signup_then_application(ats):
    b = Browser(ats.url)
    html = b.get("/portal/11")
    assert "Create an account to apply" in html and 'autocomplete="new-password"' in html
    b.post("/portal/11/signup", SIGNUP)
    assert b.url == "/portal/11/apply/1"
    assert ats.accounts("portalcorp") == {"ada@example.com": "S3cret-pass"}
    b.post("/portal/11/apply/1", PAGE1, {"resume": PDF})
    assert b.url == "/portal/11/apply/2"
    html = b.post("/portal/11/apply/2", {"work_auth": "1", "sponsorship": "0",
                                         "terms": "yes"})
    assert "Thank you for applying" in html
    assert ats.submissions(job="11")[0]["fields"]["sponsorship"] == "0"


def test_portal_signup_errors(ats):
    b = Browser(ats.url)
    html = b.post("/portal/11/signup", dict(SIGNUP, confirm_password="nope"))
    assert "Passwords do not match" in html and b.url == "/portal/11/signup"
    b.post("/portal/11/signup", SIGNUP)
    html = Browser(ats.url).post("/portal/12/signup", SIGNUP)
    assert "already exists" in html


def test_portal_application_is_behind_the_wall(ats):
    b = Browser(ats.url)
    b.get("/portal/11/apply/1")
    assert b.url == "/portal/11"
    b.post("/portal/11/apply/1", PAGE1)
    assert b.url == "/portal/11"


def test_portal_signin_wrong_password_then_right(ats):
    Browser(ats.url).post("/portal/11/signup", SIGNUP)
    b = Browser(ats.url)
    assert "<h1>Sign in</h1>" in b.get("/portal-signin/12")
    html = b.post("/portal-signin/12/signin", {"email": SIGNUP["email"],
                                               "password": "wrong-password"})
    assert "Invalid email or password" in html and 'role="alert"' in html
    b.post("/portal-signin/12/signin", {"email": SIGNUP["email"],
                                        "password": SIGNUP["password"]})
    assert b.url == "/portal-signin/12/apply/1"
    assert [l["ok"] for l in ats.logins()] == [False, True]


def test_portal_accounts_are_per_employer(ats):
    Browser(ats.url).post("/portal/11/signup", SIGNUP)
    html = Browser(ats.url).post("/portal-verify/13/signup", SIGNUP)
    assert "already exists" not in html


def test_portal_verify_needs_the_emailed_code(ats):
    b = Browser(ats.url)
    html = b.post("/portal-verify/13/signup", SIGNUP)
    assert b.url == "/portal-verify/13/verify"
    assert 'autocomplete="one-time-code"' in html
    assert ats.accounts("globex") == {}             # not until verified
    b.post("/portal-verify/13/verify", {"code": "not-it"})
    assert b.url == "/portal-verify/13/verify"
    code = b.json("/__last_code")[1]["code"]
    assert len(code) == 6 and code.isdigit()
    b.post("/portal-verify/13/verify", {"code": code})
    assert b.url == "/portal-verify/13/apply/1"
    assert ats.accounts("globex") == {"ada@example.com": SIGNUP["password"]}


def test_portal_sms_takes_the_texted_code_one_digit_per_box(ats):
    b = Browser(ats.url)
    html = b.post("/portal-sms/14/signup", SIGNUP)
    assert b.url == "/portal-sms/14/verify"
    assert html.count('maxlength="1"') == 6 and "Submit code" in html
    assert "texted" in html and "Resend code</a>" in html
    first = b.json("/__last_code")[1]["code"]
    b.get("/portal-sms/14/resend")                   # a new code replaces it
    assert b.url == "/portal-sms/14/verify"
    code = b.json("/__last_code")[1]["code"]
    if first != code:
        b.post("/portal-sms/14/verify", {"d": list(first)})
        assert b.url == "/portal-sms/14/verify", "the old code no longer works"
    b.post("/portal-sms/14/verify", {"d": list(code)})
    assert b.url == "/portal-sms/14/apply/1"
    assert ats.accounts("initech") == {"ada@example.com": SIGNUP["password"]}


def test_each_employer_portal_has_its_own_host(ats):
    """AJAP keys accounts by host; on one loopback host every employer would
    share an account."""
    assert ats.job_url("portal", 1).startswith(f"http://127.0.0.1:{ats.port}/")
    assert ats.job_url("portal-signin", 1).startswith("http://127.0.0.1:")
    assert ats.job_url("portal-verify", 1).startswith(
        f"http://globex.localhost:{ats.port}/")
    assert ats.job_url("portal-sms", 1).startswith("http://initech.localhost:")


# ----------------------------------------------------------------- parsing


def test_parse_body_handles_urlencoded_repeats_and_multipart():
    fields, files = parse_body("application/x-www-form-urlencoded",
                               b"skills=py&skills=go&name=A+B&empty=")
    assert fields == {"skills": ["py", "go"], "name": "A B", "empty": ""}
    body, ctype = multipart({"skills": ["py", "go"]}, {"resume": PDF})
    fields, files = parse_body(ctype, body)
    assert fields == {"skills": ["py", "go"]}
    assert files["resume"]["size"] == len(PDF[1])


def test_option_text_maps_submitted_values_back():
    spec = next(f for f in forms.schema("gh") if f["name"] == "race")
    assert forms.option_text(spec, "2") == "Asian"
    assert forms.option_text(spec, "zzz") == "zzz"


def test_logout_expires_sessions_but_keeps_accounts(ats):
    b = Browser(ats.url)
    b.post("/portal/11/signup", SIGNUP)
    assert b.get("/portal/11") and b.url == "/portal/11/apply/1"
    assert b.json("/__logout", {})[1] == {"ok": True}
    b.get("/portal-signin/12")
    assert b.url == "/portal-signin/12"             # has to sign in again
    assert ats.accounts("portalcorp") == {"ada@example.com": SIGNUP["password"]}


def test_expire_sessions_signs_everyone_out(ats):
    b = Browser(ats.url)
    b.post("/portal/11/signup", SIGNUP)
    ats.expire_sessions()
    b.get("/portal/11")
    assert b.url == "/portal/11"


def test_draft_log_keeps_every_autosave_in_order(ats):
    b = Browser(ats.url)
    for n in range(3):
        b.json("/__draft", {"flavor": "gh", "job": "3", "page": 1,
                            "values": {"first_name": "A" * n}})
    assert [d["values"]["first_name"] for d in ats.draft_log("gh", "3")] == ["", "A", "AA"]
    assert ats.drafts("gh", "3") == {"1": {"first_name": "AA"}}


def test_phone_picker_is_declared_but_rendered_by_the_phone_field(ats):
    html = Browser(ats.url).get("/gh/4242")
    assert html.count('name="phone_country"') == 1
    assert 'data-field="phone_country"' not in html


# ------------------------------------------------------ several applicants


def test_citizens_posting_is_marked_in_its_listing_not_its_form(ats):
    listing = ats.listing("citizens", 21)
    assert listing["sponsorship"] == "U.S. Citizenship is Required"
    assert listing["url"] == f"{ats.url}/citizens/21"
    assert "sponsorship" not in ats.listing("gh", 21)
    b = Browser(ats.url)
    html = b.get("/citizens/21")
    assert 'action="/citizens/21/submit"' in html
    b.post("/citizens/21/submit", {"first_name": "Ada", "email": "a@example.com"},
           {"resume": PDF})
    assert b.url.startswith("/citizens/21/confirmation")


def test_submissions_name_the_browser_and_the_applicant(ats):
    for who, email, first in (("alex", "Alex@Example.com", "Alex"),
                              ("blair", "blair@example.com", "Blair")):
        Browser(ats.url, who).post("/gh/31/submit", {
            "first_name": first, "last_name": "Test", "email": email})
    alex = ats.submissions(job=31, who="alex")
    assert len(alex) == 1 and len(ats.submissions(job=31)) == 2
    assert alex[0]["applicant"] == {"email": "alex@example.com",
                                    "first_name": "Alex", "last_name": "Test"}
    status, body = Browser(ats.url).json("/__submissions?job=31&who=blair")
    assert [s["applicant"]["first_name"] for s in body["submissions"]] == ["Blair"]


def test_drafts_are_kept_per_browser_for_the_same_job(ats):
    Browser(ats.url, "alex").json("/__draft", {"flavor": "gh", "job": "32", "page": 1,
                                               "values": {"first_name": "Alex"}})
    Browser(ats.url, "blair").json("/__draft", {"flavor": "gh", "job": "32", "page": 1,
                                                "values": {"first_name": "Blair"}})
    assert ats.drafts("gh", 32, who="alex") == {"1": {"first_name": "Alex"}}
    assert ats.drafts("gh", 32, who="blair") == {"1": {"first_name": "Blair"}}
    assert ats.drafts("gh", 32) == {"1": {"first_name": "Blair"}}     # latest
    assert [d["who"] for d in ats.draft_log("gh", 32)] == ["alex", "blair"]
    assert Browser(ats.url).json("/__drafts?job=32&who=alex")[1]["drafts"] == {
        "gh/32": {"1": {"first_name": "Alex"}}}


def test_codes_are_kept_per_email(ats):
    a, b = Browser(ats.url, "alex"), Browser(ats.url, "blair")
    a.post("/portal-verify/33/signup", dict(SIGNUP, email="alex@example.com"))
    b.post("/portal-verify/33/signup", dict(SIGNUP, email="blair@example.com"))
    code_a, code_b = ats.last_code("alex@example.com"), ats.last_code("blair@example.com")
    assert code_a and code_b and ats.last_code() == code_b
    assert a.json("/__last_code?email=alex@example.com")[1]["code"] == code_a
    a.post("/portal-verify/33/verify", {"code": code_a})
    b.post("/portal-verify/33/verify", {"code": code_b})
    assert a.url == b.url == "/portal-verify/33/apply/1"
    assert set(ats.accounts("globex")) == {"alex@example.com", "blair@example.com"}


def test_logout_can_sign_out_one_browser_only(ats):
    a, b = Browser(ats.url, "alex"), Browser(ats.url, "blair")
    a.post("/portal/34/signup", dict(SIGNUP, email="alex@example.com"))
    b.post("/portal/34/signup", dict(SIGNUP, email="blair@example.com"))
    assert a.json("/__logout?who=alex", {})[1] == {"ok": True}
    a.get("/portal/34")
    b.get("/portal/34")
    assert a.url == "/portal/34" and b.url == "/portal/34/apply/1"
    ats.expire_sessions("blair")
    b.get("/portal/34")
    assert b.url == "/portal/34"
    a.post("/portal-signin/35/signin", {"email": "alex@example.com",
                                        "password": SIGNUP["password"]})
    assert ats.logins()[-1] == {"tenant": "portalcorp", "email": "alex@example.com",
                                "ok": True, "who": "alex"}
