"""Getting from a posting to its application form, whatever is in the way.

What went wrong on real postings (2026-09-30): a LinkedIn posting was never
tried at all ("apply manually — no fillable link found"); Workday's "Start Your
Application" dialog made the walk press the Apply behind it again; a hidden
tab's fill ran past the 45 s the engine waited, and a packet went out with
nothing but a cover letter. These cover the fixes: dialog-aware rules, more
ways in, the navigator for pages no rule understands, ATS iframes, following
the job's tab across sites and into new tabs, the slow fill, and recording
everything the page shows.
"""
import os
import re

from ajap import flow, navigator, notify, webresolve
from ajap.bridge import BridgeState
from ajap.config import AppConfig
from ajap.deterministic import AutofillAgent

from .test_deterministic import _listing

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _js(name="content.js"):
    with open(os.path.join(ROOT, "extension", name), encoding="utf-8") as fh:
        return fh.read()


def _page(url, controls, field_count=0, **kw):
    return dict({"url": url, "field_count": field_count, "unfilled_required": 0,
                 "errors": [],
                 "controls": [c if isinstance(c, dict) else {"label": c}
                              for c in controls]}, **kw)


# ------------------------------------------------------------------ flow


def test_a_dialog_over_the_posting_is_answered_not_the_apply_behind_it():
    page = _page("https://x.wd5.myworkdayjobs.com/job/1", [
        {"label": "Apply"},
        {"label": "Autofill with Resume", "dialog": True},
        {"label": "Apply Manually", "dialog": True},
        {"label": "Use My Last Application", "dialog": True}])
    decision = flow.decide(page)
    assert decision == flow.Decision(flow.CLICK, "Apply Manually")


def test_a_cookie_dialog_does_not_hide_the_apply_button():
    page = _page("https://acme.com/job/1", [
        {"label": "Accept Cookies", "dialog": True},
        {"label": "Decline", "dialog": True},
        {"label": "Apply"}])
    assert flow.decide(page) == flow.Decision(flow.CLICK, "Apply")


def test_more_ways_into_an_application():
    for label in ("Register your interest", "Register interest", "Easy Apply",
                  "Apply on company website", "Apply Manually",
                  "Start your application", "Apply for this position",
                  "Continue to application", "Express interest"):
        assert flow.classify(label) == "open", label
        assert flow.decide(_page("https://a.com/1", [label])).label == label


def test_several_ways_in_pick_the_plain_form():
    assert flow.preferred_open(["Autofill with Resume", "Apply Manually",
                                "Apply"]) == "Apply Manually"
    assert flow.preferred_open(["Easy Apply", "Apply"]) == "Apply"
    # Two that say the same thing: the first on the page.
    assert flow.preferred_open(["Apply here", "Apply online"]) == "Apply here"
    assert flow.best_opens(["Apply here", "Apply online"]) == ["Apply here", "Apply online"]
    decision = flow.decide(_page("https://a.com/1", ["Apply now", "Register interest"]))
    assert decision.intent == flow.CLICK and decision.label == "Apply now"


def test_review_steps_forward_but_never_submits():
    assert flow.classify("Review") == "next"
    assert flow.classify("Review your application") == "next"
    assert flow.classify("Submit application") == "stop"


def test_the_navigator_gate():
    # never a submit, anywhere
    assert not flow.is_safe_nav_click("Submit", 0)
    assert not flow.is_safe_nav_click("Send application", 0)
    # no form: opening an application is the point
    assert flow.is_safe_nav_click("Apply", 0)
    assert flow.is_safe_nav_click("View open roles", 0)
    # a form on the page: nothing that sends or agrees
    assert not flow.is_safe_nav_click("Apply", 5)
    assert not flow.is_safe_nav_click("Send", 5)
    assert not flow.is_safe_nav_click("Confirm", 5)
    assert flow.is_safe_nav_click("Next", 5)
    assert flow.is_safe_nav_click("Accept cookies", 5)


# ------------------------------------------------------------- navigator


STATE = _page("https://careers.acme.com/job/1", [
    "View openings", "Submit resume", {"label": "Apply", "href": "https://acme.icims.com/jobs/1/apply"}],
    title="Intern")
PAGE = {"links": [{"text": "Apply on iCIMS", "href": "https://acme.icims.com/jobs/1/apply"}],
        "text": "An internship"}


def test_navigator_steps_are_only_ones_the_page_offers():
    assert navigator.validate({"action": "click", "label": "view openings"},
                              STATE, PAGE) == ("click", "View openings", "")
    assert navigator.validate({"action": "click", "label": "Careers"},
                              STATE, PAGE) is None
    assert navigator.validate({"action": "open",
                               "url": "https://acme.icims.com/jobs/1/apply"},
                              STATE, PAGE)[0] == "open"
    assert navigator.validate({"action": "open", "url": "https://evil.example/"},
                              STATE, PAGE) is None
    assert navigator.validate({"action": "stop", "why": "form"}, STATE, PAGE) is None


def test_navigator_never_presses_a_submit():
    assert navigator.validate({"action": "click", "label": "Submit resume"},
                              STATE, PAGE) is None


def test_navigator_does_not_repeat_what_failed():
    tried = (("click", "View openings"),)
    assert navigator.validate({"action": "click", "label": "View openings"},
                              STATE, PAGE, tried) is None


def test_navigator_parses_a_reply_with_chatter_around_it():
    assert navigator.parse('Sure.\n{"action": "click", "label": "Apply"}\n') == {
        "action": "click", "label": "Apply"}
    assert navigator.parse("no json") is None


def test_navigator_prompt_carries_the_page():
    prompt = navigator.build_prompt({"title": "SWE Intern", "company": "Acme",
                                     "url": "https://linkedin.com/jobs/view/1"},
                                    dict(STATE, dialog=True), PAGE,
                                    (("click", "Apply"),), "the last step did "
                                    "not change the page")
    for part in ("SWE Intern at Acme", "View openings", "Apply on iCIMS",
                 "did not change", "dialog", "Already tried"):
        assert part in prompt


def test_navigator_is_capped_and_can_be_switched_off():
    replies = []

    def runner(prompt, system):
        replies.append(prompt)
        return '{"action": "click", "label": "View openings"}'

    nav = navigator.Navigator(AppConfig(navigator_max_steps=1), {}, runner=runner)
    assert nav.next_step(STATE, PAGE)[1] == "View openings"
    assert nav.next_step(STATE, PAGE) is None           # cap reached
    off = navigator.Navigator(AppConfig(use_navigator=False), {}, runner=runner)
    assert off.next_step(STATE, PAGE) is None
    assert len(replies) == 1


# ------------------------------------------------------------------- walk


class Site:
    """A scripted browser: page_state per URL, clicks and navigations move it."""

    def __init__(self, pages, routes, form=None, slow_fills=0):
        self.pages = pages          # url -> page_state
        self.routes = routes        # (url, label or url) -> next url
        self.url = next(iter(pages))
        self.clicks, self.opened = [], []
        self.form = form or []
        self.slow_fills = slow_fills
        self.autofills = 0
        self.hits = {"job": 1}

    def run_command(self, name, payload=None, timeout=30.0):
        payload = payload or {}
        if name == "page_state":
            return dict(self.pages[self.url])
        if name == "page_text":
            return {"url": self.url, "text": "posting", "links": [
                {"text": "Apply", "href": u} for (at, u) in self.routes
                if at == self.url and u.startswith("http")]}
        if name == "autofill_now":
            self.autofills += 1
            if self.slow_fills:
                self.slow_fills -= 1
                return None                     # ran past the timeout
            return {"filled": [{"label": "Email", "value": "a@b.c", "index": 0}],
                    "unfilled": []}
        if name == "read_form":
            return {"fields": self.form}
        if name == "click_control":
            self.clicks.append(payload["label"])
            self.url = self.routes.get((self.url, payload["label"]), self.url)
            return {"clicked": True}
        if name == "navigate":
            self.opened.append(payload["url"])
            if payload["url"] not in self.pages:
                return {"clicked": False, "why": "not a page of this site"}
            self.url = payload["url"]
            return {"clicked": True}
        return {}

    def wait_for_report(self, timeout):
        return None

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass


def _walk(store, site, monkeypatch, runner=None, **cfg):
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    if runner is not None:
        real = navigator.Navigator.__init__

        def init(self, c, listing, runner_=None):
            real(self, c, listing, runner=runner)
        monkeypatch.setattr(navigator.Navigator, "__init__", init)
    store.upsert_listing(_listing(), "queued")
    config = AppConfig(enable_autofill_bridge=False, walk_pages=True,
                       page_load_secs=0, autofill_wait_secs=1,
                       page_arrive_secs=1, use_local_ai=False, **cfg)
    return AutofillAgent(store, config, site).apply(_listing())


FORM = _page("https://acme.wd5.myworkdayjobs.com/apply", ["Submit"], field_count=3)


def test_the_navigator_finds_the_way_when_no_rule_does(store, monkeypatch):
    site = Site({"https://acme.com/careers/1": _page("https://acme.com/careers/1",
                                                      ["View all jobs", "Start here"]),
                 FORM["url"]: FORM},
                {("https://acme.com/careers/1", "Start here"): FORM["url"]})
    asked = []

    def runner(prompt, system):
        asked.append(prompt)
        return '{"action": "click", "label": "Start here"}'

    result = _walk(store, site, monkeypatch, runner=runner)
    assert site.clicks == ["Start here"]
    assert result.status == "prepared" and result.at_submit
    assert len(asked) == 1


def test_a_click_that_goes_nowhere_asks_the_navigator_before_giving_up(
        store, monkeypatch):
    posting = _page("https://acme.com/job/1", ["Apply", "Apply via ATS"])
    site = Site({posting["url"]: posting, FORM["url"]: FORM},
                {("https://acme.com/job/1", "Apply via ATS"): FORM["url"]})

    def runner(prompt, system):
        return '{"action": "click", "label": "Apply via ATS"}'

    result = _walk(store, site, monkeypatch, runner=runner)
    assert site.clicks == ["Apply", "Apply via ATS"]
    assert result.status == "prepared"


def test_without_a_navigator_a_dead_click_still_parks(store, monkeypatch):
    posting = _page("https://acme.com/job/1", ["Apply"])
    site = Site({posting["url"]: posting}, {})
    result = _walk(store, site, monkeypatch)
    assert result.status == "needs_review"
    assert "did not change" in result.reason
    assert site.clicks == ["Apply"]


def test_an_ats_form_in_an_iframe_is_opened_in_the_tab(store, monkeypatch):
    frame = "https://boards.greenhouse.io/embed/job_app?for=acme&token=1"
    careers = _page("https://acme.com/careers/1", ["Share"], frames=[frame])
    form = _page(frame, ["Submit Application"], field_count=8)
    site = Site({careers["url"]: careers, frame: form}, {})
    result = _walk(store, site, monkeypatch)
    assert site.opened == [frame]
    assert result.status == "prepared" and result.at_submit


def test_a_fill_that_runs_past_the_timeout_is_asked_again(store, monkeypatch):
    """The Globex packet: the fill finished after the engine had given up,
    and the recap recorded nothing. Now it asks again and gets the report."""
    site = Site({FORM["url"]: FORM}, {}, slow_fills=1)
    result = _walk(store, site, monkeypatch, autofill_command_secs=1)
    assert site.autofills == 2
    assert [a["label"] for a in result.answers] == ["Email"]


def test_every_value_the_page_shows_is_in_the_recap(store, monkeypatch):
    site = Site({FORM["url"]: FORM}, {}, form=[
        {"idx": 0, "label": "Email", "type": "email", "value": "a@b.c"},
        {"idx": 1, "label": "Country", "type": "select-one",
         "value": "United States"},
        {"idx": 2, "label": "Password", "type": "password", "value": "x"},
        {"idx": 3, "label": "Notes", "type": "textarea", "value": ""}])
    result = _walk(store, site, monkeypatch)
    by_label = {a["label"]: a for a in result.answers}
    assert set(by_label) == {"Email", "Country"}
    assert by_label["Country"]["source"] == "page"
    assert by_label["Country"]["flagged"] is False


# -------------------------------------------------------- following the tab


def _armed(url="https://www.linkedin.com/jobs/view/1"):
    state = BridgeState()
    state.set_job(url, {})
    return state


def test_the_job_follows_its_tab_to_another_site():
    state = _armed()
    assert state.claim("posting", tab=7, frame=0, url="https://www.linkedin.com/jobs/view/1")
    assert state.job_tab == 7
    # the same tab after a redirect, on the employer's ATS
    assert state.follows(7, 0, -1)
    assert not state.follows(7, 3, -1)          # never an iframe
    assert not state.follows(8, 0, -1)          # an unrelated tab
    assert state.claim("ats-page", tab=7, frame=0,
                       url="https://acme.wd5.myworkdayjobs.com/job/1")
    assert state.owner == "ats-page"
    assert state.tab_urls[-1].startswith("https://acme.wd5")


def test_a_tab_the_job_opened_takes_over_from_the_posting():
    """LinkedIn's Apply opens the employer's site in a new tab; the posting
    left behind must stop answering for the job."""
    state = _armed()
    assert state.claim("posting", tab=7, frame=0)
    assert state.follows(9, 0, 7)
    assert state.claim("new-tab", tab=9, frame=0, opener=7)
    assert state.owner == "new-tab" and state.job_tab == 9
    assert not state.claim("posting", tab=7, frame=0)


def test_a_rearmed_job_finds_its_tab_again():
    """Approval re-arms the posting's URL, but the tab has moved on to the
    ATS: it is found by tab, not URL."""
    state = _armed()
    state.claim("posting", tab=7, frame=0)
    state.claim("ats", tab=9, frame=0, opener=7)
    state.clear_job()
    assert not state.follows(9, 0, -1)
    state.set_job("https://www.linkedin.com/jobs/view/1", {})
    assert state.follows(9, 0, -1)
    state.set_job("https://other.example/job/2", {})
    assert not state.follows(9, 0, -1)


def test_without_tab_ids_nothing_changes():
    """An old extension sends no tab: first come, first served, by URL."""
    state = _armed()
    assert state.claim("a")
    assert not state.claim("b")
    assert state.job_tab is None and not state.follows(None, None, None)


def test_the_extension_follows_and_reports_its_tab():
    content, background = _js(), _js("background.js")
    assert "job.data.follow" in content
    assert "url: location.href" in content          # claim says where it is
    assert "openerTabId" in background and "frameId" in background
    assert "/job?tab=" in background


def test_a_hidden_tab_sleeps_on_the_service_worker():
    content, background = _js(), _js("background.js")
    assert re.search(r'document\.hidden\s*\n?\s*\?\s*send\("sleep"', content)
    assert "sleep: (p) =>" in background


def test_the_extension_can_open_a_frame_or_link_but_not_submit_by_it():
    content = _js()
    body = content[content.index("function navigateTo"):]
    body = body[:body.index("\n  }\n")]
    assert "https?" in body and "location.assign" in body
    assert "grantPass" not in body                  # loading a page submits nothing


def test_js_and_python_agree_on_ways_in():
    src = _js()
    js = re.search(r"const APPLY_LINK_RE = /(.+)/i;", src).group(1)
    js_re = re.compile(js.replace("\\\\", "\\"), re.I)
    for label in ("Apply", "Apply now", "Easy Apply", "Register your interest",
                  "Apply Manually", "Apply on company website",
                  "Start your application", "I'm interested"):
        assert js_re.match(label), label
        assert flow.OPEN_RE.match(label), label
    for label in ("Submit", "Apply filters", "Applied"):
        assert not js_re.match(label), label


def test_search_boxes_are_not_application_fields():
    src = _js()
    collect = src[src.index("function collect()"):]
    assert "notApplication(el, type)" in collect[:2000]


# ------------------------------------------------------------ web resolve


def test_web_resolve_keeps_employer_links_only():
    assert webresolve.plausible(
        "https://birchtech.wd5.myworkdayjobs.com/BirchTech/job/R7031", "Birch Technology")
    assert webresolve.plausible(
        "https://careers.unioncardco.com/en/sites/CX_1/job/26000099/", "Union Card Co")
    assert not webresolve.plausible("https://www.linkedin.com/jobs/view/1", "Acme")
    assert not webresolve.plausible("https://prosple.com/x/sonor/intern", "Sonor")
    assert not webresolve.plausible("https://example.org/jobs/1", "Sonor")


def test_web_resolve_trusts_only_confident_answers():
    listing = {"id": "j1", "company": "LabBoard", "title": "BTS Intern"}
    sure = '{"url": "https://careers.medivo.com/en/job/123", "confidence": "high"}'
    assert webresolve.find(listing, runner=lambda p: sure).endswith("/123")
    low = '{"url": "https://careers.medivo.com/en/job/123", "confidence": "low"}'
    assert webresolve.find(listing, runner=lambda p: low) == ""
    board = '{"url": "https://www.indeed.com/viewjob?jk=1", "confidence": "high"}'
    assert webresolve.find(listing, runner=lambda p: board) == ""
    assert webresolve.find(listing, runner=lambda p: "no idea") == ""


def test_finished_jobs_close_the_tabs_the_walk_moved_to(monkeypatch):
    from ajap import browser
    from ajap import controller as controller_mod
    state = _armed()
    state.claim("posting", tab=7, frame=0, url="https://www.linkedin.com/jobs/view/1")
    state.claim("ats", tab=9, frame=0, opener=7,
                url="https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/Intern_R7031/apply")
    state.clear_job()
    closed = []
    monkeypatch.setattr(browser, "close_windows_for",
                        lambda key, app=None: closed.append(key))

    class Bridge:
        pass
    bridge = Bridge()
    bridge.state = state
    ctl = controller_mod.Controller.__new__(controller_mod.Controller)
    ctl.bridge, ctl.cfg = bridge, AppConfig()
    ctl._close_tab({"url": "https://www.linkedin.com/jobs/view/1"})
    assert closed == ["1", "Intern_R7031"] or closed[1:] == ["Intern_R7031"]


def test_a_closed_employer_link_falls_back_to_the_board_posting(store, monkeypatch):
    """Web search can return last year's copy of an internship; the board
    posting it was found from is live, and its Apply leads to this year's."""
    board = "https://www.linkedin.com/jobs/view/42"
    old = _page("https://acme.icims.com/jobs/1/job", [], closed=True)
    posting = _page(board, ["Apply"])
    site = Site({old["url"]: old, board: posting, FORM["url"]: FORM},
                {(board, "Apply"): FORM["url"]})
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    listing = _listing(url=old["url"], board_url=board)
    store.upsert_listing(listing, "queued")
    config = AppConfig(enable_autofill_bridge=False, walk_pages=True,
                       page_load_secs=0, autofill_wait_secs=1, page_arrive_secs=1)
    result = AutofillAgent(store, config, site).apply(listing)
    assert site.opened == [board] and site.clicks == ["Apply"]
    assert result.status == "prepared"


def test_a_closed_posting_without_a_board_is_skipped(store, monkeypatch):
    old = _page("https://acme.icims.com/jobs/1/job", [], closed=True)
    result = _walk(store, Site({old["url"]: old}, {}), monkeypatch)
    assert result.status == "skipped"


def test_fields_that_appear_while_filling_are_filled_too(store, monkeypatch):
    grow = dict(FORM, field_count=3)
    site = Site({FORM["url"]: grow}, {})
    calls = {"n": 0}
    real = site.run_command

    def run_command(name, payload=None, timeout=30.0):
        if name == "autofill_now":
            calls["n"] += 1
            # after the first pass the country reveals four address fields
            site.pages[FORM["url"]] = dict(FORM, field_count=7,
                                           unfilled_required=4 if calls["n"] == 1 else 0)
        return real(name, payload, timeout)
    site.run_command = run_command
    _walk(store, site, monkeypatch)
    assert calls["n"] == 2


def test_bot_traps_and_drawn_checkboxes():
    src = _js()
    assert "isHoneypot(el)" in src and "honey" in src
    assert "styledBoxShown(el)" in src
    assert "notFound" in src                       # iCIMS dead-posting redirect
    assert "atsFrames().length" in src             # a frame-only page still answers


def test_icims_apply_button_opens_the_form():
    assert flow.classify("Apply for this job online") == "open"
