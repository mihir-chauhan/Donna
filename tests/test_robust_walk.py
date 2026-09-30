"""Getting to the real form on any site, and saying why when it can't.

From Sam's runs on 2026-09-30:
  - LabBoard (Medivo → SmartRecruiters one-click apply): the form is built of
    web components, so the extension saw no fields and the walk stopped;
  - Sonor (iCIMS): the form lives in an iframe, and the sign-in page the tab
    moved to (login.icims.eu) was refused as "not this job";
  - BirchTech (Workday): the sign-up page's honeypot ("for robots only") was
    filled with her website, so the account was quietly refused;
  - a note on a stuck job came back "locked";
  - a job that stopped before filling anything texted no packet.
These cover the fixes and the new fallback: the pilot (a screenshot with the
page's controls numbered, pilot.py), stuck detection and other strategies,
the step trail, and plain-English reasons.
"""
import base64
import json
import os
import re
import subprocess

import pytest

from ajap import claudecode, notify, packet, pilot, trail, webreview
from ajap.bridge import BridgeState
from ajap.config import AppConfig
from ajap.deterministic import HINT_KEY, AutofillAgent

from .test_deterministic import _listing

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# A 1x1 JPEG, enough for the image plumbing.
JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////"
    "////////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBAB"
    "AAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA=")


def _js(name="content.js"):
    with open(os.path.join(ROOT, "extension", name), encoding="utf-8") as fh:
        return fh.read()


def _page(url, controls, field_count=0, **kw):
    return dict({"url": url, "title": "t", "field_count": field_count,
                 "unfilled_required": 0, "errors": [],
                 "controls": [c if isinstance(c, dict) else {"label": c}
                              for c in controls]}, **kw)


def _marks(url, labels):
    return {"url": url, "title": "t",
            "marks": [{"i": i, "tag": "button", "label": label, "in_view": True}
                      for i, label in enumerate(labels)],
            "viewport": [1280, 900], "scroll": [0, 0], "page_height": 900}


class Site:
    """A scripted browser that also answers the pilot's commands."""

    def __init__(self, pages, routes, marks=None, text="posting"):
        self.pages = pages          # url -> page_state
        self.routes = routes        # (url, label or url) -> next url
        self.url = next(iter(pages))
        self.marks = marks or {}    # url -> [labels]
        self.text = text
        self.log = []
        self.hits = {"job": 1}
        self.silent = 0             # page_state answers None this many times
        self.released = 0

    def run_command(self, name, payload=None, timeout=30.0):
        payload = payload or {}
        self.log.append((name, dict(payload)))
        if name == "page_state":
            if self.silent:
                self.silent -= 1
                return None
            return dict(self.pages[self.url])
        if name == "page_text":
            return {"url": self.url, "text": self.text, "links": []}
        if name == "autofill_now":
            return {"filled": [{"label": "Email", "value": "a@b.c", "index": 0}],
                    "unfilled": []}
        if name == "read_form":
            return {"fields": []}
        if name == "marks":
            return _marks(self.url, self.marks.get(self.url, []))
        if name == "screenshot":
            return {"image": "data:image/jpeg;base64,"
                             + base64.b64encode(JPEG).decode()}
        if name == "unmark":
            return {"cleared": True}
        if name in ("click_control", "click_mark"):
            label = payload.get("label")
            nxt = self.routes.get((self.url, label))
            if nxt is None:
                return {"clicked": True}          # a dead click
            self.url = nxt
            return {"clicked": True}
        if name == "navigate":
            if payload["url"] not in self.pages:
                return {"clicked": False, "why": "unknown page"}
            self.url = payload["url"]
            return {"clicked": True}
        return {}

    def release_owner(self):
        self.released += 1

    def wait_for_report(self, timeout):
        return None

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass


def _cfg(**kw):
    base = dict(enable_autofill_bridge=False, walk_pages=True,
                page_load_secs=0, autofill_wait_secs=1, page_arrive_secs=1, auth_result_secs=1,
                use_local_ai=False, cover_letter_engine="off")
    base.update(kw)
    return AppConfig(**base)


def _pilot_says(monkeypatch, replies, seen=None):
    """Every Pilot gets a runner that plays `replies` in order."""
    real = pilot.Pilot.__init__
    queue = list(replies)

    def runner(prompt, system, image):
        if seen is not None:
            seen.append({"prompt": prompt, "image": image})
        return json.dumps(queue.pop(0)) if queue else '{"action": "stop"}'

    def init(self, cfg, listing, hint="", runner=runner):
        real(self, cfg, listing, hint=hint, runner=runner)
    monkeypatch.setattr(pilot.Pilot, "__init__", init)


def _walk(store, site, monkeypatch, **cfg):
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    agent = AutofillAgent(store, _cfg(**cfg), site)
    return agent, agent.apply(_listing())


START = "https://careers.acme.com/job/1"
FORM = _page("https://jobs.smartrecruiters.com/acme/1/apply", ["Submit application"],
             field_count=5)


# ------------------------------------------------------------- the pilot


def test_the_pilot_finds_the_way_when_rules_and_navigator_cannot(store, monkeypatch):
    """An Apply the rules can't see (it's a picture, or a web component):
    Claude looks at the screenshot and picks the numbered control."""
    site = Site({START: _page(START, ["Menu", "Careers home"]),
                 FORM["url"]: FORM},
                {(START, "I want this job"): FORM["url"]},
                marks={START: ["Menu", "Careers home", "I want this job"]})
    seen = []
    _pilot_says(monkeypatch, [{"action": "click", "mark": 2,
                               "why": "the job's apply button"}], seen)
    agent, result = _walk(store, site, monkeypatch)
    assert result.at_submit and result.status in ("prepared", "needs_review")
    assert ("click_mark", {"i": 2, "label": "I want this job"}) in site.log
    assert seen and seen[0]["image"] == JPEG            # it saw the page
    assert "2: button 'I want this job'" in seen[0]["prompt"]
    # The numbers are drawn only for the picture, then removed.
    names = [n for n, _ in site.log]
    at = names.index("marks")
    assert names[at + 1:at + 3] == ["screenshot", "unmark"]


def test_the_pilot_can_never_click_a_submit(store, monkeypatch):
    site = Site({START: _page(START, ["Menu"])}, {},
                marks={START: ["Menu", "Submit application"]})
    _pilot_says(monkeypatch, [{"action": "click", "mark": 1}])
    _, result = _walk(store, site, monkeypatch)
    assert not any(n == "click_mark" for n, _ in site.log)
    assert result.status == "needs_review"


def test_pilot_validation():
    view = _marks(START, ["Apply", "Submit", "Search jobs", "I agree"])
    view["marks"][2].update(tag="input", type="search")
    view["marks"].append({"i": 4, "tag": "a", "label": "Job 1",
                          "href": "https://acme.com/j/1"})
    state = {"field_count": 0}
    v = pilot.validate
    assert v({"action": "click", "mark": 0}, state, view, {}) == ("mark", 0, "Apply", "")
    assert v({"action": "click", "mark": 1}, state, view, {}) is None
    assert v({"action": "click", "mark": 9}, state, view, {}) is None
    # On a page with a form, "I agree" is never pressed for you.
    assert v({"action": "click", "mark": 3}, {"field_count": 4}, view, {}) is None
    assert v({"action": "type", "mark": 2, "text": "Cloud intern"}, state, view,
             {})[:4] == ("type", 2, "Search jobs", "Cloud intern")
    assert v({"action": "type", "mark": 0, "text": "x"}, state, view, {}) is None
    assert v({"action": "open", "url": "https://acme.com/j/1"}, state, view,
             {})[:2] == ("open", "https://acme.com/j/1")
    assert v({"action": "open", "url": "https://evil.example/"}, state, view,
             {}) is None
    tried = (("scroll", ""),) * 3
    assert v({"action": "scroll"}, state, view, {}, tried) is None
    assert v({"action": "scroll"}, state, view, {}, tried[:2])[0] == "scroll"


def test_a_closed_posting_is_skipped_only_on_the_pages_own_words(store, monkeypatch):
    site = Site({START: _page(START, ["Back to search"])}, {},
                marks={START: ["Back to search"]},
                text="Sorry, this position has been filled and is no longer "
                     "accepting applications.")
    _pilot_says(monkeypatch, [{"action": "stop", "reason": "closed",
                               "evidence": "no longer accepting applications"}])
    _, result = _walk(store, site, monkeypatch)
    assert result.status == "skipped"
    assert "no longer accepting applications" in result.reason

    # Evidence that isn't on the page: not believed, the job waits for you.
    site = Site({START: _page(START, ["Back to search"])}, {},
                marks={START: ["Back to search"]}, text="Apply below!")
    _pilot_says(monkeypatch, [{"action": "stop", "reason": "closed",
                               "evidence": "this job has expired"}])
    _, result = _walk(store, site, monkeypatch)
    assert result.status == "needs_review"


def test_a_form_the_extension_cannot_read_is_reloaded_then_explained(store, monkeypatch):
    site = Site({START: _page(START, ["Apply With Indeed", "Cookie Settings"])}, {},
                marks={START: ["Apply With Indeed", "Cookie Settings"]})
    _pilot_says(monkeypatch, [{"action": "stop", "reason": "form",
                               "why": "name and email fields are visible"}] * 3)
    _, result = _walk(store, site, monkeypatch)
    assert ("navigate", {"url": START}) in site.log          # reloaded once
    assert result.status == "needs_review"
    assert "can't read" in result.reason and "careers.acme.com" in result.reason


def test_the_pilot_sees_your_hint(store, monkeypatch):
    store.upsert_listing(_listing(), "queued")
    store.meta_set(HINT_KEY + _listing()["id"], "You have to click apply")
    site = Site({START: _page(START, ["Menu"])}, {}, marks={START: ["Menu"]})
    seen = []
    _pilot_says(monkeypatch, [{"action": "stop", "reason": "other"}], seen)
    _walk(store, site, monkeypatch)
    assert "The applicant's own instruction: You have to click apply" in seen[0]["prompt"]


# ------------------------------------------------- stuck, and the ways out


def test_a_bot_wall_is_reported_not_mistaken_for_the_last_page(store, monkeypatch):
    site = Site({START: _page(START, ["Submit feedback."], bot_wall=True,
                              submit_label="Submit feedback.")}, {})
    _, result = _walk(store, site, monkeypatch)
    assert result.status == "needs_review" and not result.at_submit
    assert "bot check" in result.reason
    items = store.review_items(_listing()["id"])
    assert any(i["kind"] == "captcha" for i in items)


def test_a_submit_with_no_form_filled_is_not_the_end(store, monkeypatch):
    """An error page's "Submit feedback" is not the application's Submit."""
    site = Site({START: _page(START, ["Submit feedback"],
                              submit_label="Submit feedback")}, {})
    _, result = _walk(store, site, monkeypatch)
    assert not result.at_submit and result.status == "needs_review"


def test_going_round_in_circles_is_caught(store, monkeypatch):
    a, b = START, "https://careers.acme.com/job/1/details"
    site = Site({a: _page(a, ["Apply"]), b: _page(b, ["Apply now"])},
                {(a, "Apply"): b, (b, "Apply now"): a},
                marks={a: ["Apply"], b: ["Apply now"]})
    # The pilot keeps choosing the only thing there.
    _pilot_says(monkeypatch, [{"action": "click", "mark": 0}] * 20)
    _, result = _walk(store, site, monkeypatch)
    assert result.status == "needs_review"
    assert "circles" in result.reason or "tried" in result.reason
    assert len([n for n, _ in site.log if n in ("click_control", "click_mark")]) < 12


def test_a_page_that_stops_answering_is_waited_for_and_reopened(store, monkeypatch):
    site = Site({START: _page(START, ["Apply"]), FORM["url"]: FORM},
                {(START, "Apply"): FORM["url"]})
    reopened = []
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    agent = AutofillAgent(store, _cfg(), site)
    agent.reopen = lambda url: reopened.append(url)
    real = site.run_command
    state = {"clicked": False}

    def run(name, payload=None, timeout=30.0):
        if name == "click_control":
            state["clicked"] = True
            site.silent = 10 ** 6           # the new page never answers...
        if name == "page_state" and reopened and site.silent:
            site.silent = 0                 # ...until the posting is reopened
        return real(name, payload, timeout)
    site.run_command = run
    result = agent.apply(_listing())
    assert site.released >= 1               # any page of the job may claim it
    assert reopened == [_listing()["url"]]
    assert result.at_submit


def test_a_page_that_never_comes_back_says_so_in_words(store, monkeypatch):
    site = Site({START: _page(START, ["Apply"])}, {(START, "Apply"): START})
    real = site.run_command

    def run(name, payload=None, timeout=30.0):
        if name == "click_control":
            site.silent = 10 ** 6
        return real(name, payload, timeout)
    site.run_command = run
    _, result = _walk(store, site, monkeypatch)
    assert result.status == "needs_review"
    assert "stopped answering" in result.reason
    assert "sign-in page" in result.reason


def test_a_failed_click_tries_another_way_instead_of_stopping(store, monkeypatch):
    site = Site({START: _page(START, ["Apply"]), FORM["url"]: FORM},
                {(START, "Go to application"): FORM["url"]},
                marks={START: ["Apply", "Go to application"]})
    real = site.run_command

    def run(name, payload=None, timeout=30.0):
        if name == "click_control":
            return {"clicked": False, "why": "no visible control with that label"}
        return real(name, payload, timeout)
    site.run_command = run
    _pilot_says(monkeypatch, [{"action": "click", "mark": 1}])
    _, result = _walk(store, site, monkeypatch)
    assert result.at_submit


def test_stuck_reasons_are_plain_words(store, monkeypatch):
    site = Site({START: _page(START, ["Apply With Indeed", "Cookie Settings"])}, {})
    _, result = _walk(store, site, monkeypatch)
    assert result.reason.startswith("Couldn't find the application form")
    assert "careers.acme.com" in result.reason
    assert "'Apply With Indeed'" in result.reason


# ------------------------------------------------------------- the trail


def test_every_step_is_in_the_trail_with_pictures(store, monkeypatch):
    site = Site({START: _page(START, ["Apply"]), FORM["url"]: FORM},
                {(START, "Apply"): FORM["url"]})
    _walk(store, site, monkeypatch)
    steps = trail.load(_listing()["id"])
    actions = [s["action"] for s in steps]
    assert actions[0] == "opened the posting"
    assert any("click 'Apply'" in a for a in actions)
    assert any("stop 'Submit application'" in a for a in actions)
    assert trail.last_shot(_listing()["id"]).endswith(".jpg")


def test_a_stuck_job_with_no_fields_still_gets_its_packet(store, monkeypatch):
    """LabBoard stopped before filling anything: no application row, and the
    packet builder gave up, so nothing was texted."""
    site = Site({START: _page(START, ["Cookie Settings"])}, {})
    _walk(store, site, monkeypatch)
    lid = _listing()["id"]
    store.set_status(lid, "needs_review", reason="Couldn't find the form")
    assert store.application(lid) is None
    model = packet.build(AppConfig(), store, lid)
    assert model is not None
    assert model["trail"] and model["shot"].endswith(".jpg")
    pdf = packet.render(model)
    assert b"What AJAP did" in pdf.replace(b"\\", b"") or b"What AJAP did" in pdf
    assert b"/Subtype /Image" in pdf and b"/DCTDecode" in pdf


def test_jpeg_size():
    assert packet._jpeg_size(JPEG) == (1, 1)
    assert packet._jpeg_size(b"not a jpeg") is None


def test_the_controller_texts_the_packet_for_every_stuck_job(store, monkeypatch):
    from ajap import controller as ctl_mod
    sent = []
    monkeypatch.setattr(ctl_mod.packet, "deliver",
                        lambda cfg, st, lid, force=False: sent.append(lid) or True)
    ctl = ctl_mod.Controller.__new__(ctl_mod.Controller)
    ctl.cfg = AppConfig()
    ctl.on_event = lambda e: None
    ctl._name_auth_steps = lambda *a: None
    ctl._chime = lambda: None
    ctl._halted = lambda: False
    store.upsert_listing(_listing(), "queued")
    from ajap.agent import AgentResult
    ctl._settle(store, _listing(), AgentResult("needs_review", "stuck"), None)
    ctl._settle(store, _listing(), AgentResult("failed", "broke"), None)
    assert sent == [_listing()["id"]] * 2


# ------------------------------------------------- a note on a stuck job


def test_a_note_on_a_stuck_job_redoes_it_instead_of_locked(store):
    lid = _listing()["id"]
    store.upsert_listing(_listing(), "queued")
    store.set_status(lid, "needs_review", reason="Walk stopped")
    app = store.save_application(lid)
    fields = webreview.untouched_form(app)
    fields.update(action=["changes"], note=["You have to click apply"])
    assert webreview.apply_action(AppConfig(), store, app, fields) == "redo"
    assert store.get_listing(lid)["status"] == "queued"
    assert store.meta_get(HINT_KEY + lid) == "You have to click apply"
    # Without a note there is nothing to go on.
    store.set_status(lid, "needs_review")
    fields["note"] = [""]
    assert webreview.apply_action(AppConfig(), store,
                                  store.application(lid), fields) == "need_note"


def test_approved_and_submitted_jobs_stay_locked(store):
    lid = _listing()["id"]
    store.upsert_listing(_listing(), "queued")
    app = store.save_application(lid, review_state="approved")
    fields = webreview.untouched_form(app)
    fields.update(action=["changes"], note=["again"])
    assert webreview.apply_action(AppConfig(), store, app, fields) == "locked"


# ------------------------------------------------------------ the bridge


def test_a_frame_that_drives_the_job_makes_its_tab_the_jobs_tab():
    """iCIMS: the form is a frame; after Next the whole tab goes to
    login.icims.eu, which must be recognised as the job's page."""
    s = BridgeState()
    s.url = "https://careersus-sonor.icims.com/jobs/5123/job"
    assert s.claim("frame", tab=7, frame=3, url=s.url)
    assert s.job_tab == 7
    # The Next click released the owner; the sign-in page in tab 7 follows.
    s.owner = ""
    assert s.follows(7, 0, -1)
    assert s.claim("login", tab=7, frame=0, url="https://login.icims.eu/u/login")


def test_the_page_around_a_live_frame_does_not_take_the_job():
    s = BridgeState()
    s.url = "https://careersus-sonor.icims.com/jobs/5123/job"
    assert s.claim("frame", tab=7, frame=3, url=s.url)
    assert not s.claim("outer", tab=7, frame=0, url=s.url)
    assert s.owner == "frame"
    # ...until the frame has been silent too long (its page is gone).
    s.owner_seen -= 60
    assert s.claim("outer", tab=7, frame=0, url="https://login.icims.eu/u")


def test_release_owner_lets_another_page_claim():
    s = BridgeState()
    s.url = "https://acme.com/job/1"
    assert s.claim("a", tab=1, frame=0, url=s.url)
    assert not s.claim("b", tab=2, frame=0, url=s.url)
    s.release_owner()
    assert s.claim("b", tab=2, frame=0, url=s.url)


# ------------------------------------------------------------- extension


def test_the_extension_reads_inside_shadow_roots():
    src = _js()
    collect = src[src.index("function collect()"):src.index("function collectControls")]
    # (and Workday's "Select One" listbox buttons, in the same query so the
    # fields stay in page order)
    assert 'deepAll("input, select, textarea, [role=combobox], " + LISTBOX_BUTTON_SEL)' \
        in collect
    assert "document.querySelectorAll(" not in collect
    # Every page query goes through deepAll (the helper itself, and the
    # <main> lookup for the posting text, are the only direct ones).
    direct = re.findall(r"document\.querySelector(?:All)?\(", src)
    assert len(direct) <= 3, direct
    assert "function hostOf(el)" in src and "function closestDeep(el, sel)" in src


def test_workdays_honeypot_is_recognised():
    src = _js()
    honey = re.search(r"const HONEYPOT_RE = /(.+)/i;", src).group(1)
    rx = re.compile(honey.replace("\\u2019", "’"), re.I)
    assert rx.search("Enter website. This input is for robots only, do not "
                     "enter if you're human.")
    assert rx.search("beecatcher")
    assert not rx.search("Website") and not rx.search("Personal website")
    body = src[src.index("function isHoneypot"):src.index("function styledBoxShown")]
    assert "box.height <= 2 || (box.width <= 2 && !isTypeahead(el))" in body


def test_bot_walls_and_feedback_links():
    src = _js()
    wall = re.search(r"const BOT_WALL_RE = /(.+)/i;", src).group(1)
    rx = re.compile(wall.replace("\\u2019", "’"), re.I)
    for text in ("Access is temporarily restricted", "We detected unusual activity",
                 "Press & Hold to confirm you are a human",
                 "Verify you are human by completing the action below."):
        assert rx.search(text), text
    assert "bot_wall: botWall()," in src
    submit = src[src.index("function submitLabel"):]
    assert "feedback" in submit[:submit.index("}")]


def test_clicks_land_where_a_person_would_click():
    src = _js()
    assert "function pointClick(el)" in src
    click = src[src.index("function clickControl"):src.index("function navigateTo")]
    assert "pointClick(el)" in click
    login = src[src.index("function fillLogin"):src.index("function submitApplication")]
    assert "pointClick(button)" in login


def test_pilot_commands_refuse_submits_in_the_page_too():
    src = _js()
    body = src[src.index("function clickMark"):src.index("function typeMark")]
    assert "JS_STOP_RE.test(label)" in body
    for name in ("marks", "click_mark", "type_mark", "scroll", "screenshot", "unmark"):
        assert f'cmd.name === "{name}"' in src
    bg = _js("background.js")
    assert "captureVisibleTab" in bg
    manifest = json.loads(_js("manifest.json"))
    assert "<all_urls>" in manifest["host_permissions"]
    assert re.search(r'EXT_VERSION = "%s"' % re.escape(manifest["version"]), src)


# --------------------------------------------------------------- vision


def test_run_vision_sends_the_picture_as_stream_json(monkeypatch):
    calls = {}
    monkeypatch.setattr(claudecode, "available", lambda: True)

    def fake_run(command, input=None, **kw):
        calls["command"], calls["input"] = command, input
        out = "\n".join([json.dumps({"type": "system"}),
                         json.dumps({"type": "result", "result": '{"action": "scroll"}'})])
        return subprocess.CompletedProcess(command, 0, out, "")
    monkeypatch.setattr(claudecode.subprocess, "run", fake_run)
    reply = claudecode.run_vision("where next?", "sys", JPEG, model="sonnet")
    assert reply == '{"action": "scroll"}'
    assert "--input-format" in calls["command"] and "stream-json" in calls["command"]
    assert calls["command"][calls["command"].index("--tools") + 1] == ""
    message = json.loads(calls["input"])
    content = message["message"]["content"]
    assert content[0]["type"] == "image"
    assert base64.b64decode(content[0]["source"]["data"]) == JPEG
    assert content[1] == {"type": "text", "text": "where next?"}


def test_decode_image():
    url = "data:image/jpeg;base64," + base64.b64encode(JPEG * 3).decode()
    assert pilot.decode_image(url) == JPEG * 3
    assert pilot.decode_image(None) is None and pilot.decode_image("xx") is None


# ------------------------------------------------------------ accounts


class _Portal:
    """Pages in order; fill_login moves on; page_text says what the site said."""

    URL = "https://birchtech.wd5.myworkdayjobs.com/en-US/BirchTech/job/R7031/apply"

    def __init__(self, pages, texts=None, moves=None):
        self.pages = list(pages)
        self.texts = list(texts or [])
        self.moves = moves or (lambda mode, n: True)
        self.logins = []
        self.hits = {"job": 1}

    def run_command(self, name, payload=None, timeout=30.0):
        page = self.pages[0] if self.pages else None
        if name == "page_state":
            return dict(page, url=self.URL) if page else None
        if name == "fill_login":
            self.logins.append(payload["mode"])
            if self.moves(payload["mode"], len(self.logins)):
                self.pages.pop(0)
                if self.texts:
                    self.texts.pop(0)
            return {"clicked": "Create Account" if payload["mode"] == "signup"
                    else "Sign In"}
        if name == "page_text":
            return {"text": self.texts[0] if self.texts else ""}
        return {}

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass

    def wait_for_report(self, timeout):
        return None


def _signup_page():
    return {"auth": "signup", "controls": [{"label": "Create Account"}],
            "field_count": 4, "errors": []}


def _run_portal(store, monkeypatch, portal):
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    listing = _listing(url=_Portal.URL)
    store.upsert_listing(listing, "queued")
    return AutofillAgent(store, _cfg(), portal).apply(listing)


def test_a_signup_that_emails_a_verify_link_asks_you_to_tap_it(store, monkeypatch):
    done = {"auth": None, "controls": [{"label": "Sign In"}], "field_count": 0,
            "errors": []}
    portal = _Portal([_signup_page(), done],
                     texts=["", "We sent you an email. Please verify your "
                                "account using the link in the email."])
    result = _run_portal(store, monkeypatch, portal)
    assert result.status == "needs_review"
    assert "tap the link" in result.reason and "verify" in result.reason
    creds = store.all_credentials()
    assert creds and creds[0]["status"] == "unverified"   # never marked failed


def test_an_account_that_already_exists_signs_in_instead(store, monkeypatch):
    stuck = dict(_signup_page(), errors=["An account with this email already exists."])
    login = {"auth": "login", "controls": [{"label": "Sign In"}], "field_count": 2,
             "errors": []}
    form = {"controls": [{"label": "Submit"}], "field_count": 0,
            "submit_label": "Submit", "errors": []}
    # The sign-up is refused: the same form comes back with the error. The
    # switch to sign-in, and the sign-in, move on.
    portal = _Portal([_signup_page(), stuck, login, form])
    result = _run_portal(store, monkeypatch, portal)
    assert portal.logins[:2] == ["signup", "login"]
    creds = store.all_credentials()
    assert creds[0]["status"] in ("exists", "signed_in")


def test_a_results_pager_is_not_a_way_to_the_form():
    from ajap import flow
    page = _page("https://acme.wd5.myworkdayjobs.com/Acme",
                 ["Search", "1", "2", "3", "next"])
    assert flow.decide(page).intent == flow.NOTHING
    # A lone Next on a pre-form page still advances.
    assert flow.decide(_page("https://acme.com/start", ["Next"])).intent == flow.CLICK
