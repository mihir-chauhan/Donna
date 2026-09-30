"""The real extension in a real (headless) Chromium, on pages built like the
ones that stopped Sam's applications on 2026-09-30:

  shadow   a SmartRecruiters-style form made of web components: the Apply
           button and every input live in shadow roots (Medivo / LabBoard);
  workday  a Workday-style sign-up: a 1-pixel "for robots only" honeypot,
           and a Create Account button whose click lands on a transparent
           overlay (BirchTech);
  icims    an iCIMS-style posting whose form is an iframe; Next sends the
           whole tab to a sign-in site on another host (Sonor);
  wall     a bot wall whose only control is "Submit feedback.".

Nothing here touches the internet; every page is served from this process.
Skipped when Playwright's Chromium is not installed.
"""
import os
import shutil
import socket
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

playwright = pytest.importorskip("playwright.sync_api")

from ajap import bridge as bridge_mod  # noqa: E402
from ajap.config import AppConfig  # noqa: E402
from ajap.deterministic import AutofillAgent  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SHADOW_JOB = """<!doctype html><title>Job</title>
<h1>Business Technology Intern</h1><p>About the role.</p>
<acme-apply></acme-apply>
<script>
customElements.define('acme-apply', class extends HTMLElement {
  connectedCallback() {
    const r = this.attachShadow({mode: 'open'});
    r.innerHTML = '<button id=b>Apply</button>';
    r.getElementById('b').onclick = () => location.href = '/shadow/apply';
  }
});
</script>"""

SHADOW_FORM = """<!doctype html><title>Apply</title>
<h1>Your application</h1>
<x-field label="First name" name="first"></x-field>
<x-field label="Email" name="email" type="email"></x-field>
<x-submit></x-submit>
<script>
customElements.define('x-field', class extends HTMLElement {
  connectedCallback() {
    const r = this.attachShadow({mode: 'open'});
    const t = this.getAttribute('type') || 'text';
    r.innerHTML = `<label for=i>${this.getAttribute('label')}</label>` +
                  `<input id=i type=${t} name=${this.getAttribute('name')}>`;
  }
});
customElements.define('x-submit', class extends HTMLElement {
  connectedCallback() {
    this.attachShadow({mode: 'open'}).innerHTML =
      '<button type=button>Submit application</button>';
  }
});
</script>"""

WORKDAY_SIGNUP = """<!doctype html><title>Create Account</title>
<h2>Create Account</h2>
<form onsubmit="return false">
<label for=e>Email Address*</label><input id=e type=text autocomplete=email><br>
<label for=p>Password*</label><input id=p type=password><br>
<label for=v>Verify New Password*</label><input id=v type=password><br>
<label><input id=c type=checkbox> Yes, I have read and consent to the terms</label>
<div style="position:relative;width:160px;height:40px">
  <button type=submit id=create style="width:160px;height:40px">Create Account</button>
  <div id=filter aria-label="Create Account"
       style="position:absolute;inset:0;background:transparent"></div>
</div>
<div style="position:absolute;left:0;top:1200px">
  <label for=h>Enter website. This input is for robots only, do not enter if
  you're human.</label>
  <input id=h name=website type=text
         style="position:absolute;width:1px;height:1px;clip:rect(1px,1px,1px,1px)">
</div>
<p id=msg></p>
</form>
<script>
document.getElementById('filter').addEventListener('click', () => {
  const ok = document.getElementById('e').value.includes('@') &&
             document.getElementById('p').value.length >= 8 &&
             document.getElementById('p').value === document.getElementById('v').value &&
             document.getElementById('c').checked;
  if (document.getElementById('h').value) {
    document.getElementById('msg').textContent = 'Something went wrong';
    return;
  }
  if (ok) location.href = '/wd/apply';
});
</script>"""

WORKDAY_APPLY = """<!doctype html><title>My Information</title>
<label for=f>First name</label><input id=f name=first>
<button>Submit</button>"""

ICIMS_JOB = """<!doctype html><title>Careers</title>
<h1>Cloud Software Engineering Intern</h1>
<iframe src="/icims/jobs/5123/job?in_iframe=1" style="width:800px;height:600px"></iframe>"""

ICIMS_FRAME = """<!doctype html><title>Apply</title>
<label for=e>Email</label><input id=e type=email name=email>
<button type=button id=n>Next</button>
<script>
document.getElementById('n').onclick = () => { window.top.location = '%s'; };
</script>"""

LOGIN_SITE_FORM = """<!doctype html><title>Profile</title>
<label for=f>First name</label><input id=f name=first>
<button>Submit application</button>"""

WALL = """<!doctype html><title>Restricted</title>
<h2>Access is temporarily restricted</h2>
<p>We detected unusual activity from your device or network.</p>
<p>Need help? <a href="/feedback" class="btn">Submit feedback.</a></p>"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Pages(BaseHTTPRequestHandler):
    routes = {}

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = self.routes.get(self.path.split("?")[0])
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    tmp = str(tmp_path_factory.mktemp("live"))
    ext = os.path.join(tmp, "extension")
    shutil.copytree(os.path.join(ROOT, "extension"), ext,
                    ignore=shutil.ignore_patterns("bridge_port.json"))
    port_a, port_b = _free_port(), _free_port()
    login_url = f"http://localhost:{port_b}/profile"
    _Pages.routes = {
        "/shadow/job/1": SHADOW_JOB, "/shadow/apply": SHADOW_FORM,
        "/wd/job/R1": WORKDAY_SIGNUP, "/wd/apply": WORKDAY_APPLY,
        "/icims/jobs/5123/job": None,          # set below (frame vs page)
        "/wall/job/1": WALL, "/profile": LOGIN_SITE_FORM,
        "/done/jobs/5123/job": WALL, "/done/jobs/15123/job": WALL,
        "/done/other": WALL,
    }

    class Pages(_Pages):
        def do_GET(self):
            if self.path.startswith("/icims/jobs/5123/job"):
                self.routes = dict(self.routes)
                self.routes["/icims/jobs/5123/job"] = (
                    ICIMS_FRAME % login_url if "in_iframe" in self.path else ICIMS_JOB)
            return _Pages.do_GET(self)

    servers = [ThreadingHTTPServer(("127.0.0.1", p), Pages) for p in (port_a, port_b)]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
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
            viewport={"width": 1100, "height": 800})
    except Exception as e:                           # pragma: no cover
        pw.stop()
        pytest.skip(f"no Chromium for Playwright: {e}")
    yield {"ctx": ctx, "bridge": bridge, "a": f"http://127.0.0.1:{port_a}",
           "login": login_url}
    ctx.close()
    pw.stop()
    bridge.stop()
    for srv in servers:
        srv.shutdown()


def _walk(live, store, path, **cfgkw):
    url = live["a"] + path
    listing = {"id": "live:" + path, "url": url, "company": "Acme",
               "title": "Intern"}
    store.upsert_listing(listing, "queued")
    store.profile_set_many({"first_name": "Sam", "last_name": "Lee",
                            "email": "sam@example.com"})
    cfg = AppConfig(engine="autofill", use_local_ai=False, cover_letter_engine="off",
                    walk_pages=True, never_submit=True, page_load_secs=1,
                    page_change_secs=6, page_arrive_secs=12, autofill_wait_secs=8,
                    autofill_command_secs=30, **cfgkw)
    bridge = live["bridge"]
    bridge.set_job(url, store.profile_all(), never_submit=True,
                   checkbox_mode="consent")
    page = live["ctx"].new_page()
    try:
        page.goto(url, wait_until="domcontentloaded")
        agent = AutofillAgent(store, cfg, bridge)
        result = agent.apply(listing)
        tabs = [p for p in live["ctx"].pages if not p.is_closed()]
        return result, agent, tabs
    finally:
        bridge.clear_job()
        for p in list(live["ctx"].pages):
            try:
                p.close()
            except Exception:
                pass


def test_a_form_made_of_web_components_is_found_and_filled(live, store):
    result, _, tabs = _walk(live, store, "/shadow/job/1")
    assert result.at_submit, result.reason
    values = {a["label"]: a["value"] for a in result.answers}
    assert values.get("First name") == "Sam"
    assert values.get("Email") == "sam@example.com"


def test_workday_signup_skips_the_honeypot_and_clicks_through_the_overlay(live, store):
    result, _, tabs = _walk(live, store, "/wd/job/R1", auto_accounts=True)
    assert result.at_submit, result.reason
    creds = [c for c in store.all_credentials() if c["status"] == "created"]
    assert creds, store.all_credentials()


def test_an_iframe_form_that_moves_the_tab_to_another_site_is_followed(live, store):
    result, _, tabs = _walk(live, store, "/icims/jobs/5123/job")
    assert result.at_submit, result.reason
    assert any(p.url.startswith(live["login"]) for p in tabs)


def test_a_bot_wall_parks_the_job_with_a_clear_reason(live, store):
    result, _, _ = _walk(live, store, "/wall/job/1")
    assert not result.at_submit
    assert result.status == "needs_review"
    assert "bot check" in result.reason


def test_a_finished_jobs_tab_is_closed_by_the_extension(live):
    """The bridge queues a finished job's tab; the extension's worker takes
    it on the next page poll and closes that tab — only that one: not a
    posting whose id merely contains the key, not an unrelated page."""
    from ajap import browser
    ctx, base = live["ctx"], live["a"]
    urls = [base + p for p in ("/done/jobs/5123/job", "/done/jobs/15123/job",
                               "/done/other")]
    pages = []
    for url in urls:
        page = ctx.new_page()
        page.goto(url, wait_until="domcontentloaded")
        pages.append(page)
    try:
        live["bridge"].state.close_tabs(browser.tab_targets(urls[0]))
        # Playwright only notices a close while it waits on something.
        pages[0].wait_for_event("close", timeout=20000)
        assert live["bridge"].state.extension_closes_tabs()
        pages[1].wait_for_timeout(3500)   # another poll: nothing else goes
        assert not pages[1].is_closed() and not pages[2].is_closed()
    finally:
        for p in pages:
            if not p.is_closed():
                p.close()
