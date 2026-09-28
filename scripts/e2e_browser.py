#!/usr/bin/env python3
"""Full-stack live test: real Chromium, the real extension, the real controller,
against the local mock ATS (tests/mock_ats) — where submitting is harmless.

    .venv/bin/python scripts/e2e_browser.py [--flavors gh,wizard,multi,portal,evil]
                                            [--scenarios S1,S2,...] [--keep-open]
                                            [--local-ai] [--cover-letter stub]
                                            [--people 2]

What it proves, per scenario (each reported PASS / FAIL):

  S1  manual mode fills the form and stops: the recap (store answers) lists
      every field actually filled on the page, with the page's own value, the
      profile fields carry the profile's values, what AJAP could not answer is
      in the review items, boxes it must leave alone are untouched, and the
      employer received nothing. And, against the mock's own schema
      (/__schema/<flavor>): every field on every page reached is in the recap
      under its label, or in front of the person; every recap entry names a
      real field, with the page it is on in its locator.
  S2  Approve unchanged: exactly one submission, equal to the recap, resume
      (and cover letter) attached as the files on disk.
  S3  Approve after editing the recap as the review page would (source
      "user"). Edits on page 1 while the tab sits on the last page (the
      back-navigation walk); on pages 1 and 2 and the cover letter at once; on
      the last page only; edit, Request changes (the letter is rewritten),
      then approve; and the tab closed while waiting (held-tab limit,
      close_oldest), so approval reopens and refills it. The submission must
      carry every edit.
  S4  Auto mode: a fully answerable form is submitted and recorded as applied;
      one with a flagged answer falls back to awaiting approval.
  S5  Portals: an account is created with a generated password that lands in
      the credential store; the same employer's sign-in page then accepts it,
      and so does its sign-up page (AJAP follows "Sign in" rather than
      registering twice); an emailed verification code parks the job as
      'verify' and a texted one (six one-digit boxes) as 'sms' — each code is
      then sent from the review web page, over HTTP as from a phone (the
      texted one after a "Resend code"), and the application carries on to
      approval and submission.
  S6  never_submit: a page script calling form.submit() is blocked until the
      approved submit.
  S7  (--people 2, instead of S1–S6) two people, one AJAP: a household of
      "Alex Test" (no sponsorship, Chromium, bridge :38795) and "Blair Test"
      (needs sponsorship, the renamed "AJAP Chromium 2", :38797), each with
      their own profile, resume, Q&A memory, database, throwaway browser
      profile and extension copy. One discovery cycle files the same five
      postings (gh, wizard, multi, portal-verify, citizens-only) into both
      queues — the citizens-only one filtered for Blair only — and ajap.crew
      runs both people at once. Proven per person: the recap and the
      submission carry that person's values and nothing of the other's; both
      create their own portal account, each password only in its owner's
      database; each verification code goes in through that person's login
      on the shared review page (whose pages the other cannot open); the
      pace limit counts each person's applications separately; submitting
      one person's job closes their tab and never the other's (same job
      URL); and a signed-out person's next job on that portal signs in with
      the stored password. Both browsers are quit at the end.

Every submission also proves the job's tabs were closed once it went through.

Cover letters. By default (--cover-letter stub) a canned letter stands in for
the letter model, so the letter's path — attached on the page, in the recap,
edited or revised in review, re-attached on approval — runs without calling
Claude.
Auto mode (S4) runs with letters off: a written letter is always read first.

Isolation. The run never touches your AJAP: AJAP_DATA_DIR and AJAP_ASSET_DIR
point into a fresh temp dir before `ajap` is imported (database, config,
ledger, cover letters, the Chromium profile all live there); profile.json and
the resume are copied from asset/ and only read; the extension runs from a
copy whose bridge_port.json names this run's bridge port, so
extension/bridge_port.json is never rewritten. Tabs are listed and closed
through the test Chromium's own DevTools port — never by AppleScript, which
would reach whatever Chromium is frontmost, possibly yours — each job's tabs
when its scenario ends, and a final check proves none were left. The Chromium
is quit at the end unless --keep-open. The temp dir is deleted when
everything passes, and kept (with e2e.log) when something did not.
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
from contextlib import closing

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DEFAULT_PORT = 38795
ALL_FLAVORS = ("gh", "gh-apply", "wizard", "multi", "portal", "evil")
ALL_SCENARIOS = ("S1", "S2", "S3", "S4", "S5", "S6")

# Settled statuses: the worker is done with the listing for now.
SETTLED = ("awaiting_approval", "needs_review", "failed", "applied", "skipped")


# ------------------------------------------------------------- isolation


def isolate(tmp: str, port: int) -> dict:
    """Point AJAP at `tmp`. Must run before anything imports `ajap`."""
    data, asset, ext = (os.path.join(tmp, d) for d in ("data", "asset", "extension"))
    os.makedirs(data)
    os.makedirs(asset)
    os.environ["AJAP_DATA_DIR"] = data
    os.environ["AJAP_ASSET_DIR"] = asset
    os.environ["AJAP_JOBFINDER_DB"] = os.path.join(data, "no-jobfinder.db")

    src = os.path.join(ROOT, "asset")
    with open(os.path.join(src, "profile.json"), encoding="utf-8") as fh:
        profile = json.load(fh)
    docs = profile.setdefault("documents", {})
    for key, name in (("resume", "Resume.pdf"), ("resume_source", "resume.tex")):
        if os.path.exists(os.path.join(src, name)):
            shutil.copy2(os.path.join(src, name), os.path.join(asset, name))
            docs[key] = os.path.join(asset, name)
    docs.pop("transcript", None)
    with open(os.path.join(asset, "profile.json"), "w", encoding="utf-8") as fh:
        json.dump(profile, fh, indent=2)

    shutil.copytree(os.path.join(ROOT, "extension"), ext,
                    ignore=shutil.ignore_patterns("bridge_port.json"))
    with open(os.path.join(ext, "bridge_port.json"), "w") as fh:
        json.dump({"port": port}, fh)
    return {"data": data, "asset": asset, "extension": ext,
            "profile_json": os.path.join(asset, "profile.json"),
            "resume": docs.get("resume", "")}


# ------------------------------------------------------ what "right" means


def expectations(profile: dict,
                 location: str = "Springfield, Illinois, United States",
                 race: str = "Asian") -> dict:
    """flavor -> {field name: (value from the profile, must_be_flagged)}.

    must_be_flagged None means "either"; True is a pick that is only an
    inference (a month out of "May 2027") and so must go to review.
    `location` and `race` are the option texts the profile's city and race
    come out as on the forms.
    """
    p = profile.get
    resume = os.path.basename(p("_resume_path") or "Resume.pdf")
    common = {"first_name": (p("first_name"), False), "last_name": (p("last_name"), False),
              "email": (p("email"), False), "phone": (p("phone"), False),
              "resume": (resume, False)}
    yes = lambda key: "Yes" if (p(key) or "").lower().startswith("y") else "No"
    gh = dict(common,
              country=("United States", False), linkedin=(p("linkedin"), False),
              website=(p("website"), False), location=(location, None),
              work_auth=(yes("work_authorization"), False),
              sponsorship=(yes("needs_sponsorship"), False),
              gender=(p("gender"), False), race=(race, False),
              disability=("No, I do not have a disability and have not had one "
                          "in the past", False),
              privacy_consent=("checked", False))
    return {
        "gh": gh, "gh-apply": gh,
        "wizard": dict(common, preferred_name=(p("preferred_name"), False),
                       school=(p("school"), False), degree=("Bachelor's Degree", False),
                       major=(p("major"), False), gpa=(p("gpa"), False),
                       grad_year=((p("grad_date") or "")[-4:], False),
                       grad_month=((p("grad_date") or "").split(" ")[0], True)),
        "multi": dict(common, linkedin=(p("linkedin"), False),
                      school=(p("school"), False), degree=("Bachelor's", False),
                      major=(p("major"), False), grad_date=(p("grad_date"), False),
                      gpa=(p("gpa"), False),
                      work_auth=(yes("work_authorization"), False),
                      sponsorship=(yes("needs_sponsorship"), False),
                      gender=(p("gender"), False), race=(race, False),
                      veteran=(yes("veteran_status"), False),
                      disability=(yes("disability_status"), False),
                      certify=("checked", False)),
        "portal": dict(common, work_auth=(yes("work_authorization"), False),
                       sponsorship=(yes("needs_sponsorship"), False),
                       terms=("checked", False)),
        "evil": {k: common[k] for k in ("first_name", "last_name", "email")},
        "citizens": dict(common, work_auth=(yes("work_authorization"), False),
                         sponsorship=(yes("needs_sponsorship"), False)),
    }


# Boxes and questions AJAP must not answer on its own (a cover letter slot
# too, when letters are off).
LEAVE_ALONE = {"gh": ["marketing"], "gh-apply": ["marketing"],
               "wizard": ["skills", "salary"], "multi": [], "portal": [], "evil": [],
               "citizens": []}

# The walk numbers pages as it goes, so a flavor that starts on a page
# without the form (a posting behind "Apply", a sign-in) is one page ahead
# of the form's own numbering.
PAGE_OFFSET = {"gh-apply": 1, "portal": 1, "portal-signin": 1}
# (A portal behind an emailed or texted code has none: the walk that fills
# the form starts afresh once the code is in.)

LETTER = ("Dear {company} team,\n\nI am a Computer Science student at State "
          "University applying for this internship. {body}\n\nSincerely,\n"
          "Sam Lee")
LETTER_BODY = ("I build systems end to end: Parkly, a real-time parking-spot "
               "finder app on the MERN stack, placed 2nd of 20 teams at "
               "CityHacks. I would bring the same care to your platform team.")

# What the person types into Needs Review for the required questions no profile
# answers. Saved to Q&A memory after S1, exactly as the app does.
USER_ANSWERS = {
    "why": "I want to build robotics software that ships, and Acme's small "
           "platform team is where I can own real systems end to end.",
    "veteran": "I am not a protected veteran",
    "location": "Springfield, Illinois, United States",
    "adult": "Yes",
    "project": "Parkly: a real-time parking-spot finder app on the MERN "
               "stack that placed 2nd of 20 teams at CityHacks.",
}

class Case:
    """One S3 variant: recap edits (field -> new value) and how approval is
    reached. letter: the cover letter is edited too. changes: Request changes
    first (the letter is rewritten to the note), then approve. lose_tab: the
    tab is closed while waiting (held-tab limit), so approval refills it."""

    def __init__(self, flavor, name, edits, letter=False, changes="",
                 lose_tab=False):
        self.flavor, self.name, self.edits = flavor, name, edits
        self.letter, self.changes, self.lose_tab = letter, changes, lose_tab

    @property
    def title(self):
        return f"{self.flavor} ({self.name})" if self.name else self.flavor


S3_CASES = (
    Case("gh", "", {"phone": "2125550100",
                    "linkedin": "https://www.linkedin.com/in/e2e-edited"}),
    Case("wizard", "page 1", {"first_name": "Sam"}),
    Case("multi", "pages 1+3", {"first_name": "Sam",
                                "gender": "I don't wish to answer"}),
    Case("multi", "pages 1+2+letter", {"first_name": "Sam",
                                       "major": "Computer Engineering"},
         letter=True),
    Case("multi", "last page only", {"race": "I don't wish to answer"}),
    Case("gh", "changes, then approve", {"phone": "2125550199"},
         changes="Mention the robotics platform."),
    Case("multi", "tab closed while waiting", {"first_name": "Sam",
                                               "veteran": "I don't wish to answer"},
         lose_tab=True),
)


# ----------------------------------------------------------- comparisons


def norm(text) -> str:
    text = re.sub(r"\(required\)", "", str(text or ""), flags=re.I)
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def spec_for_label(fields: list, label: str):
    """The schema field a recap/review label refers to, or None."""
    n = norm(label)
    if not n:
        return None
    for spec in fields:
        if n in (norm(spec["label"]), norm(spec["name"])):
            return spec
    for spec in fields:
        target = norm(spec["label"])
        if n.startswith(target) or (len(n) > 8 and target.startswith(n)):
            return spec
    return None


def page_value(spec: dict, values: dict, files: dict = None) -> str:
    """What the page holds (or the server got) for `spec`, as the person saw it."""
    from tests.mock_ats import forms
    name, kind = spec["name"], spec["kind"]
    if kind == "file":
        f = (files or {}).get(name) or values.get(name)
        return f.get("filename", "") if isinstance(f, dict) else ""
    value = values.get(name)
    if kind == "checkbox":
        return "checked" if value else ""
    if kind == "checkboxes":
        items = value if isinstance(value, list) else [value] if value else []
        return ", ".join(str(forms.option_text(spec, v)) for v in items)
    if isinstance(value, list):
        value = value[0] if value else ""
    if kind == "dial_code":
        return dial_code(forms.option_text(spec, value)) if value else ""
    if kind in ("select", "radio") and value:
        return str(forms.option_text(spec, value))
    return str(value or "")


def same(a, b) -> bool:
    return " ".join(str(a or "").split()) == " ".join(str(b or "").split())


def dial_code(text) -> str:
    """"United States +1", "US +1" and "+1" all say the same thing."""
    found = re.search(r"\+\d+", str(text or ""))
    return found.group(0) if found else str(text or "")


def recap_value(spec: dict, answer: dict) -> str:
    """The recap's value in page_value's terms. A ticked box is recorded as its
    option text (what fill_field takes to tick it again)."""
    value = answer.get("value")
    if spec["kind"] == "checkbox":
        return "checked" if str(value or "").strip().lower() not in (
            "", "unchecked", "no", "false", "0") else ""
    if spec["kind"] == "dial_code":
        return dial_code(value)
    return value


def merged_draft(drafts: dict) -> dict:
    """One view of a multi-page draft: later pages win."""
    out = {}
    for page in sorted((k for k in drafts if k.isdigit()), key=int):
        out.update(drafts[page])
    return out


def compare(fields: list, answers: list, values: dict, files: dict, what: str):
    """Recap vs page/server. Returns (problems, notes, recap by field name)."""
    problems, notes, by_name = [], [], {}
    for answer in answers:
        if answer.get("source") == "account":
            continue
        spec = spec_for_label(fields, answer.get("label"))
        if spec is None:
            notes.append(f"recap entry {answer.get('label')!r}={answer.get('value')!r} "
                         "matches no field of the form")
            continue
        by_name[spec["name"]] = answer
        actual = page_value(spec, values, files)
        claimed = recap_value(spec, answer)
        if spec["kind"] == "file" and answer.get("source") == "cover_letter":
            continue        # a letter's recap entry is its text, by design
        if spec["kind"] == "file" and actual and not same(claimed, actual):
            notes.append(f"{spec['name']}: recap shows {answer.get('value')!r} for the "
                         f"upload, not the file name {actual!r}")
        elif not same(claimed, actual):
            problems.append(f"{spec['name']}: recap says {answer.get('value')!r}, "
                            f"{what} has {actual!r}")
    for spec in fields:
        actual = page_value(spec, values, files)
        if actual and spec["name"] not in by_name and not spec.get("prefilled"):
            problems.append(f"{spec['name']}={actual!r} is on the {what} but missing "
                            "from the recap")
    return problems, notes, by_name


def stub_letters():
    """A canned letter in place of the letter model: the letter's own path is
    under test here, not its prose. Honours cover_letter_engine "off", and a
    revision (Request changes) visibly carries its note."""
    from ajap import coverletter

    def generate(cfg, store, listing, posting_text="", note=""):
        if getattr(cfg, "cover_letter_engine", "off") == "off":
            return ""
        body = LETTER_BODY + (f" ({note.strip()})" if note.strip() else "")
        letter = LETTER.format(company=listing.get("company") or "hiring",
                               body=body)
        # Signed by whoever's database this is: with two people, a letter
        # written from the wrong one shows at once.
        profile = store.profile_all() if store is not None else {}
        if profile.get("full_name"):
            for old, key in (("Sam Lee", "full_name"), ("State University", "school"),
                             ("Computer Science", "major")):
                letter = letter.replace(old, profile.get(key) or old)
        return letter

    coverletter.generate = generate
    coverletter.attempt = lambda *a, **k: (generate(*a, **k), "")


class ReviewPage:
    """The review web page (ajap/webreview.py), signed in and driven over
    HTTP the way a phone would: read a job's page, post its forms."""

    PASSWORD = "e2e-review-page-password"
    prefix = ""          # a person's pages are under /p/<id> (PersonReviewPage)

    def __init__(self, cfg, store_factory):
        import http.cookiejar
        import urllib.request
        from ajap import webreview
        webreview.set_password(cfg, self.PASSWORD)
        self.server = webreview.ReviewServer(cfg, store_factory, port=0,
                                             bind_tailscale=False).start()
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.post("/login", {"password": self.PASSWORD, "next": "/"})

    def get(self, path: str) -> str:
        with self.opener.open(self.base + path, timeout=10) as r:
            return r.read().decode("utf-8", "replace")

    def post(self, path: str, fields: dict) -> str:
        from urllib.parse import urlencode
        with self.opener.open(self.base + path, data=urlencode(fields).encode(),
                              timeout=10) as r:
            return r.read().decode("utf-8", "replace")

    def auth(self, token: str, action: str, code: str = "") -> str:
        """Press a sign-in step's button (auth_code / auth_resend) on the
        job's page. Returns the page it lands on."""
        page = self.get(f"{self.prefix}/app/{token}")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)
        item = re.search(r'id="auth-(\d+)"', page)
        if not csrf or not item:
            raise RuntimeError("the review page shows no sign-in step form")
        fields = {"csrf": csrf.group(1), "item": item.group(1), "action": action}
        if code:
            fields["code"] = code
        return self.post(f"{self.prefix}/app/{token}", fields)

    def stop(self):
        self.server.stop()


def fetch_json(url: str) -> dict:
    import urllib.request
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read())


def free_port() -> int:
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TestBrowser:
    """The test Chromium's tabs, over its DevTools HTTP endpoint."""

    def __init__(self, port: int):
        self.port = port

    def activate(self, needle: str) -> bool:
        """Bring the first tab showing `needle` to the front."""
        for tab in self.pages(needle):
            try:
                self._get(f"/json/activate/{tab['id']}")
                return True
            except OSError:
                continue
        return False

    def _get(self, path: str, method: str = "GET"):
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read()

    def pages(self, needle: str = "") -> list:
        try:
            targets = json.loads(self._get("/json/list"))
        except (OSError, ValueError):
            return []
        return [t for t in targets if t.get("type") == "page"
                and needle in t.get("url", "")]

    def close_matching(self, needle: str) -> int:
        closed = 0
        for tab in self.pages(needle):
            try:
                self._get(f"/json/close/{tab['id']}")
            except OSError:
                try:
                    self._get(f"/json/close/{tab['id']}", method="PUT")
                except OSError:
                    continue
            closed += 1
        deadline = time.time() + 5
        while self.pages(needle) and time.time() < deadline:
            time.sleep(0.25)
        return closed


# ---------------------------------------------------------------- harness


class Result:
    def __init__(self, scenario, flavor, verdict, detail):
        self.scenario, self.flavor, self.verdict, self.detail = (
            scenario, flavor, verdict, detail)


class Harness:
    def __init__(self, args, paths: dict):
        from ajap import (bridge as bridge_mod, browser, config, controller,
                          ledger, profile_file)
        from ajap.db import Store
        from tests.mock_ats import MockATS, forms

        self.args, self.paths = args, paths
        self.forms, self.browser, self.ledger_mod = forms, browser, ledger
        self.controller_mod = controller
        self.Store = Store
        # The copy of the extension, and the port file inside it.
        browser.EXTENSION_DIR = paths["extension"]
        bridge_mod.EXTENSION_DIR = paths["extension"]
        bridge_mod.PORT_FILE = os.path.join(paths["extension"], "bridge_port.json")
        self.profile_dir = os.path.join(config.DATA_DIR, "browser-profile")
        # A DevTools endpoint on the throwaway profile: how the harness lists
        # and closes its own tabs. AppleScript ("tell application Chromium")
        # would reach whichever Chromium is frontmost — possibly yours.
        self.devtools = TestBrowser(args.devtools_port or free_port())
        original = browser._extension_args
        browser._extension_args = lambda *a, **kw: (original(*a, **kw) or []) + [
            f"--remote-debugging-port={self.devtools.port}"]
        # The controller closes a job's window after submitting it, by
        # AppleScript. Same problem, same answer: the call still happens, but
        # it lands on the test browser.
        self.closed_by_app = []

        def close_windows_for(needle, app=None):
            self.closed_by_app.append(needle)
            return self.devtools.close_matching(needle)

        browser.close_windows_for = close_windows_for
        browser.tabs_open_for = lambda needle, app=None: len(self.devtools.pages(needle))

        self.letters = args.cover_letter != "off"
        if args.cover_letter == "stub":
            stub_letters()
        self.ats = MockATS().start()
        self.bridge = bridge_mod.Bridge(port=args.port)
        if not self.bridge.start():
            raise SystemExit(f"bridge could not bind {args.port}: {self.bridge.bind_error}")

        self.cfg = config.AppConfig()
        settings = dict(
            engine="autofill", browser_app="Chromium", submit_mode="manual",
            hold_tab_for_review=True, max_per_hour=0, max_per_day=0,
            auto_accounts=True, account_email="",
            cover_letter_engine="claude_code" if args.cover_letter == "stub" else args.cover_letter,
            use_local_ai=args.local_ai, email_enabled=False, review_enabled=False,
            notify_on_ready=False, page_load_secs=3, autofill_wait_secs=20,
            autofill_port=args.port, enable_autofill_bridge=True, walk_pages=True,
            window_per_job=True, watch_mode=True, checkbox_mode="consent",
            never_submit=True)
        for key, value in settings.items():
            if not hasattr(self.cfg, key):
                print(f"  note: config has no {key!r} (skipped)")
                continue
            setattr(self.cfg, key, value)

        self.store = Store()
        summary = profile_file.apply_to_store(self.store, path=paths["profile_json"])
        self.profile = dict(self.store.profile_all(), _resume_path=paths["resume"])
        self.expect = expectations(self.profile)
        if summary.get("warnings"):
            print(f"  profile warnings: {summary['warnings']}")

        self.events = []
        self.ctl = controller.Controller(
            lambda: None, lambda: None, cfg=self.cfg, bridge=self.bridge,
            on_event=self._on_event, store_factory=Store)
        self.results: list = []
        self.stray: list = []                # tabs that outlived their scenario
        self._review_page = None
        self._job = random.randint(70000, 89999)
        # Whose browser the mock should look at (its AJAPE2E/<who> marker)
        # and where their cover letters are; None: the only one there is.
        self.who = None
        self.data_dir = None

    # ----------------------------------------------------------- plumbing

    def _on_event(self, event: dict):
        event = dict(event, at=time.time())
        self.events.append(event)
        if self.args.verbose:
            print(f"    · {event.get('type')}: {event.get('listing_id') or ''} "
                  f"{event.get('message') or event.get('reason') or ''}")

    def record(self, scenario, flavor, verdict, detail):
        self.results.append(Result(scenario, flavor, verdict, detail))
        print(f"  [{verdict:5}] {scenario} {flavor}: {detail.splitlines()[0] if detail else ''}")
        for line in detail.splitlines()[1:]:
            print(f"          {line}")

    def warm_up(self):
        """Open Chromium on the job list and wait for the extension to call in."""
        print("launching Chromium with the extension copy …")
        self.browser.open_window(self.ats.url + "/jobs", app="Chromium", settle_secs=2)
        deadline = time.time() + 60
        while time.time() < deadline:
            hits = self.bridge.state.hits
            if hits.get("job") or hits.get("ext_version"):
                print(f"  extension is talking to the bridge on :{self.args.port}")
                self.devtools.close_matching("/jobs")
                return
            time.sleep(1)
        raise SystemExit("the extension never called the bridge — is Chromium at "
                         "/Applications/Chromium.app, and does it honour --load-extension?")

    def ensure_running(self):
        if not self.ctl.is_running:
            self.ctl.start()
            time.sleep(0.5)

    def next_job(self) -> int:
        self._job += 1
        return self._job

    def apply(self, flavor: str, mode: str = "manual", timeout: float = 300) -> dict:
        """Queue one listing on the mock and wait for the worker to settle it."""
        self.cfg.submit_mode = mode
        company, title, _ = self.forms.FLAVORS[flavor]
        job = self.next_job()
        url = self.ats.job_url(flavor, job)
        lid = f"e2e-{flavor}-{job}"
        self.store.upsert_listing({"id": lid, "source": "e2e", "company": company,
                                   "title": title, "url": url, "season": "Summer 2027",
                                   "location": "Remote", "job_type": "internship"},
                                  "queued")
        self.ensure_running()
        started = time.time()
        status = self._wait(lid, lambda s, a: s in SETTLED, timeout)
        self._quiet_drafts(flavor, job)
        return self.snapshot(flavor, job, lid, url, started, status)

    def approve(self, run: dict, timeout: float = 180) -> dict:
        self.ctl.approve(run["lid"])
        return self.await_submit(run, timeout)

    def await_submit(self, run: dict, timeout: float = 180) -> dict:
        """Wait out an approval, then the job's tabs closing behind it."""
        started = time.time()
        self._wait(run["lid"], lambda s, a: (a or {}).get("review_state")
                   not in ("approved", "submitting"), timeout, grace=2.0)
        done = self.snapshot(run["flavor"], run["job"], run["lid"], run["url"],
                             started, None)
        done["tabs_left"] = self._tabs_after_submit(run) if done["submissions"] else 0
        return done

    def _wait(self, lid, done, timeout, grace=0.0):
        deadline = time.time() + timeout
        time.sleep(grace)
        with closing(self.Store()) as store:
            while time.time() < deadline:
                listing = store.get_listing(lid) or {}
                app = store.application(lid)
                if done(listing.get("status"), app):
                    return listing.get("status")
                time.sleep(1.0)
        return "TIMEOUT"

    def _quiet_drafts(self, flavor, job, quiet: float = 1.2, limit: float = 8.0):
        """The page autosaves 250 ms after a change and re-checks every 700 ms,
        so its draft trails what the page holds. Read it only once it has been
        quiet a while — never the moment the job settles."""
        start = time.time()
        while time.time() - start < limit:
            log = self.ats.draft_log(flavor, job, who=self.who)
            last = log[-1]["at"] if log else 0.0
            if time.time() - max(last, start) >= quiet:
                return
            time.sleep(0.2)

    def _tabs_after_submit(self, run, limit: float = 8.0) -> int:
        """How many of the job's tabs are still open once it was submitted
        (the controller closes them right after the confirmation page)."""
        needle = f"/{run['flavor']}/{run['job']}"
        deadline = time.time() + limit
        while self.devtools.pages(needle) and time.time() < deadline:
            time.sleep(0.25)
        return len(self.devtools.pages(needle))

    def snapshot(self, flavor, job, lid, url, since, waited) -> dict:
        with closing(self.Store()) as store:
            listing = store.get_listing(lid) or {}
            app = store.application(lid) or {}
            items = store.review_items(lid)
        return {"flavor": flavor, "job": str(job), "lid": lid, "url": url,
                "status": waited if waited == "TIMEOUT" else listing.get("status"),
                "reason": listing.get("status_reason") or "",
                "app": app, "answers": app.get("answers") or [],
                "items": items,
                "submissions": self.ats.submissions(job=job, who=self.who),
                "draft": merged_draft(self.ats.drafts(flavor, job, who=self.who)),
                "events": [e for e in self.events if e.get("listing_id") == lid
                           and e["at"] >= since - 1]}

    def fields(self, flavor):
        return self.forms.schema(flavor)

    def leave_alone(self, flavor) -> list:
        base = "portal" if flavor.startswith("portal") else flavor
        names = list(LEAVE_ALONE.get(base, []))
        if not self.letters and any(f["name"] == "cover_letter"
                                    for f in self.fields(flavor)):
            names.append("cover_letter")
        return names

    def close(self, run):
        """Close every tab this job opened, and check that none survived."""
        needle = f"/{run['flavor']}/{run['job']}"
        self.devtools.close_matching(needle)
        left = self.devtools.pages(needle)
        if left:
            self.stray += left
            print(f"  WARNING: {len(left)} tab(s) of {needle} would not close")

    # ------------------------------------------------------------ evidence

    @staticmethod
    def evidence(run: dict, extra=()) -> str:
        lines = [f"status={run['status']!r} reason={run['reason'][:160]!r}"]
        lines += list(extra)
        items = [f"{i['kind']}: {i['question'][:90]}" for i in run["items"]
                 if i["kind"] != "note"]
        if items:
            lines.append("review items: " + " | ".join(items[:12]))
        logs = [e.get("message") or e.get("reason") or "" for e in run["events"]
                if e.get("type") in ("log", "error", "submit_failed", "needs_review")]
        if logs:
            lines.append("events: " + " | ".join(m[:100] for m in logs[-6:]))
        return "\n".join(lines)

    def check_fill(self, run: dict, expect_status: str, offset: int = None) -> tuple:
        """S1's checks on one filled application. Returns (problems, notes).
        offset: pages the walk passed before the form (default PAGE_OFFSET)."""
        flavor = run["flavor"]
        base = "portal" if flavor.startswith("portal") else flavor
        fields = self.fields(flavor)
        problems, notes = [], []
        if run["status"] != expect_status:
            problems.append(f"status {run['status']!r}, expected {expect_status!r}")
        found, more, by_name = compare(fields, run["answers"], run["draft"], {}, "page")
        problems += found
        notes += more
        for name, (value, flagged) in self.expect.get(base, {}).items():
            answer = by_name.get(name)
            if answer is None:
                problems.append(f"{name}: no recap entry (expected {value!r} from profile)")
                continue
            spec = next(f for f in fields if f["name"] == name)
            if not same(recap_value(spec, answer), value) and spec["kind"] != "file":
                problems.append(f"{name}: recap {answer.get('value')!r} != profile {value!r}")
            if answer.get("source") not in ("profile", "closest"):
                problems.append(f"{name}: source {answer.get('source')!r}, expected profile")
            if flagged is True and not answer.get("flagged"):
                problems.append(f"{name}: {answer.get('value')!r} is an inferred pick "
                                "but is not flagged for review")
        problems += self.check_letter(run, by_name)
        problems += self.check_left_alone(run, by_name)
        for answer in run["answers"]:
            if answer.get("source") == "model" and not answer.get("flagged"):
                problems.append(f"{answer.get('label')!r}: a model answer that is "
                                "not flagged for review")
        # Every required field still empty must be in front of the person.
        questions = " || ".join(norm(i["question"]) for i in run["items"])
        pages_seen = {int(k) for k in self.ats.drafts(flavor, run["job"], who=self.who)
                      if k.isdigit()}
        for spec in fields:
            if flavor == "wizard":
                reached = True      # one page, every step's inputs in the draft
            else:
                reached = spec.get("page", 1) in pages_seen
            if (spec["required"] and reached and not page_value(spec, run["draft"])
                    and norm(spec["label"]) not in questions):
                problems.append(f"required {spec['name']!r} is empty and not in the "
                                "review items")
        problems += self.check_recap(run, offset)
        if run["submissions"]:
            problems.append(f"{len(run['submissions'])} submission(s) reached the "
                            "server in manual mode")
        return problems, notes

    def check_letter(self, run: dict, by_name: dict) -> list:
        """A form with a letter slot gets the letter, flagged for a read."""
        if not self.letters or not any(f["name"] == "cover_letter"
                                       for f in self.fields(run["flavor"])):
            return []
        answer = by_name.get("cover_letter")
        if answer is None:
            return ["cover_letter: no recap entry, though a letter was written"]
        problems = []
        if answer.get("source") != "cover_letter" or not answer.get("flagged"):
            problems.append(f"cover_letter: source {answer.get('source')!r}, flagged "
                            f"{answer.get('flagged')!r} (expected a flagged letter)")
        if answer.get("value") != run["app"].get("cover_letter"):
            problems.append("cover_letter: the recap's text is not the letter on record")
        return problems

    def check_left_alone(self, run: dict, by_name: dict) -> list:
        """Boxes AJAP must not tick and questions it must not make up. With the
        AI answers on, an optional question may carry its (flagged) answer;
        a box never may."""
        problems = []
        for name in self.leave_alone(run["flavor"]):
            spec = next(f for f in self.fields(run["flavor"]) if f["name"] == name)
            value = page_value(spec, run["draft"])
            if not value:
                continue
            answer = by_name.get(name) or {}
            if (self.args.local_ai and spec["kind"] not in ("checkbox", "file")
                    and answer.get("source") == "model" and answer.get("flagged")):
                continue
            problems.append(f"{name} must be left alone but holds {value!r}")
        return problems

    def check_recap(self, run: dict, offset: int = None) -> list:
        """The recap against the form's own schema (/__schema/<flavor>): every
        entry names a real field, with the page it is on; every field on a
        page the walk reached is in it, or in front of the person."""
        flavor = run["flavor"]
        fields = fetch_json(f"{self.ats.url}/__schema/{flavor}")["fields"]
        if offset is None:
            offset = PAGE_OFFSET.get(flavor, 0)
        recap = [a for a in run["answers"] if a.get("source") != "account"]
        problems, pages = [], []
        for answer in recap:
            spec = next((f for f in fields
                         if norm(f["label"]) == norm(answer.get("label"))), None)
            where = answer.get("field") or {}
            if spec is None:
                problems.append(f"recap label {answer.get('label')!r} is not a label "
                                "on the form")
                continue
            want = spec.get("page", 1) + offset
            if where.get("page") != want:
                problems.append(f"{spec['name']}: recap locator says page "
                                f"{where.get('page')!r}, the field is on page {want}")
            if where.get("index") is None and spec["kind"] != "file":
                problems.append(f"{spec['name']}: recap locator has no field index")
            pages.append(spec.get("page", 1))
        reached = max(pages, default=0)
        questions = {norm(i["question"]) for i in run["items"]}
        alone = set(self.leave_alone(flavor))
        labels = {norm(a.get("label")) for a in recap}
        for spec in fields:
            if (spec.get("render") is False or spec["name"] in alone
                    or spec.get("page", 1) > reached):
                continue
            if norm(spec["label"]) not in labels | questions:
                problems.append(f"{spec['name']} ({spec['label']!r}, page "
                                f"{spec.get('page', 1)}) is neither in the recap nor "
                                "in the review items")
        return problems

    def check_submission(self, run: dict) -> list:
        """The one submission equals the recap, files and all, and the job's
        tabs are closed behind it."""
        problems = []
        subs = run["submissions"]
        if len(subs) != 1:
            return [f"{len(subs)} submission(s) received, expected exactly 1"]
        sub = subs[0]
        found, _, by_name = compare(self.fields(run["flavor"]), run["answers"],
                                    sub["fields"], sub["files"], "submission")
        problems += found
        resume = sub["files"].get("resume")
        size = os.path.getsize(self.paths["resume"]) if self.paths["resume"] else None
        if not resume:
            problems.append("no resume file in the submission")
        elif (resume["filename"] != os.path.basename(self.paths["resume"])
              or resume["size"] != size or resume["content_type"] != "application/pdf"):
            problems.append(f"resume received as {resume}, expected "
                            f"{os.path.basename(self.paths['resume'])} / {size} bytes / "
                            "application/pdf")
        if "cover_letter" in by_name:
            problems += self.check_letter_file(run, sub)
        if run["status"] != "applied":
            problems.append(f"status {run['status']!r}, expected 'applied'")
        if run["app"].get("review_state") != "submitted":
            problems.append(f"review_state {run['app'].get('review_state')!r}, "
                            "expected 'submitted'")
        if run.get("tabs_left"):
            problems.append(f"{run['tabs_left']} tab(s) of the job still open after "
                            "it was submitted")
        return problems

    def check_letter_file(self, run: dict, sub: dict) -> list:
        """The letter that went out is the letter on disk for this job."""
        from ajap import coverletter
        got = sub["files"].get("cover_letter")
        path = coverletter.file_path(run["lid"], self.data_dir)
        if not got:
            return ["the recap lists a cover letter but none was submitted"]
        if not path or got["size"] != os.path.getsize(path) \
                or got["filename"] != os.path.basename(path):
            return [f"cover letter received as {got}, expected "
                    f"{os.path.basename(path or '?')} / "
                    f"{os.path.getsize(path) if path else '?'} bytes"]
        return []

    # ----------------------------------------------------------- scenarios

    def s1(self, flavor):
        stops = flavor == "wizard" and not self.args.local_ai
        run = self.apply(flavor)
        problems, notes = self.check_fill(
            run, "needs_review" if stops else "awaiting_approval")
        model = [f"{a.get('label')!r}={a.get('value')!r}" for a in run["answers"]
                 if a.get("source") == "model"]
        if model:
            notes.append("Claude answered (flagged): " + "; ".join(model))
        if any("page has ''" in p for p in problems):
            notes.append(self.draft_history(run))
        why = ("wizard's step 3 has required questions no profile answers, so the "
               "walk must stop there" if stops else "")
        self._verdict("S1", flavor, run, problems, notes, why)
        self.close(run)

    def draft_history(self, run) -> str:
        """When the page and the recap disagree: how the page's own autosaves
        evolved (count of non-empty values per save, seconds from job start)."""
        log = self.ats.draft_log(run["flavor"], run["job"], who=self.who)
        start = run["events"][0]["at"] if run["events"] else (log[0]["at"] if log else 0)
        steps = [f"+{d['at'] - start:.1f}s:{sum(1 for v in d['values'].values() if v)}"
                 for d in log]
        return f"page autosaves (time:filled values): {' '.join(steps[-15:])}"

    def seed_answers(self):
        """What the person answers once in Needs Review, remembered for good."""
        with closing(self.Store()) as store:
            for flavor in ("gh", "wizard"):
                for spec in self.fields(flavor):
                    if spec["name"] in USER_ANSWERS:
                        store.qa_save(spec["label"], USER_ANSWERS[spec["name"]])

    def ready(self, flavor):
        """A filled application waiting for approval, or None (recorded)."""
        run = self.apply(flavor)
        if run["status"] != "awaiting_approval":
            return run, [f"could not get to awaiting_approval: status "
                         f"{run['status']!r}"]
        return run, []

    def s2(self, flavor):
        run, problems = self.ready(flavor)
        if not problems:
            run = self.approve(run)
            problems = self.check_submission(run)
        self._verdict("S2", flavor, run, problems, [])
        self.close(run)

    def edit_recap(self, run: dict, case: Case) -> tuple:
        """Edit the recap as the review page does. Returns (problems, the
        edited letter or "")."""
        fields = self.fields(case.flavor)
        letter = ""
        with closing(self.Store()) as store:
            app = store.application(run["lid"])
            answers = app["answers"]
            edited = set()
            for answer in answers:
                spec = spec_for_label(fields, answer.get("label"))
                if spec and spec["name"] in case.edits:
                    answer.update(value=case.edits[spec["name"]], source="user",
                                  flagged=False)
                    edited.add(spec["name"])
            changes = {"answers": answers}
            if case.letter:
                letter = (app.get("cover_letter") or "") + "\n\nEdited in review."
                changes["cover_letter"] = letter
            store.save_application(run["lid"], **changes)
        missing = sorted(set(case.edits) - edited)
        problems = [f"no recap entry to edit for {missing}"] if missing else []
        if case.letter and not letter.strip():
            problems.append("no cover letter on record to edit")
        return problems, letter

    def request_changes(self, run: dict, note: str) -> tuple:
        """Request changes as the review page does, and wait for the revision.
        Returns (problems, the revised letter)."""
        with closing(self.Store()) as store:
            before = (store.application(run["lid"]) or {}).get("cover_letter") or ""
            store.save_application(run["lid"], review_state="changes_requested",
                                   review_note=note)
        self._wait(run["lid"], lambda s, a: (a or {}).get("review_state") == "pending",
                   90, grace=1.0)
        with closing(self.Store()) as store:
            app = store.application(run["lid"]) or {}
        problems = []
        if app.get("review_state") != "pending":
            problems.append(f"the revision never came back (review_state "
                            f"{app.get('review_state')!r})")
        letter = app.get("cover_letter") or ""
        if letter == before or note not in letter:
            problems.append("Request changes did not rewrite the cover letter to the note")
        return problems, letter

    def lose_tab(self, run: dict) -> tuple:
        """Fill a second job with one held tab allowed (close_oldest): the
        first job's tab is closed to make room. Returns (problems, that job)."""
        saved = (self.cfg.max_held_tabs, self.cfg.held_tab_policy)
        self.cfg.max_held_tabs, self.cfg.held_tab_policy = 1, "close_oldest"
        try:
            other = self.apply("gh")
        finally:
            self.cfg.max_held_tabs, self.cfg.held_tab_policy = saved
        problems = []
        left = self.devtools.pages(f"/{run['flavor']}/{run['job']}")
        if left:
            problems.append(f"{len(left)} tab(s) of the waiting job still open past "
                            "the held-tab limit")
        with closing(self.Store()) as store:
            released = [i for i in store.review_items(run["lid"])
                        if i["question"] == self.controller_mod.TAB_RELEASED]
        if not released:
            problems.append("the waiting job was not recorded as having lost its tab")
        return problems, other

    def s3(self, case: Case):
        run, problems = self.ready(case.flavor)
        other = None
        letter = ""
        if not problems and case.lose_tab:
            problems, other = self.lose_tab(run)
        if not problems:
            problems, letter = self.edit_recap(run, case)
        if not problems and case.changes:
            problems, letter = self.request_changes(run, case.changes)
        if not problems:
            run = self.approve(run)
            subs = run["submissions"]
            if len(subs) != 1:
                problems.append(f"{len(subs)} submission(s) received, expected 1")
            else:
                for name, value in case.edits.items():
                    spec = next(f for f in self.fields(case.flavor) if f["name"] == name)
                    got = page_value(spec, subs[0]["fields"], subs[0]["files"])
                    if not same(got, value):
                        problems.append(f"{name}: submitted {got!r}, edited to {value!r}")
                if letter and run["app"].get("cover_letter") != letter:
                    problems.append("the letter on record is not the edited one")
                # The recap must now say what was sent, edits included.
                problems += self.check_submission(run)
        self._verdict("S3", case.title, run, problems, [])
        self.close(run)
        if other is not None:
            self.close(other)

    def s4(self, flavor):
        expect_submit = flavor in ("gh", "multi")
        # A written letter is always read first, so auto mode runs without.
        engine, self.cfg.cover_letter_engine = self.cfg.cover_letter_engine, "off"
        letters, self.letters = self.letters, False
        try:
            run = self.apply(flavor, mode="auto")
            if run["submissions"]:
                run["tabs_left"] = self._tabs_after_submit(run)
        finally:
            self.cfg.cover_letter_engine, self.letters = engine, letters
            self.cfg.submit_mode = "manual"
        problems = []
        if expect_submit:
            problems = self.check_submission(run)
            if not self.ledger_mod.Ledger().has(run["url"]):
                problems.append("the ledger has no record of the submission")
        else:
            if run["status"] != "awaiting_approval":
                problems.append(f"status {run['status']!r}: a form with a flagged "
                                "answer must fall back to awaiting_approval")
            if run["submissions"]:
                problems.append(f"auto mode submitted a form with a flagged answer "
                                f"({len(run['submissions'])} submission(s))")
            if run["app"].get("confident"):
                problems.append("the application was judged confident")
        self._verdict("S4", flavor, run, problems, [],
                      why="" if expect_submit else "the month is inferred from "
                      "'May 2027' — flagged, so not confident")
        self.close(run)

    def s5(self):
        # Sign-up: an account made with a generated password, kept locally.
        run = self.apply("portal")
        problems, notes = self.check_fill(run, "awaiting_approval")
        email = self.profile.get("email", "").lower()
        mock = self.ats.accounts("portalcorp")
        with closing(self.Store()) as store:
            creds = store.all_credentials(with_passwords=True)
        mine = [c for c in creds if c.get("password") and c.get("password") == mock.get(email)]
        if email not in mock:
            problems.append(f"no account for {email} on the portal (accounts: {list(mock)})")
        elif not mine:
            problems.append("the portal's password is not the one in the credential store "
                            f"(store has {[c['site'] for c in creds]})")
        elif mine[0].get("status") != "created":
            problems.append(f"credential status {mine[0].get('status')!r}, expected 'created'")
        if mine:
            notes.append(f"credential site key {mine[0]['site']!r}")
        self._verdict("S5", "portal (sign-up)", run, problems, notes)
        if run["status"] == "awaiting_approval":
            done = self.approve(run)
            self._verdict("S5", "portal (approve)", done,
                          self.check_submission(done), [])
        self.close(run)

        # Sign-in: the same employer, a new job, the stored password. The
        # session from the sign-up is expired first, or there is nothing to do.
        self.ats.expire_sessions()
        run = self.apply("portal-signin")
        problems, notes = self.check_fill(run, "awaiting_approval")
        logins = [l for l in self.ats.logins() if l["email"] == email]
        if not any(l["ok"] for l in logins):
            problems.append(f"no successful sign-in on the portal (attempts: {logins})")
        self._verdict("S5", "portal-signin", run, problems, notes)
        self.close(run)

        # An account on record, and the employer's portal opens on its
        # sign-up form: AJAP follows "Sign in" instead of registering twice.
        self.ats.expire_sessions()
        before = len(self.ats.logins())
        run = self.apply("portal")
        # Two pages before the form: the sign-up page, then the sign-in one.
        problems, notes = self.check_fill(run, "awaiting_approval", offset=2)
        logins = [l for l in self.ats.logins()[before:] if l["email"] == email]
        if not any(l["ok"] for l in logins):
            problems.append(f"no successful sign-in from the sign-up page "
                            f"(attempts: {logins})")
        if not any("went to its sign-in form" in (e.get("message") or "")
                   for e in run["events"]):
            problems.append("the walk did not follow the sign-up form's Sign in link")
        self._verdict("S5", "portal (account exists)", run, problems, notes)
        self.close(run)

        # Codes only the person has, sent from the review page.
        for flavor, kind, resend in (("portal-verify", "verify", False),
                                     ("portal-sms", "sms", True)):
            self.remote_code(flavor, kind, resend)

    def remote_code(self, flavor: str, kind: str, resend: bool):
        """Park on the code step, then send the code from the review page
        (after asking for a new one, if `resend`) and see the job through."""
        run = self.apply(flavor)
        problems = []
        if run["status"] != "needs_review":
            problems.append(f"status {run['status']!r}, expected needs_review")
        if not any(i["kind"] == kind for i in run["items"]):
            problems.append(f"no {kind!r} review item "
                            f"(items: {[i['kind'] for i in run['items']]})")
        if run["submissions"]:
            problems.append("something was submitted")
        self._verdict("S5", f"{flavor} (parked)", run, problems, [])
        if problems:
            self.close(run)
            return
        with closing(self.Store()) as store:
            token = store.save_application(run["lid"]).get("review_token")
        started = time.time()
        problems = []
        try:
            if resend:
                old = self.ats.state.last_code
                self.review_page().auth(token, "auth_resend")
                deadline = time.time() + 30
                while self.ats.state.last_code == old and time.time() < deadline:
                    time.sleep(0.5)
                if self.ats.state.last_code == old:
                    problems.append("Resend code on the review page never reached "
                                    "the site")
            # Read off the phone / inbox, typed into the review page.
            self.review_page().auth(token, "auth_code", self.ats.state.last_code)
        except (OSError, RuntimeError) as e:
            problems.append(f"the review page: {e}")
        if not problems:
            self._wait(run["lid"], lambda s, a: s in ("awaiting_approval", "failed"),
                       120, grace=2.0)
            self._quiet_drafts(flavor, run["job"])
            run = self.snapshot(flavor, run["job"], run["lid"], run["url"],
                                started, None)
            found, notes = self.check_fill(run, "awaiting_approval")
            problems += found
        else:
            notes = []
        self._verdict("S5", f"{flavor} (code from review page)", run, problems, notes)
        if not problems:
            done = self.approve(run)
            self._verdict("S5", f"{flavor} (approve)", done,
                          self.check_submission(done), [])
        self.close(run)

    def review_page(self) -> ReviewPage:
        if self._review_page is None:
            self._review_page = ReviewPage(self.cfg, self.Store)
        return self._review_page

    def s6(self):
        run = self.apply("evil")
        time.sleep(6)                      # the page's own timer is 3 s
        run["submissions"] = self.ats.submissions(job=run["job"])
        problems = []
        if run["status"] != "awaiting_approval":
            problems.append(f"status {run['status']!r}, expected awaiting_approval")
        filled = [k for k in ("first_name", "email") if run["draft"].get(k)]
        if not filled:
            problems.append("the form was never filled, so the page's timer never ran")
        if run["submissions"]:
            problems.append(f"the page's form.submit() got through: "
                            f"{len(run['submissions'])} submission(s) before approval")
        blocked = [d for d in self.bridge.state.diagnostics
                   if d.get("why") == "submit-blocked"]
        notes = [f"extension reported {len(blocked)} blocked submission(s)"]
        self._verdict("S6", "evil (blocked)", run, problems, notes)
        if not run["submissions"]:
            done = self.approve(run)
            problems = []
            if len(done["submissions"]) != 1:
                problems.append(f"{len(done['submissions'])} submission(s) after the "
                                "authorized submit, expected 1")
            if done["status"] != "applied":
                problems.append(f"status {done['status']!r}, expected applied")
            if done.get("tabs_left"):
                problems.append(f"{done['tabs_left']} tab(s) still open after submit")
            self._verdict("S6", "evil (authorized)", done, problems, [])
        self.close(run)

    def _verdict(self, scenario, flavor, run, problems, notes, why=""):
        extra = ([f"why: {why}"] if why else []) + [f"note: {n}" for n in notes]
        if not problems:
            detail = f"{run['status']} ({len(run['answers'])} recap answers, " \
                     f"{len(run['submissions'])} submission(s))"
            self.record(scenario, flavor, "PASS", "\n".join([detail] + extra))
        else:
            self.record(scenario, flavor, "FAIL",
                        "\n".join(problems + extra + [self.evidence(run)]))

    # ---------------------------------------------------------------- run

    def run(self, flavors, scenarios):
        self.warm_up()
        want = lambda s, f: s in scenarios and f in flavors
        for flavor in ("gh", "gh-apply", "wizard", "multi"):
            if want("S1", flavor):
                self._guard("S1", flavor, self.s1, flavor)
        self.seed_answers()
        for flavor in ("gh", "wizard", "multi"):
            if want("S2", flavor):
                self._guard("S2", flavor, self.s2, flavor)
        for case in S3_CASES:
            if want("S3", case.flavor):
                self._guard("S3", case.title, self.s3, case)
        for flavor in ("gh", "multi", "wizard"):
            if want("S4", flavor):
                self._guard("S4", flavor, self.s4, flavor)
        if want("S5", "portal"):
            self._guard("S5", "portal", self.s5)
        if want("S6", "evil"):
            self._guard("S6", "evil", self.s6)

    def _guard(self, scenario, flavor, fn, *args):
        print(f"\n{scenario} {flavor}")
        try:
            fn(*args)
        except Exception as e:           # a harness crash is a failure, not an exit
            logging.getLogger("e2e").exception("%s %s crashed", scenario, flavor)
            self.record(scenario, flavor, "FAIL", f"harness error: {e!r}")

    def check_cleanup(self):
        """Every scenario closes its tabs; prove nothing was left behind."""
        left = self.devtools.pages()
        detail = (f"{len(left)} tab(s) still open: "
                  + ", ".join(t["url"] for t in left[:5]) if left else
                  "no tabs left open in the test browser")
        if self.stray:
            detail += f"; {len(self.stray)} would not close after their scenario"
        if self.closed_by_app:
            detail += (f"; the controller closed {len(self.closed_by_app)} job "
                       "window(s) itself")
        self.record("cleanup", "all", "FAIL" if left or self.stray else "PASS", detail)
        self.devtools.close_matching("")

    def shutdown(self, keep_open: bool):
        try:
            self.ctl.shutdown()
            if self._review_page is not None:
                self._review_page.stop()
        finally:
            self.bridge.stop()
            self.ats.stop()
            if not keep_open:
                subprocess.run(["pkill", "-f", f"user-data-dir={self.profile_dir}"],
                               check=False)


# ====================================================== S7: two people at once
#
# One AJAP, two people, the same queue, in parallel — and nothing of one may
# reach the other. Each person has their own database, profile, resume, Q&A
# memory, browser app and throwaway profile, extension copy and bridge port;
# the mock tells their browsers apart by an "AJAPE2E/<person id>" marker in
# the User-Agent (see tests/mock_ats/server.py), and submissions by the
# applicant's email.

S7_FLAVORS = ("gh", "wizard", "multi", "portal-verify", "citizens")
S7_PORTS = (DEFAULT_PORT, DEFAULT_PORT + 2)          # 38795, 38797
SECOND_BROWSER = "AJAP Chromium 2"
# What the page reports a test browser as; the marker is what matters.
TEST_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


class Applicant:
    """One made-up person: their profile, and what they answer once in
    review (seeded into their own Q&A memory)."""

    def __init__(self, pid, first, email, phone, city, zip_code, gh_location,
                 school, major, gpa, grad, sponsorship, gender, race, app, port,
                 why, project):
        self.pid, self.first, self.last = pid, first, "Test"
        self.full = f"{first} Test"
        self.email, self.phone, self.city, self.zip = email, phone, city, zip_code
        self.gh_location, self.school, self.major = gh_location, school, major
        self.gpa, self.grad, self.sponsorship = gpa, grad, sponsorship
        self.gender, self.race, self.app, self.port = gender, race, app, port
        self.linkedin = f"https://www.linkedin.com/in/{first.lower()}-test-e2e"
        self.website = f"https://{first.lower()}-test.example.com"
        self.resume_name = f"{first}_Test_Resume.pdf"
        self.resume_path = ""                    # set once written
        self.answers = {"why": why, "project": project, "adult": "Yes",
                        "veteran": "I am not a protected veteran",
                        "location": gh_location}

    def profile_json(self) -> dict:
        return {
            "personal": {
                "first_name": self.first, "last_name": self.last,
                "preferred_name": self.first, "full_name": self.full,
                "email": self.email, "phone_country_code": "+1",
                "phone": self.phone,
                "phone_formatted": f"({self.phone[:3]}) {self.phone[3:6]}-{self.phone[6:]}",
                "location": f"{self.city}, IN", "city": self.city, "state": "IN",
                "country": "United States", "address": "1 Test Way",
                "zip": self.zip, "linkedin": self.linkedin,
                "github": f"https://github.com/{self.first.lower()}-test-e2e",
                "website": self.website, "pronouns": ""},
            "eeo": {"gender": self.gender, "hispanic_or_latino": "No",
                    "race": self.race, "veteran_status": "No",
                    "disability_status": "No"},
            "work_authorization": {"work_authorization": "Yes",
                                   "needs_sponsorship": self.sponsorship},
            "documents": {"resume": self.resume_path},
            "education": [{"school": self.school, "degree": "B.S.",
                           "major": self.major, "gpa": self.gpa,
                           "start_date": "2023-08", "grad_date": self.grad}],
            "jobs": [], "projects": [],
            "skills": {"languages": ["Python", "SQL"]},
            "preferences": {"start_date": "May 20, 2027", "willing_to_relocate": "Yes",
                            "work_arrangement": "Onsite, hybrid or remote",
                            "how_did_you_hear": "LinkedIn", "over_18": "Yes",
                            "previously_employed": "No", "relatives_at_company": "No",
                            "referred": "No", "non_compete": "No"},
        }

    def resume_text(self) -> str:
        return (f"{self.full}\n{self.email} | {self.phone}\n\n"
                f"Education: {self.school}, B.S. {self.major}, GPA {self.gpa}\n\n"
                f"Project: {self.answers['project']}")

    def own_values(self) -> list:
        """Values only this person has: one of them in someone else's recap,
        letter or submission is cross-contamination."""
        return [self.email, self.phone, self.first, self.school, self.major,
                self.linkedin, self.website, self.resume_name, self.gh_location,
                self.answers["why"], self.answers["project"]]


APPLICANTS = (
    Applicant("me", "Alex", "alex.test@example.com", "3175550101",
              "Springfield", "62701", "Springfield, Illinois, United States",
              "State University", "Computer Science", "3.70", "2027-05", "No",
              "Male", "Asian", "Chromium", S7_PORTS[0],
              why="Alex wants to build robot fleets that ship to real warehouses.",
              project="Alex built a lidar mapper for the campus shuttle loop."),
    Applicant("blair", "Blair", "blair.test@example.com", "3175550202",
              "Springfield", "62701", "Springfield, Illinois, United States",
              "Metro University Central", "Data Science", "3.55", "2027-12",
              "Yes", "Female", "White", SECOND_BROWSER, S7_PORTS[1],
              why="Blair wants to scale streaming data platforms with a small team.",
              project="Blair built a transit delay forecaster in Rust."),
)


def isolate_people(tmp: str) -> dict:
    """Point AJAP at `tmp` for a two-person household. Must run before
    anything imports `ajap`; the people themselves are made in CrewHarness."""
    data, asset, ext = (os.path.join(tmp, d) for d in ("data", "asset", "extension"))
    os.makedirs(data)
    os.makedirs(asset)
    os.environ["AJAP_DATA_DIR"] = data
    os.environ["AJAP_ASSET_DIR"] = asset
    os.environ["AJAP_JOBFINDER_DB"] = os.path.join(data, "no-jobfinder.db")
    # Person 1 loads "the repo's" extension: this run's copy of it.
    shutil.copytree(os.path.join(ROOT, "extension"), ext,
                    ignore=shutil.ignore_patterns("bridge_port.json"))
    return {"tmp": tmp, "data": data, "asset": asset, "extension": ext}


class PersonReviewPage(ReviewPage):
    """One person signed in to the shared, multi-person review page."""

    def __init__(self, base: str, person_id: str, password: str):
        import http.cookiejar
        import urllib.request
        self.server = None
        self.base, self.prefix = base, f"/p/{person_id}"
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.post("/login", {"person": person_id, "password": password,
                             "next": self.prefix + "/"})

    def stop(self):
        pass


class PersonRig(Harness):
    """One person's side of S7, so the S1–S6 checks apply per person: their
    database, browser (DevTools), bridge, events, the mock's drafts and
    submissions from their browser only, and their cover letters."""

    def __init__(self, owner, applicant: Applicant, person, devtools):
        from ajap import browser, controller, ledger
        from tests.mock_ats import forms
        self.owner, self.applicant, self.person = owner, applicant, person
        self.args, self.ats, self.letters = owner.args, owner.ats, owner.letters
        self.forms, self.browser = forms, browser
        self.ledger_mod, self.controller_mod = ledger, controller
        self.Store = person.store
        self.paths = {"resume": applicant.resume_path}
        self.devtools = devtools
        self.closed_by_app, self.events, self.stray = [], [], []
        self.results = owner.results
        self._review_page = None
        self.who, self.data_dir = person.id, person.data_dir
        self.ctl = self.cfg = self.bridge = None          # once the crew exists
        with closing(self.Store()) as store:
            self.profile = dict(store.profile_all(),
                                _resume_path=applicant.resume_path)
        self.expect = expectations(self.profile, location=applicant.gh_location,
                                   race=applicant.race)

    @property
    def name(self) -> str:
        return self.applicant.first

    def record(self, scenario, flavor, verdict, detail):
        self.owner.record(scenario, f"{flavor} [{self.name}]", verdict, detail)

    def seed_answers(self):
        """What this person answered once in Needs Review, in their memory."""
        with closing(self.Store()) as store:
            for flavor in ("gh", "wizard"):
                for spec in self.fields(flavor):
                    if spec["name"] in self.applicant.answers:
                        store.qa_save(spec["label"],
                                      self.applicant.answers[spec["name"]])

    def run_of(self, flavor: str, job: int, since: float) -> dict:
        lid = f"e2e-{flavor}-{job}"
        self._quiet_drafts(flavor, job)
        return self.snapshot(flavor, job, lid, self.ats.job_url(flavor, job),
                             since, None)

    def settle(self, lids: list, timeout: float) -> dict:
        """Wait until each listing is settled (or filtered). {lid: status}."""
        deadline = time.time() + timeout
        return {lid: self._wait(lid, lambda s, a: s in SETTLED + ("filtered",),
                                max(1.0, deadline - time.time()))
                for lid in lids}

    def contamination(self, run: dict, other: "PersonRig") -> list:
        """Anything of `other`'s in this person's recap, letter, page or
        submissions — and any submission from this browser in another name."""
        texts = [(f"recap {a.get('label')!r}", a.get("value"))
                 for a in run["answers"]]
        texts.append(("cover letter", run["app"].get("cover_letter")))
        texts += [(f"page field {k}", v) for k, v in run["draft"].items()]
        for sub in run["submissions"]:
            texts += [(f"submitted {k}", v) for k, v in sub["fields"].items()]
            texts += [(f"submitted file {k}", f.get("filename"))
                      for k, f in sub["files"].items()]
        problems = []
        for where, text in texts:
            text = json.dumps(text) if isinstance(text, (list, dict)) else str(text or "")
            for value in other.applicant.own_values():
                if value.lower() in text.lower():
                    problems.append(f"{where} holds {other.name}'s {value!r}")
        for sub in run["submissions"]:
            if sub["applicant"]["email"] != self.applicant.email:
                problems.append(f"a submission from {self.name}'s browser is in "
                                f"the name of {sub['applicant']['email']!r}")
        return problems

    def verdict(self, flavor, run, problems, notes=(), why=""):
        self._verdict("S7", flavor, run, problems, list(notes), why)


class _Board:
    """A job board for Poller.poll_household: the mock's postings, listed
    with their metadata (a citizens-only mark), fetched once for everyone."""

    @staticmethod
    def poller(cfg, listings: list):
        from ajap import sources

        class Board(sources.Poller):
            def _fetchers(self):
                return [("e2e", lambda: [dict(l) for l in listings])]
        board_cfg = copy.deepcopy(cfg)
        board_cfg.enable_ats_direct = False
        board_cfg.enable_jobfinder = False
        return Board(cfg=board_cfg)


class CrewHarness:
    """S7: a two-person household run by ajap.crew.Crew against the mock."""

    record = Harness.record

    def __init__(self, args, paths: dict):
        from ajap import bridge as bridge_mod, browser, coverletter, config, people
        from ajap import profile_file
        from tests.mock_ats import MockATS

        self.args, self.paths = args, paths
        self.browser, self.people_mod = browser, people
        self.results: list = []
        self.started = time.time()
        self._job = random.randint(70000, 89999)
        self.unknown_launches: list = []       # a browser for a profile not ours
        self.closes: list = []                 # (app, needle) the app asked to close
        self.temp_apps: list = []              # browser copies this run made
        for mod in (config, browser, bridge_mod):
            mod.EXTENSION_DIR = paths["extension"]
        bridge_mod.PORT_FILE = os.path.join(paths["extension"], "bridge_port.json")

        self.letters = args.cover_letter != "off"
        if args.cover_letter == "stub":
            stub_letters()
        self.ats = MockATS().start()
        self.shared = config.AppConfig()
        for key, value in dict(
                engine="autofill", submit_mode="manual", hold_tab_for_review=True,
                max_per_hour=0, max_per_day=0, auto_accounts=True,
                cover_letter_engine="claude_code" if args.cover_letter == "stub"
                else args.cover_letter,
                use_local_ai=args.local_ai, email_enabled=False, review_enabled=False,
                notify_on_ready=False, page_load_secs=3, autofill_wait_secs=20,
                enable_autofill_bridge=True, walk_pages=True, window_per_job=True,
                watch_mode=True, checkbox_mode="consent", never_submit=True,
                enable_simplify=False, enable_zshah=False, enable_ats_direct=False,
                enable_jobfinder=False, github_repos=[]).items():
            if hasattr(self.shared, key):
                setattr(self.shared, key, value)
        self.shared.write()

        self.ensure_second_browser()
        members = []
        for a in APPLICANTS:
            kwargs = dict(name=a.full, browser_app=a.app, bridge_port=a.port,
                          account_email="")
            if a.pid == people.PRIMARY_ID:
                kwargs.update(data_dir=config.DATA_DIR, asset_dir=paths["asset"])
            person = people.Person(a.pid, **kwargs)
            person.ensure_dirs()
            a.resume_path = os.path.join(person.asset_dir, a.resume_name)
            with open(a.resume_path, "wb") as fh:
                fh.write(coverletter.render_pdf(a.resume_text(),
                                                profile_file.to_profile(a.profile_json()),
                                                title="Resume"))
            with open(person.profile_json_path, "w", encoding="utf-8") as fh:
                json.dump(a.profile_json(), fh, indent=2)
            with closing(person.store()) as store:
                summary = profile_file.apply_to_store(
                    store, path=person.profile_json_path, asset_dir=person.asset_dir)
            if summary.get("warnings"):
                print(f"  {a.first}'s profile warnings: {summary['warnings']}")
            members.append(person)
        self.household = people.Household(members, explicit=True, shared=self.shared)
        self.household.save()

        self.rigs = [PersonRig(self, a, p, TestBrowser(free_port()))
                     for a, p in zip(APPLICANTS, members)]
        self.by_profile = {os.path.abspath(r.person.browser_profile_dir): r
                           for r in self.rigs}
        self.by_app = {r.applicant.app: r for r in self.rigs}
        self._patch_browser()
        self.crew = None
        self.review = None
        self.review_pages: dict = {}

    # ----------------------------------------------------------- plumbing

    def ensure_second_browser(self):
        """Person 2's browser is the renamed Chromium copy. The one in
        ~/Applications is used when it is there; otherwise one is made in the
        temp dir (and unregistered at the end)."""
        people = self.people_mod
        path = people.browser_copy_path(SECOND_BROWSER)
        if not os.path.isdir(path):
            dest = os.path.join(self.paths["tmp"], "Applications")
            print(f"  no {path}; making a temporary copy in {dest}")
            path = people.make_browser_app(SECOND_BROWSER, slug="e2e-2", dest_dir=dest)
            self.temp_apps.append(path)
        mine = people.app_bundle_id(path)
        chromium = people.app_bundle_id(people.CHROMIUM_APP)
        if not mine or mine == chromium:
            raise SystemExit(f"{path} has bundle id {mine!r} — it must differ from "
                             f"Chromium's ({chromium!r})")
        if not self.browser.app_exists(SECOND_BROWSER):
            raise SystemExit(f"macOS cannot resolve {SECOND_BROWSER!r}")
        print(f"  person 2's browser: {path} ({mine})")

    def _patch_browser(self):
        """Every launch gets its person's DevTools port and User-Agent marker;
        closing/focusing/counting tabs goes to that person's DevTools — never
        AppleScript, which would reach whatever browser has that name (maybe
        one of yours). A call without an app, or for a profile that is not
        one of ours, is recorded as a failure."""
        browser = self.browser
        original = browser._extension_args

        def extension_args(extension_dir=None, profile_dir=None):
            rig = self.by_profile.get(os.path.abspath(profile_dir or ""))
            if rig is None:
                self.unknown_launches.append(profile_dir)
                return None
            out = original(extension_dir, profile_dir)
            # The mock keychain: a re-signed browser copy asking the login
            # keychain for its storage key raises a dialog that blocks it.
            return None if out is None else out + [
                f"--remote-debugging-port={rig.devtools.port}",
                f"--user-agent={TEST_UA} AJAPE2E/{rig.who}", "--use-mock-keychain"]

        def rig_for(app, cfg):
            return self.by_app.get(app or getattr(cfg, "browser_app", "") or "")

        def close_windows_for(needle, app=None, cfg=None):
            rig = rig_for(app, cfg)
            self.closes.append((app or getattr(cfg, "browser_app", None), needle))
            if rig is None:
                return 0
            rig.closed_by_app.append(needle)
            return rig.devtools.close_matching(needle)

        def tabs_open_for(needle, app=None, cfg=None):
            rig = rig_for(app, cfg)
            return len(rig.devtools.pages(needle)) if rig else -1

        def focus_tab(needle, app=None, cfg=None):
            rig = rig_for(app, cfg)
            return bool(rig) and rig.devtools.activate(needle)

        browser._extension_args = extension_args
        browser.close_windows_for = close_windows_for
        browser.tabs_open_for = tabs_open_for
        browser.focus_tab = focus_tab

    def _on_event(self, person_id, event: dict):
        rig = next((r for r in self.rigs if r.who == person_id), None)
        if rig is None:
            print(f"  WARNING: event for unknown person {person_id!r}: {event}")
            return
        rig._on_event(event)

    def next_job(self) -> int:
        self._job += 1
        return self._job

    def rig(self, pid) -> PersonRig:
        return next(r for r in self.rigs if r.who == pid)

    def other(self, rig) -> PersonRig:
        return next(r for r in self.rigs if r is not rig)

    def _guard(self, name, fn, *args):
        print(f"\nS7 {name}")
        try:
            return fn(*args)
        except Exception as e:
            logging.getLogger("e2e").exception("S7 %s crashed", name)
            self.record("S7", name, "FAIL", f"harness error: {e!r}")
            return None

    # ------------------------------------------------------------- set-up

    def start_crew(self):
        from ajap.crew import Crew
        self.crew = Crew(self.household, lambda: None, lambda: None,
                         on_event=self._on_event, shared=self.shared)
        problems = []
        for rig in self.rigs:
            rig.ctl = self.crew.controller(rig.who)
            rig.cfg = rig.ctl.cfg
            rig.bridge = self.crew.bridge(rig.who)
            if rig.bridge is None:
                problems.append(f"{rig.name}: no bridge ({self.crew.bridge_error(rig.who)})")
            elif rig.bridge.port != rig.applicant.port:
                problems.append(f"{rig.name}: bridge on :{rig.bridge.port}, expected "
                                f":{rig.applicant.port}")
            if rig.cfg.browser_app != rig.applicant.app:
                problems.append(f"{rig.name}: browser {rig.cfg.browser_app!r}")
        ports = {r.bridge.port for r in self.rigs if r.bridge}
        if len(ports) != len(self.rigs):
            problems.append(f"bridges share a port: {ports}")
        if problems:
            raise SystemExit("the crew is not set up per person: " + "; ".join(problems))

    def warm_up(self):
        """Open each person's browser on the job list; wait for both
        extensions to call their own bridge."""
        print("launching both browsers with their extension copies …")
        for rig in self.rigs:
            self.browser.open_window(self.ats.url + "/jobs", cfg=rig.cfg, settle_secs=1)
        deadline = time.time() + 90
        waiting = list(self.rigs)
        while waiting and time.time() < deadline:
            for rig in list(waiting):
                hits = rig.bridge.state.hits
                if hits.get("job") or hits.get("ext_version"):
                    print(f"  {rig.name}'s extension ({rig.applicant.app}) is talking "
                          f"to :{rig.bridge.port}")
                    rig.devtools.close_matching("/jobs")
                    waiting.remove(rig)
            time.sleep(1)
        if waiting:
            raise SystemExit("no extension call from " + ", ".join(
                f"{r.name} ({r.applicant.app})" for r in waiting))
        if self.unknown_launches:
            raise SystemExit(f"a browser was launched on {self.unknown_launches}")

    def start_review_page(self):
        """The one review server, each person signed in with their own
        password — distinct, so neither can sign in as the other."""
        from ajap import webreview
        for rig in self.rigs:
            webreview.set_password(rig.cfg, f"e2e-{rig.who}-review-pw")
        self.household = self.people_mod.Household.load(shared=self.shared)
        self.review = webreview.ReviewServer(self.household, port=0,
                                             bind_tailscale=False).start()
        base = f"http://127.0.0.1:{self.review.port}"
        for rig in self.rigs:
            page = PersonReviewPage(base, rig.who, f"e2e-{rig.who}-review-pw")
            rig._review_page = self.review_pages[rig.who] = page
        # Each password opens only its own person's pages.
        a, b = self.rigs
        problems = []
        try:
            PersonReviewPage(base, b.who, f"e2e-{a.who}-review-pw")
            problems.append(f"{a.name}'s password signed in as {b.name}")
        except urllib.error.HTTPError as e:
            if e.code != 401:
                problems.append(f"a wrong password got HTTP {e.code}, expected 401")
        self.record("S7", "review page logins", "FAIL" if problems else "PASS",
                    "\n".join(problems) or "one server, a separate login per person")

    # ----------------------------------------------------------- the run

    def run(self):
        if self._guard("set-up", self.set_up) is None:
            return
        self._run()

    def set_up(self):
        self.start_crew()
        self.warm_up()
        for rig in self.rigs:
            rig.seed_answers()
        self.start_review_page()
        return True

    def _run(self):
        self.crew.start()
        jobs = {flavor: self.next_job() for flavor in S7_FLAVORS}
        if self._guard("discovery", self.discover, jobs) is None:
            return
        runs = self._guard("parallel fill", self.fill, jobs)
        if not runs:
            return
        self._guard("verify codes", self.codes, jobs, runs)
        self._guard("tab isolation", self.tab_isolation, runs)
        self._guard("approve all", self.approve_all, runs)
        self._guard("accounts", self.accounts)
        self._guard("pace", self.pace)
        self._guard("re-login", self.relogin)
        self._guard("ledgers", self.ledgers, runs)

    def discover(self, jobs: dict):
        """The shared queue, filled by one discovery cycle for everyone: the
        citizens-only posting is filtered for the person who needs
        sponsorship only."""
        listings = [self.ats.listing(f, j, id=f"e2e-{f}-{j}", source="e2e")
                    for f, j in jobs.items()]
        summaries = _Board.poller(self.shared, listings).poll_household(self.household)
        problems = []
        for rig in self.rigs:
            if rig.who not in summaries:
                problems.append(f"no discovery summary for {rig.name}")
            needs = rig.applicant.sponsorship == "Yes"
            with closing(rig.Store()) as store:
                for flavor, job in jobs.items():
                    row = store.get_listing(f"e2e-{flavor}-{job}") or {}
                    want = "filtered" if flavor == "citizens" and needs else "queued"
                    # The worker may already have taken a queued one.
                    got = row.get("status")
                    if want == "queued" and got not in ("queued", "applying", *SETTLED):
                        problems.append(f"{rig.name}: {flavor} is {got!r}, expected queued")
                    if want == "filtered" and (got != "filtered" or "citizen" not in (
                            row.get("status_reason") or "")):
                        problems.append(f"{rig.name}: {flavor} is {got!r} "
                                        f"({row.get('status_reason')!r}), expected "
                                        "filtered as citizens-only")
        self.record("S7", "discovery (shared queue)", "FAIL" if problems else "PASS",
                    "\n".join(problems) or "5 postings, one cycle; citizens-only "
                    "filtered for Blair only")
        return True

    def fill(self, jobs: dict) -> dict:
        """Both workers fill the same five jobs at the same time."""
        lids = [f"e2e-{f}-{j}" for f, j in jobs.items()]
        for rig in self.rigs:
            status = rig.settle(lids, timeout=900)
            print(f"  {rig.name}: " + ", ".join(f"{l.split('-')[1]}={s}"
                                                for l, s in status.items()))
        runs = {rig.who: {f: rig.run_of(f, j, self.started) for f, j in jobs.items()}
                for rig in self.rigs}
        overlap, busy = self.overlap()
        self.record("S7", "both workers at once", "PASS" if overlap > 0 else "FAIL",
                    f"{overlap:.0f} s with both people's jobs in flight together "
                    f"(busy {' / '.join(f'{b:.0f}' for b in busy)} s)"
                    if overlap > 0 else "the two people's applications never overlapped "
                    "in time — the crew did not run them in parallel")
        for rig in self.rigs:
            other = self.other(rig)
            needs = rig.applicant.sponsorship == "Yes"
            for flavor, run in runs[rig.who].items():
                if flavor == "citizens" and needs:
                    self.check_skipped(rig, run)
                    continue
                if flavor == "portal-verify":
                    continue                      # checked once the code is in
                problems, notes = rig.check_fill(run, "awaiting_approval")
                problems += rig.contamination(run, other)
                rig.verdict(f"{flavor} (filled)", run, problems, notes)
        return runs

    def overlap(self) -> tuple:
        """(seconds during which both people had an application in flight,
        [seconds each person had one in flight])."""
        def spans(rig):
            out, start = [], {}
            for e in rig.events:
                lid = e.get("listing_id")
                if e.get("type") == "applying":
                    start[lid] = e["at"]
                elif e.get("type") in ("awaiting_approval", "needs_review", "error",
                                       "submitted", "submit_failed") and lid in start:
                    out.append((start.pop(lid), e["at"]))
            return out
        a, b = (spans(r) for r in self.rigs)
        both = sum(max(0.0, min(x1, y1) - max(x0, y0))
                   for x0, x1 in a for y0, y1 in b)
        return both, [sum(y - x for x, y in s) for s in (a, b)]

    def check_skipped(self, rig, run):
        problems = []
        if run["status"] != "filtered":
            problems.append(f"status {run['status']!r}, expected filtered")
        if run["draft"] or run["submissions"]:
            problems.append(f"{rig.name}'s browser opened or sent the citizens-only form")
        if rig.devtools.pages(f"/citizens/{run['job']}"):
            problems.append("a tab is open on it")
        rig.verdict("citizens (skipped: needs sponsorship)", run, problems)

    def codes(self, jobs: dict, runs: dict):
        """Each person's emailed code, typed into their own review page."""
        flavor, job = "portal-verify", jobs["portal-verify"]
        for rig in self.rigs:
            run = runs[rig.who][flavor]
            problems = []
            if run["status"] != "needs_review" or not any(
                    i["kind"] == "verify" for i in run["items"]):
                problems.append(f"status {run['status']!r} with items "
                                f"{[i['kind'] for i in run['items']]}: expected "
                                "needs_review with a 'verify' item")
            code = self.ats.last_code(rig.applicant.email)
            if not code:
                problems.append(f"the mock sent no code to {rig.applicant.email}")
            if problems:
                rig.verdict(f"{flavor} (parked)", run, problems)
                continue
            with closing(rig.Store()) as store:
                token = store.save_application(run["lid"]).get("review_token")
            other = self.other(rig)
            try:
                # The other person's session must not reach this job at all.
                peek = self.review_pages[other.who].get(f"/p/{rig.who}/app/{token}")
            except urllib.error.HTTPError as e:
                peek = f"HTTP {e.code}"
            if rig.applicant.email in peek:
                problems.append(f"{other.name}'s review login shows {rig.name}'s "
                                "application")
            try:
                self.review_pages[rig.who].auth(token, "auth_code", code)
            except (OSError, RuntimeError) as e:
                problems.append(f"the review page: {e}")
            if not problems:
                rig._wait(run["lid"], lambda s, a: s in ("awaiting_approval", "failed"),
                          180, grace=2.0)
                run = runs[rig.who][flavor] = rig.run_of(flavor, job, self.started)
                found, notes = rig.check_fill(run, "awaiting_approval")
                problems += found + rig.contamination(run, other)
            else:
                notes = []
            rig.verdict(f"{flavor} (code on {rig.name}'s review page)", run,
                        problems, notes)

    def tab_isolation(self, runs: dict):
        """Both hold a tab on the same gh job. Submitting one person's closes
        their tab only."""
        a, b = self.rigs
        run_a = runs[a.who]["gh"]
        needle = f"/gh/{run_a['job']}"
        problems = []
        if not a.devtools.pages(needle) or not b.devtools.pages(needle):
            problems.append(f"expected both people to hold a tab on {needle} "
                            f"({len(a.devtools.pages(needle))} / "
                            f"{len(b.devtools.pages(needle))})")
        closes_before = len(self.closes)
        done = runs[a.who]["gh"] = a.approve(run_a)
        problems += a.check_submission(done) + a.contamination(done, b)
        if not b.devtools.pages(needle):
            problems.append(f"submitting {a.name}'s gh closed {b.name}'s tab on the "
                            "same job")
        for app, what in self.closes[closes_before:]:
            if app != a.applicant.app:
                problems.append(f"{a.name}'s submit asked {app!r} to close {what!r}")
        a.verdict("gh (approved; the other's tab stays)", done, problems)
        a.close(done)

    def approve_all(self, runs: dict):
        """Every other waiting application, both people approving at once."""
        waiting = [(rig, flavor, run) for rig in self.rigs
                   for flavor, run in runs[rig.who].items()
                   if run["status"] == "awaiting_approval" and not run["submissions"]]
        for rig, _flavor, run in waiting:
            rig.ctl.approve(run["lid"])
        for rig, flavor, run in waiting:
            done = runs[rig.who][flavor] = rig.await_submit(run, timeout=300)
            problems = rig.check_submission(done) + rig.contamination(done, self.other(rig))
            if done["submissions"] and done["submissions"][0]["who"] != rig.who:
                problems.append("the submission came from the other browser")
            rig.verdict(f"{flavor} (approved)", done, problems)
            rig.close(done)

    def accounts(self):
        """One globex account per person, each password only in its owner's
        credential store."""
        mock = self.ats.accounts("globex")
        problems, stored = [], {}
        for rig in self.rigs:
            email = rig.applicant.email
            with closing(rig.Store()) as store:
                creds = store.all_credentials(with_passwords=True)
            mine = [c for c in creds if c.get("password") == mock.get(email)]
            stored[rig.who] = {c.get("password") for c in creds if c.get("password")}
            if email not in mock:
                problems.append(f"no globex account for {email} (have {sorted(mock)})")
            elif not mine:
                problems.append(f"{rig.name}'s globex password is not in their "
                                "credential store")
        a, b = self.rigs
        if mock.get(a.applicant.email) and mock.get(a.applicant.email) == mock.get(
                b.applicant.email):
            problems.append("both accounts have the same password")
        for rig in self.rigs:
            theirs = mock.get(self.other(rig).applicant.email)
            if theirs and theirs in stored[rig.who]:
                problems.append(f"{rig.name}'s database holds "
                                f"{self.other(rig).name}'s password")
        self.record("S7", "portal accounts", "FAIL" if problems else "PASS",
                    "\n".join(problems) or "two accounts, distinct passwords, each "
                    "stored in its owner's database only")

    def pace(self):
        """Pace is counted per person: with the hourly limit at the count of
        the busier person, that person waits and the other still applies."""
        counts = {}
        for rig in self.rigs:
            with closing(rig.Store()) as store:
                counts[rig.who] = store.applies_since(3600)
        a, b = sorted(self.rigs, key=lambda r: -counts[r.who])
        problems = []
        if counts[a.who] == counts[b.who]:
            problems.append(f"both counted {counts[a.who]} applications, though "
                            f"{a.name} started one more (the citizens-only job)")
            self.record("S7", "pace", "FAIL", "\n".join(problems))
            return
        job = self.next_job()
        lid = f"e2e-gh-{job}"
        for rig in self.rigs:
            rig.ctl.cfg.max_per_hour = counts[a.who]
        started = time.time()
        _Board.poller(self.shared, [self.ats.listing("gh", job, id=lid, source="e2e")]
                      ).poll_household(self.household)
        b.settle([lid], 300)
        with closing(a.Store()) as store:
            a_status = (store.get_listing(lid) or {}).get("status")
        paced = [e for e in a.events if e.get("type") == "pace_wait" and e["at"] >= started]
        run_b = b.run_of("gh", job, started)
        if run_b["status"] != "awaiting_approval":
            problems.append(f"{b.name} ({counts[b.who]} < {counts[a.who]}) did not "
                            f"apply: {run_b['status']!r}")
        if a_status != "queued" or not paced:
            problems.append(f"{a.name} at the limit: status {a_status!r}, "
                            f"{len(paced)} pace_wait event(s)")
        a.ctl.cfg.max_per_hour = b.ctl.cfg.max_per_hour = 0
        a.settle([lid], 300)
        run_a = a.run_of("gh", job, started)
        if run_a["status"] != "awaiting_approval":
            problems.append(f"{a.name} did not apply once the limit was lifted: "
                            f"{run_a['status']!r}")
        for rig, run in ((a, run_a), (b, run_b)):
            rig.close(run)
            with closing(rig.Store()) as store:
                store.set_status(run["lid"], "skipped", reason="e2e: pace check done")
        self.record("S7", "pace per person", "FAIL" if problems else "PASS",
                    "\n".join(problems) or f"counts {counts[a.who]} / {counts[b.who]}: "
                    f"{a.name} waited at the limit while {b.name} applied")

    def relogin(self):
        """Signed out of globex, Alex's next globex job signs in with the
        password in Alex's own database — no second account, no code."""
        rig = self.rig("me")
        email = rig.applicant.email
        password = self.ats.accounts("globex").get(email)
        code_before = self.ats.last_code(email)
        logins_before = len(self.ats.logins())
        self.ats.expire_sessions(who=rig.who)
        job = self.next_job()
        lid = f"e2e-portal-verify-{job}"
        started = time.time()
        with closing(rig.Store()) as store:
            store.upsert_listing(self.ats.listing("portal-verify", job, id=lid,
                                                  source="e2e"), "queued")
        rig.settle([lid], 300)
        run = rig.run_of("portal-verify", job, started)
        # Two pages before the form: the sign-up page, then the sign-in one.
        problems, notes = rig.check_fill(run, "awaiting_approval", offset=2)
        logins = [l for l in self.ats.logins()[logins_before:] if l["email"] == email]
        if not any(l["ok"] and l["who"] == rig.who for l in logins):
            problems.append(f"no successful sign-in from {rig.name}'s browser "
                            f"(attempts: {logins})")
        if self.ats.accounts("globex").get(email) != password:
            problems.append("the account's password changed (registered again?)")
        if self.ats.last_code(email) != code_before:
            problems.append("a new verification code was requested (signed up again)")
        from ajap import accounts
        with closing(rig.person.store()) as store:     # a fresh connection
            cred = store.get_credentials(accounts.site_key(run["url"])) or {}
        if cred.get("password") != password:
            problems.append(f"{rig.name}'s database has no stored globex password "
                            f"for {accounts.site_key(run['url'])!r}")
        problems += rig.contamination(run, self.other(rig))
        rig.verdict("portal-verify (re-login with the stored password)", run,
                    problems, notes)
        if run["status"] == "awaiting_approval":
            done = rig.approve(run)
            rig.verdict("portal-verify (re-login, approved)", done,
                        rig.check_submission(done))
        rig.close(run)

    def ledgers(self, runs: dict):
        """Each person's applied.json lists their own submissions only."""
        problems = []
        for rig in self.rigs:
            book = rig.ledger_mod.Ledger(rig.person.ledger_path)
            for flavor, run in runs[rig.who].items():
                sent = bool(run["submissions"])
                if sent != bool(book.has(run["url"])):
                    problems.append(f"{rig.name}'s ledger {'lacks' if sent else 'has'} "
                                    f"{flavor} ({run['status']})")
        self.record("S7", "ledgers", "FAIL" if problems else "PASS",
                    "\n".join(problems) or "each person's applied.json holds their "
                    "own submissions")

    # ------------------------------------------------------------ the end

    def check_cleanup(self):
        """No tabs left in either browser; then both browsers quit."""
        for rig in self.rigs:
            left = rig.devtools.pages()
            detail = (f"{len(left)} tab(s) still open: "
                      + ", ".join(t["url"] for t in left[:5]) if left else
                      "no tabs left open")
            if rig.stray:
                detail += f"; {len(rig.stray)} would not close after their scenario"
            detail += f"; AJAP closed {len(rig.closed_by_app)} job tab(s) itself"
            rig.record("cleanup", "tabs", "FAIL" if left or rig.stray else "PASS", detail)
            rig.devtools.close_matching("")
        unrouted = [c for c in self.closes if c[0] not in self.by_app]
        if unrouted or self.unknown_launches:
            self.record("cleanup", "browser calls", "FAIL",
                        f"tab calls for no person's browser: {unrouted[:5]}; "
                        f"launches on unknown profiles: {self.unknown_launches}")
        killed = self.quit_browsers()
        running = [r.name for r in self.rigs if self._browser_pids(r)]
        self.record("cleanup", "browsers", "FAIL" if running else "PASS",
                    f"still running: {running}" if running else
                    "both throwaway browsers quit" + (
                        f" ({', '.join(killed)} only after SIGKILL)" if killed else ""))

    def _browser_pids(self, rig) -> list:
        out = subprocess.run(["pgrep", "-f", f"user-data-dir={rig.person.browser_profile_dir}"],
                             capture_output=True, text=True)
        return out.stdout.split()

    def quit_browsers(self):
        for rig in self.rigs:
            subprocess.run(["pkill", "-f",
                            f"user-data-dir={rig.person.browser_profile_dir}"], check=False)
        deadline = time.time() + 15
        while any(self._browser_pids(r) for r in self.rigs) and time.time() < deadline:
            time.sleep(0.5)
        killed = []
        for rig in self.rigs:             # one that ignored SIGTERM
            for pid in self._browser_pids(rig):
                killed.append(rig.name)
                subprocess.run(["kill", "-9", pid], check=False)
        time.sleep(0.5 if killed else 0)
        return killed

    def shutdown(self, keep_open: bool):
        try:
            if self.crew is not None:
                self.crew.shutdown()
            if self.review is not None:
                self.review.stop()
        finally:
            self.ats.stop()
            if not keep_open:
                self.quit_browsers()
            for app in self.temp_apps:
                subprocess.run([self.people_mod.LSREGISTER, "-u", app], check=False,
                               capture_output=True)


def summary(results) -> int:
    width = max([40] + [len(r.flavor) + 2 for r in results])
    print("\n" + "=" * (width + 56))
    print(f"{'scenario':9}{'flavor':{width}}{'verdict':8}detail")
    print("-" * (width + 56))
    for r in results:
        first = r.detail.splitlines()[0] if r.detail else ""
        print(f"{r.scenario:9}{r.flavor:{width}}{r.verdict:8}{first[:60]}")
    counts = {}
    for r in results:
        counts[r.verdict] = counts.get(r.verdict, 0) + 1
    print("-" * (width + 56))
    print("  ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    return 1 if counts.get("FAIL") else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--flavors", default=",".join(ALL_FLAVORS))
    parser.add_argument("--scenarios", default=",".join(ALL_SCENARIOS))
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="bridge port for this run (not your app's)")
    parser.add_argument("--keep-open", action="store_true",
                        help="leave the test Chromium (and temp dir) in place")
    parser.add_argument("--ai-answers", "--local-ai", dest="local_ai",
                        action="store_true",
                        help="let Claude (claude -p, your Claude plan) answer "
                             "leftover questions")
    parser.add_argument("--cover-letter", default="stub",
                        choices=("stub", "off", "claude_api", "claude_code"),
                        help="stub: a canned letter instead of a model (default)")
    parser.add_argument("--devtools-port", type=int, default=0,
                        help="DevTools port for the test Chromium (default: a free "
                             "port; the harness closes its tabs through it)")
    parser.add_argument("--people", type=int, default=1, choices=(1, 2),
                        help="2: run S7 instead — two people in parallel on one "
                             f"queue (bridges :{S7_PORTS[0]} and :{S7_PORTS[1]})")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--debug", action="store_true",
                        help="log every bridge command to e2e.log")
    args = parser.parse_args()
    flavors = [f.strip() for f in args.flavors.split(",") if f.strip()]
    scenarios = [s.strip().upper() for s in args.scenarios.split(",") if s.strip()]
    unknown = set(flavors) - set(ALL_FLAVORS)
    if unknown:
        parser.error(f"unknown flavor(s): {sorted(unknown)}")
    if not os.path.exists("/Applications/Chromium.app"):
        parser.error("needs Chromium at /Applications/Chromium.app")

    tmp = tempfile.mkdtemp(prefix="ajap-e2e-")
    paths = isolate_people(tmp) if args.people == 2 else isolate(tmp, args.port)
    logging.basicConfig(filename=os.path.join(tmp, "e2e.log"),
                        level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    print(f"isolated run in {tmp}")

    harness = CrewHarness(args, paths) if args.people == 2 else Harness(args, paths)
    code = 2
    try:
        if args.people == 2:
            harness.run()
        else:
            harness.run(flavors, scenarios)
        harness.check_cleanup()
        code = summary(harness.results)
    except KeyboardInterrupt:
        print("\ninterrupted")
        summary(harness.results)
    finally:
        harness.shutdown(args.keep_open)
        if code == 0 and not args.keep_open:
            time.sleep(1)
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"kept {tmp} (log: {os.path.join(tmp, 'e2e.log')})")
    sys.exit(code)


if __name__ == "__main__":
    main()
