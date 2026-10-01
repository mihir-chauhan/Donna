"""Account walls of the hard ATSs, in a real (headless) Chromium with the real
extension, built from what the live sites showed on 2026-09-30.

  workday   BirchTech's Create Account page as captured: the password rules,
            an opacity-0 terms checkbox, a transparent click_filter over
            Create Account, a clipped "beecatcher" honeypot, a header "Sign
            In" that opens a menu, and "Already have an account? Sign In"
            under the form. Create Account POSTs /register; a tenant that
            wants verification sends the tab to /login with a note, and signing
            in before the link is tapped fails with "your account may need
            verification" (Workday's cx-jobs bundle does exactly this).
  auth0     iCIMS's central login (login.icims.eu): a sign-in form with a
            "Sign up" link, where an email that already has an account
            refuses any password AJAP makes up.
  sf        a SuccessFactors-style sign-up: retype email, first and last
            name, a privacy box.
  oracle    Oracle-style: an email, then a six-box code the site emails.
  sr        a SmartRecruiters-style form whose Next is a web component the
            rules cannot see: the pilot finds it.

Nothing here touches the internet; the "inbox" is a fake that reads what the
server "sent". Skipped when Playwright's Chromium is not installed.
"""
import json
import os
import shutil
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

playwright = pytest.importorskip("playwright.sync_api")

from ajap import bridge as bridge_mod, deterministic, inbox as inbox_mod  # noqa: E402
from ajap.config import AppConfig  # noqa: E402
from ajap.deterministic import AutofillAgent  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ------------------------------------------------------------------ pages

WD_HEAD = """<!doctype html><html><head><title>%s</title><style>
body{font-family:sans-serif;margin:0} header{height:60px;background:#eee}
.cb{position:relative;width:24px;height:24px;display:inline-block}
.cb input{position:absolute;inset:0;opacity:0;margin:0;width:24px;height:24px}
.cb span{position:absolute;inset:0;border:1px solid #333}
.btnwrap{position:relative;width:376px;height:40px}
.btnwrap button{width:376px;height:40px}
.btnwrap [data-automation-id=click_filter]{position:absolute;inset:0}
.hp{position:relative;height:0}
.hp input{position:absolute;width:1px;height:1px;clip:rect(1px,1px,1px,1px);
  clip-path:polygon(0 0,0 0,0 0,0 0);overflow:hidden}
</style></head><body>
<header><button data-automation-id="utilityButtonSignIn" type="button"
 onclick="document.getElementById('menu').hidden=false">Sign In</button>
<div id="menu" hidden>Candidate Home</div></header>
<main><h2>Grid Software Intern - Summer 2027</h2>
<ol><li>Create Account/Sign In</li><li>My Information</li><li>Review</li></ol>
"""

WD_SIGNUP = WD_HEAD % "Create Account - Logo" + """
<div data-automation-id="signInContent"><h3 id="authViewTitle">Create Account</h3>
<div data-automation-id="passwordRulesList"><p>Password Requirements:</p><ul>
<li>A special character</li><li>A minimum of 8 characters</li></ul></div>
<form data-automation-id="signInFormo" onsubmit="return false">
<div data-automation-id="formField-email"><label for="input-4">Email Address*</label>
<input type="text" data-automation-id="email" id="input-4" aria-required="true" autocomplete="email"></div>
<div data-automation-id="formField-password"><label for="input-5">Password*</label>
<input type="password" data-automation-id="password" id="input-5" autocomplete="new-password"></div>
<div data-automation-id="formField-verifyPassword"><label for="input-6">Verify New Password*</label>
<input type="password" data-automation-id="verifyPassword" id="input-6" autocomplete="new-password"></div>
<p>We will email you a link to verify your account after you create it.</p>
<div><span class="cb"><input id="input-9" type="checkbox" aria-checked="false"
 data-automation-id="createAccountCheckbox"><span></span></span>
<label for="input-9">Yes, I have read and consent to the terms and conditions</label></div>
<div data-automation-id="errorMessage" id="err" hidden></div>
<div class="btnwrap"><div aria-label="Create Account" role="button" tabindex="0"
 data-automation-id="click_filter" id="cf"></div>
<button type="submit" data-automation-id="createAccountSubmitButton" tabindex="-2"
 aria-hidden="true">Create Account</button></div></form>
<div>Already have an account?<button data-automation-id="signInLink"
 onclick="location.href='/wd/login'">Sign In</button></div>
<div><button data-automation-id="forgotPasswordLink">Forgot your password?</button></div>
</div>
<div class="hp"><label for="bee">Enter website. This input is for robots only, do
not enter if you're human.</label><input data-automation-id="beecatcher" id="bee"
 name="website" type="text"></div></main>
<script>
document.getElementById('cf').addEventListener('click', async () => {
  const v = (id) => document.querySelector('[data-automation-id=' + id + ']').value;
  const box = document.querySelector('[data-automation-id=createAccountCheckbox]');
  const err = document.getElementById('err');
  if (v('password') !== v('verifyPassword') || !box.checked || !v('email')) {
    err.hidden = false; err.textContent = 'Error: check the highlighted fields'; return;
  }
  const r = await fetch('/wd/register', {method: 'POST', body: JSON.stringify(
    {username: v('email'), password: v('password'), website: v('beecatcher')})});
  const j = await r.json();
  if (j.message) { err.hidden = false; err.textContent = j.message; return; }
  if (j.verify) { sessionStorage.msg = j.verify; location.assign('/wd/login'); return; }
  location.assign('/wd/apply/form');
});
</script></body></html>"""

WD_LOGIN = WD_HEAD % "Sign In" + """
<div data-automation-id="signInContent"><h3>Sign In</h3>
<div role="alert" id="alert" data-automation-id="alertMessage" hidden></div>
<form onsubmit="return false">
<label for="e">Email Address*</label><input type="text" data-automation-id="email" id="e" autocomplete="email">
<label for="p">Password*</label><input type="password" data-automation-id="password" id="p" autocomplete="current-password">
<div data-automation-id="errorMessage" id="err" hidden></div>
<div class="btnwrap"><div aria-label="Sign In" role="button" tabindex="0"
 data-automation-id="click_filter" id="cf"></div>
<button type="submit" data-automation-id="signInSubmitButton" tabindex="-2" aria-hidden="true">Sign In</button></div>
</form>
<div>Don't have an account?<button data-automation-id="createAccountLink"
 onclick="location.href='/wd/apply/applyManually'">Create Account</button></div>
<div id="blurb" hidden></div>
</div></main>
<script>
if (sessionStorage.msg) { const a = document.getElementById('alert');
  a.hidden = false; a.textContent = sessionStorage.msg; delete sessionStorage.msg; }
document.getElementById('cf').addEventListener('click', async () => {
  const r = await fetch('/wd/login', {method: 'POST', body: JSON.stringify(
    {username: document.getElementById('e').value, password: document.getElementById('p').value})});
  const j = await r.json();
  if (j.type === 'ERROR') {
    const err = document.getElementById('err'); err.hidden = false; err.textContent = j.message;
    if (j.showResendVerification) { const b = document.getElementById('blurb'); b.hidden = false;
      b.textContent = "Still can't sign in? Be sure to check your spam folder, your account may need verification"; }
    return;
  }
  location.assign('/wd/apply/form');
});
</script></body></html>"""

WD_POSTING = """<!doctype html><title>Job</title><h1>Software Development Intern</h1>
<p>BirchTech is hiring an intern.</p>
<a class="btn" href="/wd/apply/applyManually" role="button">Apply</a>"""

WD_FORM = """<!doctype html><title>My Information</title><h2>My Information</h2>
<label for=f>Given Name(s)</label><input id=f name=first>
<button type=button>Submit</button>"""

AUTH0_LOGIN = """<!doctype html><title>Log in to Sonor</title>
<main><h1>Welcome</h1><p>Log in to Sonor to continue.</p>
<form method=post action="/auth0/login"><label for=u>Email address</label>
<input id=u name=username type=text autocomplete=username>
<label for=p>Password</label><input id=p name=password type=password autocomplete=current-password>
<a href="/auth0/forgot">Forgot password?</a>
<button type=submit name=action value=default>Continue</button></form>
<p>Don't have an account? <a href="/auth0/signup">Sign up</a></p>
<div role=alert id=err>%s</div></main>"""

AUTH0_SIGNUP = """<!doctype html><title>Sign up for Sonor</title>
<main><h1>Create Your Account</h1>
<form method=post action="/auth0/signup"><label for=u>Email address</label>
<input id=u name=email type=email autocomplete=email>
<label for=p>Password</label><input id=p name=password type=password autocomplete=new-password>
<button type=submit>Continue</button></form>
<p>Already have an account? <a href="/auth0/login">Log in</a></p>
<div role=alert>%s</div></main>"""

SF_SIGNUP = """<!doctype html><title>Create an Account</title>
<h1>Create an Account</h1><form method=post action="/sf/create">
<label for=a>Email *</label><input id=a name=email type=email>
<label for=b>Retype Email *</label><input id=b name=email2 type=email>
<label for=c>Choose Password *</label><input id=c name=pw type=password>
<label for=d>Retype Password *</label><input id=d name=pw2 type=password>
<label for=e>First Name *</label><input id=e name=fn type=text>
<label for=f>Last Name *</label><input id=f name=ln type=text>
<label><input type=checkbox name=privacy value=1> I have read and accept the Data Privacy Statement</label>
<label><input type=checkbox name=news value=1> Send me marketing newsletters</label>
<button type=submit>Create Account</button></form>
<p>Already have an account? <a href="/sf/login">Sign In</a></p>"""

TALEO_LOGIN = """<!doctype html><title>Applicant Login</title>
<p>Welcome. You are not signed in.</p><h2>Returning user</h2>
<form method=post action="/taleo/login"><label for=u>*User Name</label>
<input id=u name=username type=text><label for=p>*Password</label>
<input id=p name=password type=password><button type=submit>Login</button></form>
<a href="/taleo/forgot">FORGOT YOUR PASSWORD?</a>
<p>Don't have an account?</p>
<input type=button value="Create a New Account" onclick="location.href='/taleo/new'">
<input type=button value="Apply as Guest">
<div role=alert>%s</div>"""

TALEO_NEW = """<!doctype html><title>New User Registration</title>
<h2>New User Registration</h2><form method=post action="/taleo/register">
<label for=u>*User Name</label><input id=u name=username type=text>
<label for=p>*Password</label><input id=p name=pw type=password>
<label for=q>*Re-enter Password</label><input id=q name=pw2 type=password>
<label for=e>*Email Address</label><input id=e name=email type=text>
<label for=f>*Re-enter Email Address</label><input id=f name=email2 type=text>
<button type=submit>Register</button></form><div role=alert>%s</div>"""

ORACLE_START = """<!doctype html><title>Apply</title><h1>Apply for Intern</h1>
<form method=post action="/oracle/email"><label for=e>Email Address</label>
<input id=e name=email type=email>
<button type=submit>Next</button></form>"""

ORACLE_CODE = """<!doctype html><title>Verify</title>
<h1>Confirm your identity</h1><p>Enter the verification code we sent to your email.</p>
<form method=post action="/oracle/code">%s
<button type=submit>Verify</button></form><div role=alert>%s</div>"""

# Eightfold (Prairie Tractor): the posting has a resume matcher's upload and an
# Apply Now; the form behind it marks every box autocomplete=one-time-code.
EF_POSTING = """<!doctype html><title>Part-Time Student</title><h1>Part-Time Student</h1>
<button type=button onclick="location.href='/ef/apply'">Apply Now</button>
<div><h3>Find out how well you match with this job</h3>
<label for=m>Upload your resume</label><input id=m type=file></div>
<p>Job description.</p>"""

EF_FORM = """<!doctype html><title>Application</title><h2>Application for Part-Time Student</h2>
<label for=a>Legal First Name *</label><input id=a name=first autocomplete=one-time-code>
<label for=b>Legal Last Name *</label><input id=b name=last autocomplete=one-time-code>
<label for=c>Email *</label><input id=c name=email autocomplete=one-time-code>
<label for=d>Phone Number</label><input id=d name=phone type=tel autocomplete=one-time-code>
<label for=e>City</label><input id=e name=city autocomplete=one-time-code>
<button type=button>Submit application</button>"""

# What must stay un-pressed: a "quick apply" whose one optional box AJAP has
# no answer for, and an upload-only page whose Apply posts a form.
QUICK_APPLY = """<!doctype html><title>Quick apply</title><h1>Intern</h1>
<form method=post action="/quick/submit"><label for=n>Newsletter nickname</label>
<input id=n name=nick type=text><button type=submit>Apply</button></form>"""

UPLOAD_APPLY = """<!doctype html><title>Quick apply</title><h1>Intern</h1>
<form method=post action="/quick/submit"><label for=r>Portfolio (optional)</label>
<input id=r name=portfolio type=file><button type=submit>Apply</button></form>"""

SR_FORM = """<!doctype html><title>Easy apply - Intern - Medivo</title>
<h1>Personal information</h1>
<label for=f>First name</label><input id=f name=first>
<label for=l>Last name</label><input id=l name=last>
<x-footer></x-footer>
<script>
customElements.define('x-footer', class extends HTMLElement {
  connectedCallback() {
    const r = this.attachShadow({mode: 'closed'});
    r.innerHTML = '<span id=n tabindex=0 style="display:inline-block;padding:10px;cursor:pointer;width:80px">Next</span>';
    r.getElementById('n').addEventListener('click', () => location.href = '/sr/review');
  }
});
</script>"""

SR_REVIEW = """<!doctype html><title>Review</title><h1>Review</h1>
<button type=button>Submit application</button>"""


class Portal:
    """The sites' server side: accounts, what was "emailed", what was posted."""

    def __init__(self):
        self.reset()

    def reset(self, verify=True, existing=None):
        self.verify = verify
        # email -> {"password", "verified"}
        self.accounts = dict(existing or {})
        self.mail = []          # (kind, value, at)
        self.posts = []
        self.oracle_code = "482913"


PORTAL = Portal()


def _code_boxes(n=6):
    return "".join(f'<input name=c{i} maxlength=1 aria-label="Digit {i + 1}" '
                   f'style="width:30px">' for i in range(n))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, status=200, kind="text/html; charset=utf-8", headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj):
        self._send(json.dumps(obj), kind="application/json")

    def _redirect(self, where):
        self._send("", status=303, headers={"Location": where})

    def _form(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode()
        if raw.startswith("{"):
            return json.loads(raw)
        return {k: v[0] for k, v in parse_qs(raw).items()}

    def do_GET(self):
        path = urlsplit(self.path).path
        q = parse_qs(urlsplit(self.path).query)
        pages = {"/wd/job/R7031": WD_POSTING, "/wd/apply/applyManually": WD_SIGNUP,
                 "/wd/login": WD_LOGIN, "/wd/apply/form": WD_FORM,
                 "/auth0/job": AUTH0_LOGIN % "",
                 "/auth0/login": AUTH0_LOGIN % ("Wrong username or password"
                                                if "refused" in self.path else ""),
                 "/auth0/signup": AUTH0_SIGNUP % "", "/auth0/form": WD_FORM,
                 "/sf/job": SF_SIGNUP, "/sf/form": WD_FORM,
                 "/oracle/job": ORACLE_START, "/oracle/form": WD_FORM,
                 "/taleo/job": TALEO_LOGIN % "", "/taleo/new": TALEO_NEW % "",
                 "/taleo/form": WD_FORM,
                 "/sr/job": SR_FORM, "/sr/review": SR_REVIEW,
                 "/ef/job": EF_POSTING, "/ef/apply": EF_FORM,
                 "/quick/text": QUICK_APPLY, "/quick/upload": UPLOAD_APPLY}
        if path == "/wd/activate":
            email = q.get("u", [""])[0]
            if email in PORTAL.accounts:
                PORTAL.accounts[email]["verified"] = True
            return self._send("<!doctype html><title>Verified</title><p>Your account "
                              "is verified. You can now sign in.</p>")
        if path == "/oracle/code":
            return self._send(ORACLE_CODE % (_code_boxes(), ""))
        body = pages.get(path)
        if body is None:
            return self._send("not found", status=404)
        return self._send(body)

    def do_POST(self):
        path = urlsplit(self.path).path
        form = self._form()
        PORTAL.posts.append((path, {k: v for k, v in form.items()
                                    if "pass" not in k and k not in ("pw", "pw2")}))
        if path == "/wd/register":
            if form.get("website"):
                return self._json({"message": "Something went wrong", "type": "ERROR"})
            email = form["username"]
            if email in PORTAL.accounts:
                return self._json({"message": "An account with this email address "
                                              "already exists.", "type": "ERROR"})
            PORTAL.accounts[email] = {"password": form["password"],
                                      "verified": not PORTAL.verify}
            if PORTAL.verify:
                PORTAL.mail.append(("link", f"http://{self.headers['Host']}"
                                            f"/wd/activate?u={email}", time.time()))
                return self._json({"verify": "Your account has been created. Please "
                                             "check your email to verify your account "
                                             "before signing in."})
            return self._json({})
        if path == "/wd/login":
            acct = PORTAL.accounts.get(form.get("username"))
            if not acct or acct["password"] != form.get("password"):
                return self._json({"type": "ERROR", "message": "You may have entered "
                                   "the wrong email address or password or your "
                                   "account might be locked."})
            if not acct["verified"]:
                return self._json({"type": "ERROR", "showResendVerification": True,
                                   "message": "You may have entered the wrong email "
                                   "address or password or your account might be locked."})
            return self._json({"type": "SUCCESS"})
        if path == "/auth0/login":
            acct = PORTAL.accounts.get(form.get("username"))
            if not acct or acct["password"] != form.get("password"):
                # Auth0 answers a refused sign-in from another URL.
                return self._redirect("/auth0/login?state=refused")
            return self._redirect("/auth0/form")
        if path == "/auth0/signup":
            if form.get("email") in PORTAL.accounts:
                return self._send(AUTH0_SIGNUP % "The user already exists.")
            PORTAL.accounts[form["email"]] = {"password": form["password"], "verified": True}
            return self._redirect("/auth0/form")
        if path == "/sf/create":
            ok = (form.get("email") and form.get("email") == form.get("email2")
                  and form.get("pw") and form.get("pw") == form.get("pw2")
                  and form.get("fn") and form.get("ln") and form.get("privacy")
                  and not form.get("news"))
            if not ok:
                return self._send(SF_SIGNUP.replace("<h1>", "<div role=alert>Please "
                                  "complete all required fields</div><h1>"))
            PORTAL.accounts[form["email"]] = {"password": form["pw"], "verified": True}
            return self._redirect("/sf/form")
        if path == "/taleo/login":
            acct = PORTAL.accounts.get(form.get("username"))
            if not acct or acct["password"] != form.get("password"):
                return self._send(TALEO_LOGIN % "The user name or password is incorrect")
            return self._redirect("/taleo/form")
        if path == "/taleo/register":
            ok = (form.get("username") and form.get("pw") and form.get("pw") == form.get("pw2")
                  and form.get("email") and form.get("email") == form.get("email2"))
            if not ok:
                return self._send(TALEO_NEW % "Please fill in all mandatory fields")
            PORTAL.accounts[form["username"]] = {"password": form["pw"], "verified": True}
            return self._redirect("/taleo/form")
        if path == "/oracle/email":
            PORTAL.mail.append(("code", PORTAL.oracle_code, time.time()))
            return self._redirect("/oracle/code")
        if path == "/oracle/code":
            code = "".join(form.get(f"c{i}", "") for i in range(6))
            if code == PORTAL.oracle_code:
                return self._redirect("/oracle/form")
            return self._send(ORACLE_CODE % (_code_boxes(), "That code is not valid"))
        return self._send("not found", status=404)


class FakeInbox:
    """What the portal "emailed", read the way ajap.inbox.Inbox is."""

    def __init__(self):
        self.asked = []

    def wait_for_code(self, since, hosts=(), names=(), timeout=None, halted=None):
        self.asked.append(("code", ""))
        for k, value, at in reversed(PORTAL.mail):
            if k == "code" and at >= since - 5:
                return value
        return ""


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    tmp = str(tmp_path_factory.mktemp("hardats"))
    ext = os.path.join(tmp, "extension")
    shutil.copytree(os.path.join(ROOT, "extension"), ext,
                    ignore=shutil.ignore_patterns("bridge_port.json"))
    server = ThreadingHTTPServer(("127.0.0.1", _free_port()), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    bridge = bridge_mod.Bridge(port=_free_port(), extension_dir=ext)
    assert bridge.start(), bridge.bind_error
    try:
        pw = sync_playwright().start()
    except Exception as e:                           # pragma: no cover
        pytest.skip(f"no Playwright: {e}")
    try:
        ctx = pw.chromium.launch_persistent_context(
            os.path.join(tmp, "profile"), channel="chromium", headless=True,
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            viewport={"width": 1100, "height": 900})
    except Exception as e:                           # pragma: no cover
        pw.stop()
        pytest.skip(f"no Chromium for Playwright: {e}")
    yield {"ctx": ctx, "bridge": bridge,
           "a": f"http://127.0.0.1:{server.server_address[1]}"}
    ctx.close()
    pw.stop()
    bridge.stop()
    server.shutdown()


def _walk(live, store, path, company="BirchTech", inbox=None, monkeypatch=None,
          **cfgkw):
    url = live["a"] + path
    listing = {"id": "live:" + path, "url": url, "company": company,
               "title": "Software Development Intern"}
    store.upsert_listing(listing, "queued")
    store.profile_set_many({"first_name": "Sam", "last_name": "Lee",
                            "email": "sam@example.com"})
    if monkeypatch is not None:
        monkeypatch.setattr(inbox_mod, "from_config",
                            lambda cfg: inbox if cfg.inbox_enabled else None)
    cfg = AppConfig(engine="autofill", use_local_ai=False, cover_letter_engine="off",
                    walk_pages=True, never_submit=True, page_load_secs=1,
                    page_change_secs=6, page_arrive_secs=12, autofill_wait_secs=8,
                    autofill_command_secs=30, auth_result_secs=8,
                    inbox_enabled=inbox is not None,
                    **dict({"auto_accounts": True}, **cfgkw))
    bridge = live["bridge"]
    bridge.set_job(url, store.profile_all(), never_submit=True,
                   checkbox_mode="consent")
    page = live["ctx"].new_page()
    try:
        page.goto(url, wait_until="domcontentloaded")
        agent = AutofillAgent(store, cfg, bridge)
        result = agent.apply(listing)
        return result, agent, page.evaluate("location.href")
    finally:
        bridge.clear_job()
        for p in list(live["ctx"].pages):
            try:
                p.close()
            except Exception:
                pass


def _creds(store):
    return {c["site"]: c for c in store.all_credentials(with_passwords=True)}


# ---------------------------------------------------------------- Workday


def test_workday_signup_asks_you_to_tap_the_link_inbox_or_not(live, store,
                                                              monkeypatch):
    # Even with an inbox connected, the verify link is yours to tap: AJAP
    # opens no link from an email.
    PORTAL.reset(verify=True)
    box = FakeInbox()
    result, _, _ = _walk(live, store, "/wd/job/R7031", inbox=box,
                         monkeypatch=monkeypatch)
    assert box.asked == []
    account = PORTAL.accounts["sam@example.com"]
    assert not account["verified"]
    # The honeypot stayed empty and the password AJAP stored is the one made.
    assert all(not p.get("website") for path, p in PORTAL.posts if path == "/wd/register")
    assert list(_creds(store).values())[0]["password"] == account["password"]
    assert not result.at_submit
    assert "tap the link" in result.reason and "verify" in result.reason
    creds = list(_creds(store).values())
    assert creds[0]["status"] == "unverified"
    # One sign-up went through; "Already have an account?" was not read as
    # a refusal, so there was no sign-in attempt that could not work.
    assert [p for p, _ in PORTAL.posts if p == "/wd/register"] == ["/wd/register"]
    assert not [p for p, _ in PORTAL.posts if p == "/wd/login"]


def test_workday_without_verification_goes_straight_on(live, store):
    PORTAL.reset(verify=False)
    result, _, _ = _walk(live, store, "/wd/job/R7031")
    assert result.at_submit, result.reason
    assert list(_creds(store).values())[0]["status"] == "created"


def test_workday_account_that_exists_signs_in_with_the_form_link(live, store):
    PORTAL.reset(verify=False, existing={
        "sam@example.com": {"password": "someone-elses", "verified": True}})
    result, _, _ = _walk(live, store, "/wd/job/R7031")
    assert not result.at_submit
    # Sign-up refused -> the form's own Sign In (not the header's menu) ->
    # sign-in refused -> asked for the password of the account that exists.
    assert [p for p, _ in PORTAL.posts] == ["/wd/register", "/wd/login"]
    assert "already has an account" in result.reason
    creds = list(_creds(store).values())[0]
    assert creds["status"] == "failed" and "before AJAP" in (creds["notes"] or "")


def test_workday_sign_in_before_verifying_says_so(live, store):
    PORTAL.reset(verify=True, existing={
        "sam@example.com": {"password": "", "verified": False}})
    store.get_or_create_credentials("127.0.0.1:%s" % live["a"].rsplit(":", 1)[1],
                                    "sam@example.com")
    site = next(iter(_creds(store)))
    PORTAL.accounts["sam@example.com"]["password"] = _creds(store)[site]["password"]
    store.update_credentials(site, status="created")
    result, _, _ = _walk(live, store, "/wd/job/R7031")
    assert not result.at_submit
    assert "verify" in result.reason and "tap the link" in result.reason
    assert _creds(store)[site]["status"] == "unverified"


# ------------------------------------------------------ iCIMS / Auth0


def test_a_new_password_goes_to_sign_up_instead_of_failing_a_sign_in(live, store):
    PORTAL.reset()
    result, _, _ = _walk(live, store, "/auth0/job", company="Sonor")
    assert result.at_submit, result.reason
    assert [p for p, _ in PORTAL.posts] == ["/auth0/signup"]
    assert "sam@example.com" in PORTAL.accounts


def test_an_icims_account_made_before_ajap_is_explained(live, store):
    PORTAL.reset(existing={"sam@example.com": {"password": "hers", "verified": True}})
    result, _, _ = _walk(live, store, "/auth0/job", company="Sonor")
    assert not result.at_submit
    assert [p for p, _ in PORTAL.posts] == ["/auth0/signup", "/auth0/login"]
    assert "already has an account" in result.reason
    assert "password" in result.reason


# ------------------------------------------------- SuccessFactors, Oracle


def test_a_successfactors_sign_up_fills_retype_email_and_names(live, store):
    PORTAL.reset()
    result, _, _ = _walk(live, store, "/sf/job", company="Acme")
    assert result.at_submit, result.reason
    posted = [f for p, f in PORTAL.posts if p == "/sf/create"][-1]
    assert posted["email2"] == "sam@example.com"
    assert posted["fn"] == "Sam" and posted["ln"] == "Lee"
    assert posted.get("privacy") == "1" and not posted.get("news")


def test_a_taleo_sign_up_uses_the_email_as_user_name_and_email(live, store):
    PORTAL.reset()
    result, _, _ = _walk(live, store, "/taleo/job", company="Aerotex")
    assert result.at_submit, result.reason
    posted = [f for p, f in PORTAL.posts if p == "/taleo/register"][-1]
    assert posted["username"] == posted["email"] == posted["email2"] == "sam@example.com"
    assert not [p for p, _ in PORTAL.posts if p == "/taleo/login"]


def test_an_emailed_code_is_read_from_the_inbox(live, store, monkeypatch):
    PORTAL.reset()
    box = FakeInbox()
    result, _, _ = _walk(live, store, "/oracle/job", company="Oracle",
                         inbox=box, monkeypatch=monkeypatch)
    assert result.at_submit, result.reason
    assert ("code", "") in box.asked


def test_an_emailed_code_without_an_inbox_is_yours(live, store):
    PORTAL.reset()
    result, _, _ = _walk(live, store, "/oracle/job", company="Oracle")
    assert not result.at_submit
    kinds = {i["kind"] for i in store.review_items("live:/oracle/job")}
    assert "verify" in kinds


# ------------------------------------------------------------ Eightfold


@pytest.fixture
def matcher_site(monkeypatch):
    # These pages stand in for a site known to put a resume matcher beside
    # its Apply (ats.APPLY_BESIDE_UPLOAD names real hosts only).
    monkeypatch.setattr(deterministic, "_matcher_site", lambda url: True)


def test_apply_beside_a_resume_matcher_opens_the_form_and_it_is_not_a_code_step(
        live, store, matcher_site):
    PORTAL.reset()
    result, _, url = _walk(live, store, "/ef/job", company="Prairie Tractor",
                           auto_accounts=False)
    assert result.at_submit, result.reason
    assert url.endswith("/ef/apply")
    values = {a["label"]: a["value"] for a in result.answers}
    assert values.get("Legal First Name *") == "Sam"
    assert values.get("Email *") == "sam@example.com"
    assert not {i["kind"] for i in store.review_items("live:/ef/job")} & {"sms", "verify"}


def test_a_one_box_quick_apply_is_not_pressed(live, store, matcher_site):
    PORTAL.reset()
    result, _, url = _walk(live, store, "/quick/text", auto_accounts=False)
    assert not [p for p, _ in PORTAL.posts if p == "/quick/submit"]
    assert url.endswith("/quick/text") and "Apply" in result.reason


def test_an_apply_that_posts_a_form_is_stopped_by_the_interlock(live, store,
                                                                matcher_site):
    # Upload-only, nothing filled, one Apply: the walk does press it, but as
    # navigation only — and this one is a form post, so nothing is sent.
    PORTAL.reset()
    result, _, url = _walk(live, store, "/quick/upload", auto_accounts=False)
    assert not [p for p, _ in PORTAL.posts if p == "/quick/submit"]
    assert url.endswith("/quick/upload")


def test_on_any_other_site_an_apply_beside_an_upload_is_left_alone(live, store):
    # No matcher_site: the same posting on a site not known for it.
    PORTAL.reset()
    result, _, url = _walk(live, store, "/ef/job", company="Prairie Tractor",
                           auto_accounts=False)
    assert url.endswith("/ef/job") and "Apply Now" in result.reason


# ------------------------------------------------------ SmartRecruiters


def test_a_filled_form_with_a_hidden_next_asks_the_pilot_to_find_it(
        live, store, monkeypatch):
    from ajap import pilot as pilot_mod
    asked = []

    def fake_ask(self, prompt, image):
        asked.append(prompt)
        marks = [line for line in prompt.splitlines() if "'Next'" in line]
        if not marks:
            return json.dumps({"action": "stop", "reason": "form", "why": "no next"})
        return json.dumps({"action": "click", "mark": int(marks[0].split(":")[0]),
                           "why": "Next continues the application"})

    monkeypatch.setattr(pilot_mod.Pilot, "available", lambda self: self.calls < 3)
    monkeypatch.setattr(pilot_mod.Pilot, "_ask", fake_ask)
    PORTAL.reset()
    result, _, _ = _walk(live, store, "/sr/job", company="Medivo", navigator_max_steps=0)
    assert result.at_submit, result.reason
    assert asked and pilot_mod.ADVANCE.split(".")[0] in asked[0]
