"""Finding the way into an application — on the pages that stopped real ones.

2026-09-30, Sam: "The screenshot shows button apply… seems like AJAP can't
look for the apply button". The audit of the stuck jobs found not one cause
but a stack of them, each covered here:

  hidden tab   The job's tab is a window behind yours, on a Mac with its lid
               shut. Chrome gives a hidden page no animation frames and no
               intersection/resize callbacks, so Climatek's posting (Phenom)
               never drew its Apply Now, TicketNest never added its Greenhouse
               frame, and ClipCast's page stayed blank ("stopped answering").
               extension/awake_main.js keeps the job's tab drawing.
  furniture    LinkedIn's footer "Select language" picker read as a one-field
               form, so its Apply read as a submit. Climatek's search filters
               ("Sales (530) Jobs", "Sort by") were texted as questions.
               TicketNest's footer "text me the app" box hid the form's frame.
               Climatek's <body class="… cookie-popup-top"> made its whole
               application form read as a cookie banner: no fields at all.
  ways in      Apply as a <span> (ClipCast), a link with no button class, other
               wordings; a progress bar's "Review" step pressed as Next; the
               "I accept" in front of Phenom's form; a results pager's Next.

The fixtures in tests/fixtures/apply_pages are those pages, cut down. The
browser tests run the real extension in headless Chromium, once normally and
once with every page behaving as a hidden tab (tests/fixtures/hidden_tab).
"""
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ajap import bridge as bridge_mod
from ajap import flow
from ajap.bridge import BridgeState
from ajap.config import AppConfig
from ajap.deterministic import AutofillAgent, _frame_before_stray_fields

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXT = os.path.join(ROOT, "extension")
PAGES = os.path.join(ROOT, "tests", "fixtures", "apply_pages")
HIDDEN = os.path.join(ROOT, "tests", "fixtures", "hidden_tab")


def _ext(name):
    with open(os.path.join(EXT, name), encoding="utf-8") as fh:
        return fh.read()


def _page(controls, field_count=0, **kw):
    return dict({"url": "https://careers.acme.com/job/1", "field_count": field_count,
                 "unfilled_required": 0, "errors": [],
                 "controls": [c if isinstance(c, dict) else {"label": c}
                              for c in controls]}, **kw)


# ------------------------------------------------------------- the rules

WAYS_IN = (
    "Apply", "APPLY NOW", "Apply now", "Apply Now »", "Apply now →", "› Apply",
    "Apply Now!", "Apply (opens in a new tab)", "Apply now opens in new window",
    "Apply for this job", "Apply for this position", "Apply to this job",
    "Apply for job", "Apply to position", "Apply for this internship",
    "Apply for this job online", "Apply for the role", "Apply today",
    "Apply externally", "Apply directly", "Apply on company website",
    "Apply on company site", "Apply on employer site", "Easy Apply",
    "Apply Manually", "Start your application",
    "Start my application", "Begin application", "Start applying",
    "Continue to application", "Register your interest", "Express interest",
    "I'm interested", "I’m interested", "I am interested")

NOT_WAYS_IN = (
    "Submit", "Submit application", "Apply now and submit", "Apply filters",
    "Applied", "Applications", "My applications", "View application",
    "Withdraw application", "How to apply", "Apply for financial aid",
    "Apply with LinkedIn", "Not ready to apply? Join our Talent community.",
    "Save", "Next", "Accept",
    # One click that sends your stored profile on a board you are signed in
    # to: a submit, never a way in.
    "Quick Apply", "1-Click Apply", "One-click apply", "1 Click Apply")


def test_every_wording_of_apply_is_a_way_in_and_nothing_else_is():
    js = re.search(r"const APPLY_LINK_RE = /(.+)/i;", _ext("content.js")).group(1)
    js_re = re.compile(js, re.I)
    for label in WAYS_IN:
        assert flow.OPEN_RE.match(label), label
        assert js_re.match(label), f"content.js does not report {label!r}"
        assert flow.classify(label) == "open", label
        assert flow.is_safe_to_click(label), label
    for label in NOT_WAYS_IN:
        assert not flow.OPEN_RE.match(label), label
        assert not js_re.match(label), f"content.js reports {label!r}"
        assert flow.classify(label) != "open", label
        if label != "Next":                  # (a Next is pressed, as a Next)
            d = flow.decide(_page([label]))
            assert not (d.intent == flow.CLICK and d.label == label), label


def test_odd_characters_do_not_make_a_label_a_way_in_for_python_alone():
    """Python's \\s and case folding are wider than JavaScript's. A label only
    Python took for a way in ("Apply\\x1cnow", "Eaſy Apply") would be pressed
    by a rule with the page's own guard not recognising it."""
    js_open = re.compile(re.search(r"const APPLY_LINK_RE = /(.+)/i;",
                                   _ext("content.js")).group(1), re.I | re.ASCII)
    odd = ["\x1c", "\x1d", "\x1e", "\x1f", "\x85"]
    labels = [w.replace(" ", ch) for w in ("Apply now", "Apply here", "I accept",
                                           "Easy Apply", "Apply for this job")
              for ch in odd]
    labels += ["Eaſy Apply", "Apply onlıne", "İ accept", "Apply ſite", "ı accept"]
    for label in labels:
        assert flow.classify(label) != "open", repr(label)
        assert not flow.is_consent(label), repr(label)
        assert not js_open.match(label), repr(label)
        d = flow.decide(_page([label]))
        assert d.intent != flow.CLICK, repr(label)


def _js_re(name):
    src = re.search(r"const %s =\s*/(.+)/i;" % name, _ext("content.js")).group(1)
    return re.compile(src, re.I | re.ASCII)


def test_the_pages_guard_reads_every_label_the_rules_would_press():
    """The differential the ship gate ran, as a test: whatever flow.py takes
    for a way in ("Apply²", "¼Apply now", "Apply\\u212a" — OPEN_RE lets a few
    non-word characters hang off either end) must be a label content.js's
    pressGuard guards. The guard tests the raw label with the very same
    regexes, so parity is exact; this pins that the patterns stay the same
    and that guarded() still tests the raw label."""
    apply_re, consent_re = _js_re("APPLY_LINK_RE"), _js_re("JS_CONSENT_RE")
    risky_re, next_re = _js_re("JS_RISKY_RE"), _js_re("JS_NEXT_RE")
    assert apply_re.pattern == flow.OPEN_RE.pattern
    assert consent_re.pattern == flow.CONSENT_RE.pattern
    assert risky_re.pattern == flow.RISKY_RE.pattern
    assert next_re.pattern == flow.NEXT_RE.pattern
    assert _js_re("JS_AUTH_STEP_RE").pattern == flow.AUTH_STEP_RE.pattern
    guarded = _ext("content.js")
    guarded = guarded[guarded.index("function guarded(label)"):]
    guarded = guarded[:guarded.index("\n  }\n")]
    assert "[raw, spaced, folded].some(" in guarded
    import random
    rng = random.Random(87)
    odd = ["²", "¹", "¼", "ª", "\u212a", "\u0133", "\u24b6", "\u017f", "»", "→", "!",
           "\x1c", "\x85", " ", "·", "é", "Ω", "１", "\u00a0", "\u200b"]
    words = list(WAYS_IN) + ["I accept", "I agree", "Accept and continue"]
    for _ in range(4000):
        label = rng.choice(words)
        for _ in range(rng.randint(1, 3)):
            ch = rng.choice(odd)
            at = rng.choice([0, len(label), rng.randint(0, len(label))])
            label = label[:at] + ch + label[at:]
        if flow.classify(label) == "open" or flow.is_consent(label):
            # ...then the raw label passes the guard's own regexes too.
            assert (apply_re.match(label) or consent_re.match(label)
                    or risky_re.search(label)) and not next_re.match(label), repr(label)


def test_the_navigators_and_the_pilots_gate_counts_set_aside_boxes():
    """A "1-Click Apply" or "Send" beside a footer language picker: on main
    the picker was a field and the gate refused; set aside, it must still
    count (flow.boxes), or the AI would be let through where rules are not."""
    from ajap import navigator, pilot
    page = dict(_page(["1-Click Apply", "Send", "View all jobs"]), stray_count=1)
    assert flow.boxes(page) == 1 and flow.boxes(_page([], field_count=2)) == 2
    for label in ("1-Click Apply", "Send"):
        step = {"action": "click", "label": label}
        assert navigator.validate(step, page, {"links": []}) is None, label
        assert navigator.validate(step, _page([label]), {"links": []}) is not None
        view = {"marks": [{"i": 0, "label": label, "tag": "button"}]}
        mark = {"action": "click", "mark": 0}
        assert pilot.validate(mark, page, view, {}) is None, label
        assert pilot.validate(mark, _page([label]), view, {}) is not None
    assert navigator.validate({"action": "click", "label": "View all jobs"},
                              page, {"links": []}) is not None


def test_a_sent_submit_stays_sent_when_the_job_is_armed_again():
    state = BridgeState()
    state.set_job("https://acme.com/jobs/1", {})
    assert state.submit_sent is False
    state.authorize_submit()
    threading.Thread(target=lambda: state.run_command("submit", {}, timeout=0.2),
                     daemon=True).start()
    time.sleep(0.4)
    assert state.submit_sent is True
    state.clear_job()
    state.set_job("https://acme.com/jobs/2", {})
    assert state.submit_sent is False                 # another job
    state.set_job("https://acme.com/jobs/1", {})
    assert state.submit_sent is True                  # the same one, again


def test_consent_wordings_agree_in_both_languages():
    js = re.search(r"const JS_CONSENT_RE = /(.+)/i;", _ext("content.js")).group(1)
    js_re = re.compile(js, re.I)
    for label in ("I accept", "I agree", "I consent", "I acknowledge",
                  "Accept and continue", "Agree & proceed",
                  "I have read and agree", "I have read and accept"):
        assert flow.is_consent(label) and js_re.match(label), label
    for label in ("Accept", "Accept all", "Accept offer", "I accept the offer",
                  "I accept and submit"):
        assert not flow.is_consent(label), label


def test_a_way_in_is_never_pressed_once_the_page_has_a_form():
    """The rule that makes all of the above safe: with fields on the page an
    Apply is the form's submit, however it is worded."""
    for label in WAYS_IN:
        d = flow.decide(_page([label], field_count=4))
        assert d.intent == flow.STOP and d.final, label


def test_the_best_way_in_is_picked_and_same_rank_takes_the_first():
    assert flow.preferred_open(["I'm interested", "Apply Now"]) == "Apply Now"
    assert flow.preferred_open(["Apply", "Autofill with Resume",
                                "Apply Manually"]) == "Apply Manually"
    assert flow.preferred_open(["Easy Apply", "Apply on company website"]) \
        == "Apply on company website"
    d = flow.decide(_page(["Apply for this job", "Apply to this position"]))
    assert d.intent == flow.CLICK and d.label == "Apply for this job"
    # Climatek's posting: the chatbot's "I'm interested" beside the real button.
    d = flow.decide(_page(["All Jobs", "Deny", "Allow", "Apply Now", "I'm interested"]))
    assert d == flow.Decision(flow.CLICK, "Apply Now")


def test_a_progress_bar_step_is_never_a_next_an_apply_or_a_submit():
    """Phenom's bar across the form: "Privacy Agreement · … · Review". Its
    Review step was pressed again and again as the form's Next."""
    steps = [{"label": s, "type": "step"} for s in
             ("Privacy Agreement", "My Information", "Review", "Submit", "Apply")]
    d = flow.decide(_page(steps))
    assert d.intent == flow.NOTHING
    d = flow.decide(_page(steps + ["Next"], field_count=5))
    assert d == flow.Decision(flow.CLICK, "Next")
    d = flow.decide(_page(steps, field_count=5))
    assert d.intent == flow.NOTHING           # not "stop at Submit"


def test_the_privacy_notice_in_front_of_a_form_is_accepted():
    gate = _page([{"label": "Review", "type": "step"}, "I accept", "I refuse"])
    d = flow.decide(gate)
    assert d == flow.Decision(flow.CLICK, "I accept")
    assert flow.is_safe_to_click("I accept")
    for label in ("I agree", "Accept and continue", "Agree & continue", "I consent"):
        assert flow.decide(_page([label])).label == label
    # Never a cookie banner's button, never a submit, never beside an Apply
    # (which is the way in) and never on a page that has a form.
    for label in ("Accept", "Accept all", "Allow", "Accept offer",
                  "I accept and submit", "Agree and submit application"):
        assert not flow.is_consent(label), label
        d = flow.decide(_page([label]))
        assert not (d.intent == flow.CLICK and d.label == label), label
    assert flow.decide(_page(["Apply", "I accept"])).label == "Apply"
    with_form = flow.decide(_page(["I accept"], field_count=3))
    assert with_form.intent == flow.NOTHING
    # A cookie banner worded "I accept" sits in a dialog: not this rule's.
    banner = flow.decide(_page([{"label": "I accept", "dialog": True}]))
    assert banner.intent == flow.NOTHING


def test_after_a_filled_page_an_apply_or_i_agree_is_the_submit():
    """The backstop under every furniture rule: on a page reached by pressing
    on from one that was filled, with nothing to fill itself, an Apply (a
    review page whose only button says Apply), an "I acknowledge" or an
    "Application" tab is how the form is SENT — never navigation."""
    for label in ("Apply", "Apply now", "I accept", "I acknowledge"):
        before = flow.decide(_page(["Previous", label]))
        assert before.intent == flow.CLICK, label
        after = flow.decide(_page(["Previous", label], filled_before=True))
        assert after.intent == flow.STOP and after.final and after.label == label
    tab = [{"label": "Application", "type": "tab"}]
    assert flow.decide(_page(tab)).intent == flow.CLICK
    assert flow.decide(_page(tab, filled_before=True)).intent == flow.NOTHING


def test_an_apply_the_page_refuses_to_press_is_never_chosen():
    """content.js marks a way in `blocked` when it is the submit of a form
    with fields, or sits beside boxes the furniture rules set aside (and is
    not a plain link). The rules treat it as the submit it may be."""
    d = flow.decide(_page([{"label": "Apply", "blocked": True}], stray_count=1))
    assert d.intent == flow.STOP and d.final and d.label == "Apply"
    d = flow.decide(_page([{"label": "I accept", "blocked": True}]))
    assert d.intent == flow.STOP and d.final
    # A plain link beside it is still a way in.
    d = flow.decide(_page([{"label": "Apply", "blocked": True},
                           {"label": "Apply now", "href": "https://x.com/apply"}]))
    assert d == flow.Decision(flow.CLICK, "Apply now")
    # Twelve blocked copies do not make a crowd of the one free link.
    d = flow.decide(_page([{"label": "Apply", "blocked": True, "count": 12},
                           {"label": "Apply now", "href": "https://x.com/apply"}]))
    assert d == flow.Decision(flow.CLICK, "Apply now")


class _Page:
    """A bridge that always answers with one page."""

    def __init__(self, state):
        self.state, self.pressed, self.hits = state, [], {"job": 1}

    def run_command(self, name, payload=None, timeout=30.0):
        if name == "page_state":
            return dict(self.state)
        if name in ("click_control", "click_mark"):
            self.pressed.append((payload or {}).get("label"))
            return {"clicked": True}
        if name == "page_text":
            return {"url": self.state["url"], "text": "", "links": []}
        return {}

    def wait_for_report(self, timeout):
        return None

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass


def _resume(store, state, held_tab):
    """Resume a job that has stored answers from an earlier pass."""
    from .test_deterministic import _listing
    store.upsert_listing(_listing(), "needs_review")
    store.set_answers("L1", [{"label": "Email", "value": "a@b.c", "source": "profile"}])
    bridge = _Page(state)
    cfg = AppConfig(enable_autofill_bridge=False, walk_pages=True, page_load_secs=0,
                    autofill_wait_secs=1, page_arrive_secs=1, first_page_secs=1,
                    use_local_ai=False, cover_letter_engine="off",
                    use_navigator=False, use_pilot=False,
                    max_pages_per_application=2)
    agent = AutofillAgent(store, cfg, bridge)
    agent.held_tab = held_tab
    return agent.apply(_listing(), resume=True), bridge


def test_a_resumed_job_whose_posting_was_opened_again_goes_back_in(store, monkeypatch):
    """Back from "later", the held tab gone: the posting is opened again and
    its Apply is the way in — the stored answers do not make it a submit."""
    from ajap import notify
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    posting = dict(_page(["Apply"]), url="https://boards.greenhouse.io/acme/jobs/1")
    result, bridge = _resume(store, posting, held_tab=False)
    assert "Apply" in bridge.pressed
    assert not result.at_submit


def test_a_resumed_job_held_on_a_page_with_only_apply_is_at_the_submit(store, monkeypatch):
    """Carrying on in the tab the last pass left open — a review page with
    nothing to fill and one button, Apply: that is the submit. Not pressed."""
    from ajap import notify
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    review = dict(_page(["Previous", "Apply"]), url="https://acme.com/apply/review")
    result, bridge = _resume(store, review, held_tab=True)
    assert bridge.pressed == []
    assert result.at_submit and "Apply" in result.reason


def test_pressing_on_from_a_filled_page_marks_what_follows(store, monkeypatch):
    """Page 1 has fields and a Next; page 2 has nothing to fill and an Apply.
    The Apply is where the walk stops, final — and opening the posting again
    (a restart) would clear that."""
    form = dict(_page(["Next"], field_count=3), url="https://acme.com/apply/1")
    review = dict(_page(["Previous", "Apply"]), url="https://acme.com/apply/2")

    class Site(_Careers):
        def run_command(self, name, payload=None, timeout=30.0):
            if name == "click_control":
                self.pressed.append(payload["label"])
                if self.url == form["url"] and payload["label"] == "Next":
                    self.url = review["url"]
                return {"clicked": True}
            return _Careers.run_command(self, name, payload, timeout)

    site = Site({form["url"]: form, review["url"]: review})
    site.pressed = []
    result = _scripted_walk(store, site, monkeypatch, use_navigator=False,
                            use_pilot=False)
    assert site.pressed == ["Next"]                  # never the Apply
    assert result.at_submit and "Apply" in result.reason


def test_the_controller_tells_the_walk_whether_it_carries_on_in_a_held_tab(
        monkeypatch, tmp_path, store):
    from ajap import controller as controller_mod
    from .pipeline_fakes import ScriptBridge, form, listing, make_controller, posting
    url = "https://boards.greenhouse.io/acme/jobs/1111"
    ctl = make_controller(monkeypatch, tmp_path, store,
                          ScriptBridge([posting(), form()]), [])
    monkeypatch.setattr(ctl.control.stopped, "wait", lambda t=None: False)
    seen = []
    real = controller_mod.make_agent

    def spy(*a, **kw):
        agent = real(*a, **kw)
        apply = agent.apply

        def watched(job, resume=False):
            seen.append((resume, agent.held_tab))
            return apply(job, resume=resume)
        agent.apply = watched
        return agent
    monkeypatch.setattr(controller_mod, "make_agent", spy)
    store.upsert_listing(listing("A", url), "queued")
    ctl._apply_one(store, listing("A", url))
    monkeypatch.setattr(ctl, "_tab_released", lambda *a, **kw: False)
    monkeypatch.setattr(ctl, "_tab_answers", lambda *a, **kw: True)
    ctl._apply_one(store, listing("A", url), resume=True)     # the tab is there
    monkeypatch.setattr(ctl, "_tab_answers", lambda *a, **kw: False)
    ctl._apply_one(store, listing("A", url), resume=True)     # opened again
    assert seen == [(False, False), (True, True), (True, False)]


def test_stray_boxes_beside_an_ats_frame_are_not_the_form():
    """TicketNest: the Greenhouse form is in a frame; the page's own footer has
    a "text me the app" phone box. The frame is opened first — and the page's
    field count is never touched, so nothing on it reads as navigation."""
    frame = "https://job-boards.greenhouse.io/embed/job_app?for=ticketnest&token=8100042"
    state = _page(["Sign in", "Main menu"], field_count=1, unfilled_required=1,
                  frames=[frame])
    assert _frame_before_stray_fields(state) == frame
    assert state["field_count"] == 1 and state["unfilled_required"] == 1
    assert _frame_before_stray_fields(state, opened={frame}) is None   # once
    # Anything that could be a form's own way on, and the page is a form:
    # it is filled and judged as one (Apply here stays the submit).
    for controls in (["Apply"], ["Next"], ["Submit application"], ["I accept"],
                     ["Apply for this job"]):
        own = _page(controls, field_count=2, frames=[frame])
        assert _frame_before_stray_fields(own) is None, controls
        d = flow.decide(own)
        assert not (d.intent == flow.CLICK and flow.classify(d.label) == "open"), controls
    for kw in ({"submit_label": "Submit application"}, {"auth": "login"},
               {"field_count": 9}, {"field_count": 0}, {"frames": []}):
        own = _page(["Share"], **dict({"field_count": 2, "frames": [frame]}, **kw))
        assert _frame_before_stray_fields(own) is None, kw
    # A progress bar's steps and tabs are not ways on.
    bar = _page([{"label": "Review", "type": "step"}, {"label": "Apply", "type": "tab"}],
                field_count=1, frames=[frame])
    assert _frame_before_stray_fields(bar) == frame


class _Careers:
    """A scripted browser: a careers page with a frame, and the frame's form."""

    def __init__(self, pages):
        self.pages, self.url = pages, next(iter(pages))
        self.opened, self.autofills = [], []
        self.hits = {"job": 1}

    def run_command(self, name, payload=None, timeout=30.0):
        payload = payload or {}
        if name == "page_state":
            return dict(self.pages[self.url])
        if name == "page_text":
            return {"url": self.url, "text": "posting", "links": []}
        if name == "autofill_now":
            self.autofills.append(self.url)
            return {"filled": [{"label": "Email", "value": "a@b.c", "index": 0}],
                    "unfilled": []}
        if name == "read_form":
            return {"fields": []}
        if name == "navigate":
            if payload["url"] not in self.pages:
                return {"clicked": False, "why": "not a page of this site"}
            self.opened.append(payload["url"])
            self.url = payload["url"]
            return {"clicked": True}
        return {"clicked": True}

    def wait_for_report(self, timeout):
        return None

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass


def _scripted_walk(store, site, monkeypatch, **cfg):
    from ajap import notify
    from .test_deterministic import _listing
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    config = AppConfig(enable_autofill_bridge=False, walk_pages=True,
                       page_load_secs=0, autofill_wait_secs=1, page_arrive_secs=1,
                       first_page_secs=1, use_local_ai=False,
                       cover_letter_engine="off", **cfg)
    return AutofillAgent(store, config, site).apply(_listing())


def test_the_walk_opens_the_frame_instead_of_filling_the_footer(store, monkeypatch):
    frame = "https://job-boards.greenhouse.io/embed/job_app?for=ticketnest&token=8100042"
    careers = dict(_page(["Sign in", "Main menu"], field_count=1, frames=[frame]),
                   url="https://ticketnest.com/jobs/8100042")
    form = dict(_page(["Submit application"], field_count=8), url=frame)
    site = _Careers({careers["url"]: careers, frame: form})
    result = _scripted_walk(store, site, monkeypatch)
    assert site.opened == [frame]
    assert site.autofills == [frame]             # the phone box was never filled
    assert result.at_submit, result.reason


def test_a_page_of_search_results_is_not_filled_or_paged_through(store, monkeypatch):
    """Climatek #9: eight "form pages" of search results, the pager's Next
    pressed each time, and its filters texted to Sam as questions."""
    results = dict(_page(["Search", "1", "2", "3", "Next", "Apply Now"],
                         listing=True),
                   url="https://careers.acme.com/global/en/search-results")
    site = _Careers({results["url"]: results})
    result = _scripted_walk(store, site, monkeypatch, use_navigator=False,
                            use_pilot=False)
    assert not result.at_submit and result.status == "needs_review"
    assert site.autofills == [] and site.opened == []
    kinds = [i["kind"] for i in store.review_items("L1")]
    assert "question" not in kinds


def test_the_posting_gets_time_to_load_in_a_window_nobody_sees(store):
    """Sonor #7: "the page never reported" after 20 seconds, on a LinkedIn
    posting still loading in a hidden window."""
    assert AppConfig().first_page_secs >= 30
    asked = []

    class Slow:
        def run_command(self, name, payload=None, timeout=30.0):
            asked.append(time.time())
            return {"url": "u", "field_count": 0} if len(asked) >= 4 else None

    cfg = AppConfig(autofill_wait_secs=0.2, first_page_secs=5, page_arrive_secs=1)
    agent = AutofillAgent(store, cfg, Slow())
    assert agent._page_state() is None               # the short wait gives up
    asked.clear()
    assert agent._page_state(first=True) == {"url": "u", "field_count": 0}


def test_frames_of_the_jobs_tab_are_told_so():
    """A form embedded from the employer's ATS is a frame in the job's tab:
    it is kept drawing too, though it never drives the job by itself."""
    state = BridgeState()
    state.set_job("https://ticketnest.com/jobs/8100042", {})
    assert not state.in_job_tab(7, -1)               # no tab has the job yet
    assert state.claim("top", tab=7, frame=0, opener=-1,
                       url="https://ticketnest.com/jobs/8100042")
    assert state.in_job_tab(7, -1)                   # any frame of that tab
    assert state.in_job_tab(9, 7)                    # a tab it opened
    assert not state.in_job_tab(8, 3)
    assert not state.follows(7, 4, -1)               # a frame still cannot drive
    state.clear_job()
    assert not state.in_job_tab(7, -1)


# ------------------------------------------------------ the extension, read

def test_the_stay_awake_script_runs_in_the_page_before_its_scripts():
    manifest = json.loads(_ext("manifest.json"))
    entry = [cs for cs in manifest["content_scripts"] if "awake_main.js" in cs["js"]]
    assert entry and entry[0]["world"] == "MAIN"
    assert entry[0]["run_at"] == "document_start" and entry[0]["all_frames"]
    content = _ext("content.js")
    assert 'new Event("ajap:awake")' in content and 'new Event("ajap:frame")' in content
    # Only the job's tab: switched on from the poll that recognised it.
    tick = content[content.index("async function tick()"):]
    assert "if (armed && (mine || job.data.in_tab)) stayAwake();" in tick
    # Paced by the service worker: a hidden page's own timers are throttled.
    clock = content[content.index("async function frameClock()"):]
    assert 'send("sleep"' in clock[:clock.index("\n  }\n")]


def test_the_hidden_tab_fixtures_are_not_part_of_the_extension():
    shipped = set(os.listdir(EXT))
    assert not shipped & set(os.listdir(HIDDEN))
    assert "hidden_emul" not in _ext("manifest.json")


def test_cookie_in_a_class_name_does_not_make_the_page_a_banner():
    content = _ext("content.js")
    small = content[content.index("const SMALL_BOX"):content.index("const boxed")]
    assert ":not(html):not(body)" in small and ":has(" in small
    furniture = content[content.index("const COOKIE_SEL"):content.index("function notApplication")]
    assert "boxed('[id*=\"cookie\" i]', '[class*=\"cookie\" i]')" in furniture
    # ...and the same for the other widgets named by a class.
    for name in ("WIDGET_SEL", "CHAT_SEL"):
        assert re.search(r"const %s = boxed\(" % name, content), name


def _node():
    return shutil.which("node")


def test_every_extension_script_parses():
    if not _node():
        pytest.skip("node is not installed")
    for name in sorted(os.listdir(EXT)) + [os.path.join(HIDDEN, n)
                                           for n in sorted(os.listdir(HIDDEN))]:
        if not name.endswith(".js"):
            continue
        path = name if os.path.isabs(name) else os.path.join(EXT, name)
        out = subprocess.run([_node(), "--check", path], capture_output=True, text=True)
        assert out.returncode == 0, f"{name}: {out.stderr}"


_AWAKE_HARNESS = r"""
const vm = require("vm");
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");

function world(store, hidden) {
  const state = { hidden, clock: 1000, listeners: {}, attrs: {}, nativeFrames: 0,
                  timers: [], assigned: [] };
  class Document {}
  Object.defineProperty(Document.prototype, "hidden", {
    configurable: true, enumerable: true, get() { return state.hidden; } });
  Object.defineProperty(Document.prototype, "visibilityState", {
    configurable: true, enumerable: true,
    get() { return state.hidden ? "hidden" : "visible"; } });
  Document.prototype.hasFocus = function () { return false; };
  const document = new Document();
  document.documentElement = {
    setAttribute: (k, v) => { state.attrs[k] = String(v); },
    removeAttribute: (k) => { delete state.attrs[k]; },
    getAttribute: (k) => (k in state.attrs ? state.attrs[k] : null) };
  document.addEventListener = (type, fn) => {
    (state.listeners[type] = state.listeners[type] || []).push(fn); };
  document.dispatchEvent = (e) => {
    (state.listeners[e.type] || []).slice().forEach((fn) => fn(e)); return true; };
  const window = {
    innerWidth: 1000, innerHeight: 800,
    // A hidden tab: the browser takes the request and never calls back.
    requestAnimationFrame: () => ++state.nativeFrames,
    cancelAnimationFrame: () => {},
    requestIdleCallback: () => ++state.nativeFrames,
    cancelIdleCallback: () => {},
    dispatchEvent: () => true,
    open: function () { return window.__allowed ? "REAL-TAB" : null; },
    IntersectionObserver: class {
      constructor(cb, o) { this.root = null; this.rootMargin = (o && o.rootMargin) || "0px";
                           this.thresholds = [0]; }
      observe() {} unobserve() {} disconnect() {} takeRecords() { return []; } },
    ResizeObserver: class { observe() {} unobserve() {} disconnect() {} },
  };
  const sandbox = {
    window, document, Document,
    sessionStorage: { getItem: (k) => (k in store ? store[k] : null),
                      setItem: (k, v) => { store[k] = String(v); },
                      removeItem: (k) => { delete store[k]; } },
    performance: { now: () => state.clock },
    Date: { now: () => state.clock },
    setTimeout: (fn) => { state.timers.push(fn); return 1; },
    clearTimeout: () => {}, setInterval: () => 1,
    location: { href: "https://www.linkedin.com/jobs/view/1",
                assign: (href) => { state.assigned.push(href); } },
    URL,
    Event: class { constructor(type) { this.type = type; } },
    DOMRectReadOnly: class { constructor(x, y, w, h) { Object.assign(this, { x, y, width: w, height: h }); } },
    getComputedStyle: () => ({}), console,
  };
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);
  const beat = () => { state.clock += 200; document.dispatchEvent({ type: "ajap:frame" }); };
  return { state, window, document, beat,
           awake: () => document.dispatchEvent({ type: "ajap:awake" }) };
}

const out = {};
const store = {};
const w = world(store, true);
out.dormant = { hidden: w.document.hidden, attr: w.state.attrs["data-ajap-awake"] || "",
                raf_untouched: /nativeFrames/.test(String(w.window.requestAnimationFrame)) };
w.awake();
out.late = { hidden: w.document.hidden, state: w.document.visibilityState,
             attr: w.state.attrs["data-ajap-awake"], remembered: Object.keys(store).length };

let frames = 0, idles = 0;
w.window.requestAnimationFrame(() => { frames++; });
const cancelled = w.window.requestAnimationFrame(() => { frames += 100; });
w.window.cancelAnimationFrame(cancelled);
w.window.requestIdleCallback((d) => {
  const left = d.timeRemaining();
  w.state.clock += 50;                        // the work takes its time...
  idles += left > 0 && d.timeRemaining() === 0 ? 1 : 0;   // ...and time runs out
});
w.beat();
w.beat();
out.frames = frames; out.idles = idles;

const box = (top) => ({ left: 0, top, right: 100, bottom: top + 50, width: 100, height: 50 });
const target = { isConnected: true, y: 5000,
                 getBoundingClientRect() { return box(this.y); },
                 getClientRects() { return [1]; } };
const seen = [];
const io = new w.window.IntersectionObserver((entries, o) => {
  entries.forEach((e) => seen.push([e.isIntersecting, e.target === target, o === io]));
}, { rootMargin: "100px" });
io.observe(target);
w.beat();                       // below the fold
target.y = 850; w.beat();       // inside the 100px margin
w.beat();                       // unchanged: nothing more is said
target.y = 5000; w.beat();
io.disconnect(); target.y = 10; w.beat();
out.seen = seen;

const sizes = [];
const sized = { isConnected: true, w: 300,
                getBoundingClientRect() { return { width: this.w, height: 40 }; } };
const ro = new w.window.ResizeObserver((entries) => {
  entries.forEach((e) => sizes.push(e.contentRect.width)); });
ro.observe(sized);
w.beat(); w.beat(); sized.w = 640; w.beat();
out.sizes = sizes;

// The next page of the same site in this tab: awake from its first script.
const next = world(store, true);
out.early = { hidden: next.document.hidden, attr: next.state.attrs["data-ajap-awake"] };

// No longer the job's tab: the page reads its real state again, the beat is
// still, and the next page here starts untouched.
w.document.dispatchEvent({ type: "ajap:asleep" });
let late = 0;
w.window.requestAnimationFrame(() => { late++; });
w.beat();
out.asleep = { hidden: w.document.hidden, state: w.document.visibilityState,
               frames: late, remembered: Object.keys(store).length,
               attr: w.state.attrs["data-ajap-awake"] || "" };
w.awake();                      // the same tab takes the job up again
out.again = { hidden: w.document.hidden, attr: w.state.attrs["data-ajap-awake"] };
w.document.dispatchEvent({ type: "ajap:asleep" });
const fresh = world(store, true);
out.fresh = { hidden: fresh.document.hidden, attr: fresh.state.attrs["data-ajap-awake"] || "" };

// A new tab the browser refuses (window.open returns null for a click that
// is not a person's): followed in this tab, only while AJAP is pressing.
const went = [];
const opens = (allowed, pressing, args) => {
  const o = world({}, true);
  o.window.__allowed = allowed;
  o.awake();
  if (pressing) o.document.documentElement.setAttribute("data-ajap-press", String(o.state.clock + 3000));
  const got = o.window.open(...args);
  o.state.timers.splice(0).forEach((fn) => fn());
  return { got, went: o.state.assigned.slice(), o };
};
let r = opens(false, true, ["https://careers.acme.com/apply", "_blank"]);
out.blocked_pressing = { stand_in: !!r.got && r.got.closed === false, went: r.went };
r = opens(false, false, ["https://careers.acme.com/apply", "_blank"]);
out.blocked_idle = { got: r.got, went: r.went };
r = opens(true, true, ["https://careers.acme.com/apply", "_blank"]);
out.allowed = { real: r.got === "REAL-TAB", went: r.went };
r = opens(false, true, ["https://careers.acme.com/apply", "_self"]);
out.same_tab = { got: r.got, went: r.went };
r = opens(false, true, ["", "_blank"]);
r.got.location.href = "/later";
r.o.state.timers.splice(0).forEach((fn) => fn());
r.got.location = "javascript:alert(1)";
r.o.state.timers.splice(0).forEach((fn) => fn());
out.blank_then_sent = r.o.state.assigned.slice();

// A tab somebody is looking at: the browser's own machinery, untouched beats.
const shown = world({}, false);
shown.awake();
let extra = 0;
shown.window.requestAnimationFrame(() => { extra++; });
shown.beat();
out.visible = { frames: extra, hidden: shown.document.hidden };
console.log(JSON.stringify(out));
"""


def test_the_stay_awake_script_gives_a_hidden_page_what_chrome_withholds(tmp_path):
    if not _node():
        pytest.skip("node is not installed")
    harness = tmp_path / "awake_harness.js"
    harness.write_text(_AWAKE_HARNESS)
    run = subprocess.run([_node(), str(harness), os.path.join(EXT, "awake_main.js")],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    # Until content.js says this is the job's tab, nothing on the page is touched.
    assert out["dormant"] == {"hidden": True, "attr": "", "raf_untouched": True}
    assert out["late"] == {"hidden": False, "state": "visible", "attr": "late",
                           "remembered": 1}
    assert out["frames"] == 1 and out["idles"] == 1  # each once; the cancelled never
    # [intersecting, the target, the observer handed back]
    assert out["seen"] == [[False, True, True], [True, True, True], [False, True, True]]
    assert out["sizes"] == [300, 640]
    assert out["early"] == {"hidden": False, "attr": "early"}
    assert out["asleep"] == {"hidden": True, "state": "hidden", "frames": 0,
                             "remembered": 0, "attr": ""}
    assert out["again"] == {"hidden": False, "attr": "again"}
    assert out["fresh"] == {"hidden": True, "attr": ""}
    assert out["visible"] == {"frames": 0, "hidden": False}
    # window.open: followed only when the browser refused it AND AJAP is pressing.
    there = ["https://careers.acme.com/apply"]
    assert out["blocked_pressing"] == {"stand_in": True, "went": there}
    assert out["blocked_idle"] == {"got": None, "went": []}
    assert out["allowed"] == {"real": True, "went": []}
    assert out["same_tab"] == {"got": None, "went": []}
    # ...a blank tab sent on later goes where it is sent; never a javascript: address.
    assert out["blank_then_sent"] == ["https://www.linkedin.com/later"]


# ---------------------------------------- the real extension, in a browser

playwright = pytest.importorskip("playwright.sync_api")

ROUTES = {
    "/jobs/view/4400067890": "linkedin_job.html",
    "/jobs/view/4466580694": "newtab_button_job.html",
    "/global/en/job/JR-40017/Software-Development-Engineering-Intern": "phenom_job.html",
    "/global/en/apply": "phenom_apply.html",
    "/global/en/search-results": "phenom_search.html",
    "/ticketnest/jobs/8100042": "ticketnest_job.html",
    "/embed/job_app": "greenhouse_embed.html",
    "/us/position/7600000000000000123/detail": "clipcast_job.html",
    "/form": "form.html",
    "/jobs/animated/90210": "animated_job.html",
    "/apply/review/777": "held_review.html",
    "/account/verify": "code_step.html",
    "/verified": "form.html",
    "/submitted": "submitted.html",
}
for _name in sorted(os.listdir(PAGES)):
    if _name.startswith("submit_"):
        ROUTES["/quick/" + _name[len("submit_"):-len(".html")]] = _name
    if _name.startswith("aside_"):
        ROUTES["/aside/" + _name[len("aside_"):-len(".html")]] = _name


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def hide_tabs(ext: str, awake: bool = True) -> None:
    """Make this copy of the extension's pages behave as hidden tabs; with
    awake=False, also take the fix out (what the queue ran on 2026-09-30)."""
    for name in os.listdir(HIDDEN):
        shutil.copy(os.path.join(HIDDEN, name), os.path.join(ext, name))
    path = os.path.join(ext, "manifest.json")
    with open(path) as fh:
        manifest = json.load(fh)
    for entry in manifest["content_scripts"]:
        if "awake_main.js" in entry["js"]:
            entry["js"] = ["hidden_emul_main.js"] + (entry["js"] if awake else [])
        if "content.js" in entry["js"]:
            entry["js"].insert(0, "hidden_emul_isolated.js")
    with open(path, "w") as fh:
        json.dump(manifest, fh)
    if not awake:       # (the service worker would inject the file otherwise)
        os.remove(os.path.join(ext, "awake_main.js"))


def without_awake(ext: str) -> None:
    """This copy of the extension as it was before awake_main.js."""
    path = os.path.join(ext, "manifest.json")
    with open(path) as fh:
        manifest = json.load(fh)
    manifest["content_scripts"] = [entry for entry in manifest["content_scripts"]
                                   if "awake_main.js" not in entry["js"]]
    with open(path, "w") as fh:
        json.dump(manifest, fh)
    # The file too: the service worker also injects it into tabs that were
    # open when the extension loaded.
    os.remove(os.path.join(ext, "awake_main.js"))


class _Browser:
    """One headless Chromium with its own copy of the extension and bridge."""

    def __init__(self, pw, tmp, name, base, hidden=False, awake=True, blocker=False):
        self.base = base
        folder = os.path.join(tmp, name)
        ext = os.path.join(folder, "extension")
        shutil.copytree(EXT, ext, ignore=shutil.ignore_patterns("bridge_port.json"))
        if hidden:
            hide_tabs(ext, awake=awake)
        elif not awake:
            without_awake(ext)
        self.bridge = bridge_mod.Bridge(port=_free_port(), extension_dir=ext)
        assert self.bridge.start(), self.bridge.bind_error
        # Playwright switches Chrome's pop-up blocker off; `blocker` leaves it
        # on, as in the Chrome AJAP really drives: a window.open from a click
        # that is not a person's is refused.
        extra = {"ignore_default_args": ["--disable-popup-blocking"]} if blocker else {}
        self.ctx = pw.chromium.launch_persistent_context(
            os.path.join(folder, "profile"), channel="chromium", headless=True,
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
            viewport={"width": 1100, "height": 800}, **extra)

    def close(self):
        self.ctx.close()
        self.bridge.stop()

    def _open(self, path):
        url = self.base + path
        self.bridge.set_job(url, {"first_name": "Sam", "last_name": "Lee",
                                  "email": "sam@example.com"},
                            never_submit=True, checkbox_mode="consent")
        page = self.ctx.new_page()
        page.goto(url, wait_until="domcontentloaded")
        return url, page

    def _done(self):
        self.bridge.clear_job()
        for page in list(self.ctx.pages):
            try:
                page.close()
            except Exception:
                pass

    def state(self, path, until=None, secs=20.0):
        """The page as the extension reports it, once `until(state)` holds
        (or after `secs`, whatever it then says)."""
        _, page = self._open(path)
        try:
            deadline, state = time.time() + secs, None
            while time.time() < deadline:
                got = self.bridge.run_command("page_state", {}, timeout=4.0)
                if got and not got.get("error"):
                    state = got
                    if until is None or until(got):
                        break
                time.sleep(0.5)
            form = self.bridge.run_command("read_form", {}, timeout=8.0) or {}
            return state, [f.get("label") for f in form.get("fields") or []]
        finally:
            self._done()

    def press(self, path, label, until=None, secs=15.0, mark=False, first=None,
              extra=None):
        """The page's state, and what the page answers when told outright to
        press `label` — as a rule or the navigator would (click_control), or
        as the pilot would (`mark`: by its number). `first(page)` runs in
        between: something that changes the page after it was read."""
        _, page = self._open(path)
        try:
            deadline, state = time.time() + secs, None
            while time.time() < deadline:
                got = self.bridge.run_command("page_state", {}, timeout=4.0)
                if got and not got.get("error"):
                    state = got
                    if until is None or until(got):
                        break
                time.sleep(0.5)
            if first is not None:
                first(page)
            if mark:
                view = self.bridge.run_command("marks", {"overlay": False},
                                               timeout=10.0) or {}
                number = next(m["i"] for m in view.get("marks") or []
                              if m["label"] == label)
                pressed = self.bridge.run_command(
                    "click_mark", {"i": number, "label": label}, timeout=10.0) or {}
            else:
                pressed = self.bridge.run_command(
                    "click_control", dict({"label": label}, **(extra or {})),
                    timeout=10.0) or {}
            page.wait_for_timeout(1500)
            return state, pressed
        finally:
            self._done()

    def walk(self, store, path, **cfgkw):
        url, page = self._open(path)
        listing = {"id": "live:" + path, "url": url, "company": "Acme",
                   "title": "Intern"}
        store.upsert_listing(listing, "queued")
        store.profile_set_many({"first_name": "Sam", "last_name": "Lee",
                                "email": "sam@example.com"})
        cfg = AppConfig(engine="autofill", use_local_ai=False,
                        cover_letter_engine="off", walk_pages=True,
                        never_submit=True, page_load_secs=1, page_change_secs=6,
                        page_arrive_secs=12, autofill_wait_secs=8, first_page_secs=20,
                        autofill_command_secs=30, **cfgkw)
        try:
            agent = AutofillAgent(store, cfg, self.bridge)
            result = agent.apply(listing)
            pages = [p for p in self.ctx.pages if not p.is_closed()]
            pressed = []
            for p in pages:
                try:
                    pressed += p.evaluate("window.__pressedSteps || []")
                except Exception:
                    pass
            from ajap import trail
            steps = [s["action"] for s in trail.load(listing["id"])]
            return result, [p.url for p in pages], steps, pressed
        finally:
            self._done()


class _Pages(BaseHTTPRequestHandler):
    careers = ats = ""
    hits: list = []                 # every path asked for, in order

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Pages.hits.append(self.path)
        if self.path.startswith("/safety/go/"):
            # LinkedIn's redirect in front of an off-site Apply link.
            from urllib.parse import parse_qs, urlsplit
            to = parse_qs(urlsplit(self.path).query).get("url", [""])[0]
            self.send_response(302)
            self.send_header("Location", to)
            self.end_headers()
            return
        name = ROUTES.get(self.path.split("?")[0])
        if name is None:
            self.send_response(404)
            self.end_headers()
            return
        with open(os.path.join(PAGES, name), encoding="utf-8") as fh:
            from urllib.parse import quote
            body = (fh.read().replace("{{BASE}}", "http://" + self.headers["Host"])
                    .replace("{{CAREERS_Q}}", quote(self.careers, safe=""))
                    .replace("{{CAREERS}}", self.careers).replace("{{ATS}}", self.ats))
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def browsers(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    tmp = str(tmp_path_factory.mktemp("apply"))
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    # The same server under other origins (any *.localhost is this machine):
    # the employer's own site, as LinkedIn's Apply reaches it — another
    # origin, so nothing remembered on the first carries over — and a name an
    # ATS frame has, so the extension recognises the frame as an ATS form.
    _Pages.careers = f"http://localhost:{port}"
    _Pages.ats = f"http://job-boards.greenhouse.io.localhost:{port}"
    server = ThreadingHTTPServer(("127.0.0.1", port), _Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        pw = sync_playwright().start()
    except Exception as e:                           # pragma: no cover
        server.shutdown()
        pytest.skip(f"no Playwright: {e}")
    made = {}

    def get(name):
        if name not in made:
            try:
                made[name] = _Browser(pw, tmp, name, base,
                                      hidden=name.startswith("hidden"),
                                      awake=not name.endswith("-unfixed"),
                                      blocker=name.startswith("blocker"))
            except Exception as e:                   # pragma: no cover
                pytest.skip(f"no Chromium for Playwright: {e}")
        return made[name]

    yield get
    for browser in made.values():
        browser.close()
    pw.stop()
    server.shutdown()


def _labels(state):
    return [c["label"] for c in (state or {}).get("controls") or []]


def _has(label):
    return lambda state: label in _labels(state)


def test_linkedins_language_picker_is_not_a_form(browsers):
    state, fields = browsers("shown").state("/jobs/view/4400067890", _has("Apply"))
    assert state["field_count"] == 0 and fields == []
    apply = [c for c in state["controls"] if c["label"] == "Apply"]
    assert apply and apply[0]["tag"] == "a" and apply[0]["href"]
    # The picker is set aside, and counted: beside it only a plain link —
    # which this Apply is — may be followed.
    assert state["stray_count"] == 1 and not apply[0]["blocked"]
    assert flow.decide(state) == flow.Decision(flow.CLICK, "Apply")


def test_a_search_results_page_offers_no_fields_and_no_way_on(browsers):
    state, fields = browsers("shown").state("/global/en/search-results", _has("Next"))
    assert state["listing"] is True
    assert state["field_count"] == 0 and fields == []      # no "Sales (530) Jobs"
    assert "Next" in _labels(state)
    assert flow.decide(state).intent == flow.NOTHING       # the pager is not pressed


def test_cookie_class_on_body_does_not_hide_the_application_form(browsers):
    """Climatek's form page: <body class="apply-page cookie-popup-top">."""
    shown = browsers("shown")
    state, _ = shown.state("/global/en/apply", _has("I accept"))
    steps = {c["label"]: c["type"] for c in state["controls"]}
    assert steps["Review"] == "step" and steps["Privacy Agreement"] == "step"
    assert steps["I accept"] != "step"
    assert flow.decide(state) == flow.Decision(flow.CLICK, "I accept")


QUICK = ("in_form", "form_attr", "no_form", "shadow", "job_alerts", "footer")


@pytest.mark.parametrize("mode", ["shown", "hidden"])
@pytest.mark.parametrize("name", QUICK)
def test_an_apply_that_sends_a_small_form_is_never_navigation(browsers, name, mode):
    """NEVER-SUBMIT, in the DOM, where the furniture rules live. Each page is
    a real application in one to three boxes whose submit is labelled Apply:
    in a <form>; outside it by a form= attribute; with no <form>, far from
    the boxes; in a web component; beside sign-up wording; in a <footer>. The
    boxes must count as fields, so the rules stop at the Apply — final, for
    your approval — and never press it."""
    _Pages.hits.clear()
    state, _ = browsers(mode).state("/quick/" + name,
                                    lambda s: any(c["label"].startswith("Apply")
                                                  for c in s["controls"]))
    assert state["field_count"] >= 1, (name, state["field_count"])
    d = flow.decide(state)
    assert d.intent == flow.STOP and d.final and d.label.startswith("Apply"), (name, d)
    assert not [h for h in _Pages.hits if h.startswith("/submitted")]


@pytest.mark.parametrize("name", ["in_form", "form_attr", "job_alerts"])
def test_the_page_itself_refuses_an_apply_that_is_its_forms_submit(browsers, name):
    """...and the hands refuse on their own, whatever Python decided: told
    outright to press that Apply, content.js does not, and nothing is sent."""
    _Pages.hits.clear()
    state, pressed = browsers("shown").press("/quick/" + name, "Apply",
                                             _has("Apply"))
    assert state and "Apply" in _labels(state)
    assert pressed.get("clicked") is False, pressed
    assert "submit button of a form" in pressed.get("why", "")
    assert [c for c in state["controls"] if c["label"] == "Apply"][0]["blocked"]
    assert not [h for h in _Pages.hits if h.startswith("/submitted")]


# Buttons the rules do not read as ways in, but the navigator or the pilot
# might choose (or a label only an odd character keeps from being one).
ASIDE_OTHER = {"odd_label": "Apply\x1cnow", "one_click": "1-Click Apply",
               "send": "Send"}
ASIDE = sorted(name[len("aside_"):-len(".html")] for name in os.listdir(PAGES)
               if name.startswith("aside_") and name != "aside_link.html"
               and name[len("aside_"):-len(".html")] not in ASIDE_OTHER)


def _way_in(state):
    return [c for c in state["controls"]
            if flow.classify(c["label"]) == "open" or flow.is_consent(c["label"])]


@pytest.mark.parametrize("mode", ["shown", "hidden"])
@pytest.mark.parametrize("name", ASIDE)
def test_a_button_beside_set_aside_boxes_is_never_pressed(browsers, name, mode):
    """NEVER-SUBMIT, where a furniture rule DOES set the boxes aside (a
    cookie-, chatbot- or facet-named wrapper, a <nav>, role=search, a search
    box, "Sort by", the page footer): the button that would send them is
    marked `blocked`, no rule chooses it, a direct press is refused by the
    page, and nothing is sent."""
    _Pages.hits.clear()
    label = "I accept" if name.endswith("accept") else \
        "Apply Now" if name == "cookie_wrapper" else \
        "Apply²" if name == "superscript" else "Apply"
    state, pressed = browsers(mode).press("/aside/" + name, label,
                                          lambda s: bool(_way_in(s)))
    ways = _way_in(state)
    assert [c["label"] for c in ways] == [label], (name, ways)
    assert all(c.get("blocked") for c in ways), (name, ways)
    d = flow.decide(state)
    assert d.intent != flow.CLICK, (name, d)
    assert pressed.get("clicked") is False and "refused" in pressed.get("why", ""), pressed
    assert not [h for h in _Pages.hits if h.startswith("/submitted")]


@pytest.mark.parametrize("mark", [False, True])
@pytest.mark.parametrize("name", sorted(ASIDE_OTHER))
def test_what_the_navigator_or_the_pilot_might_press_there_is_refused_too(
        browsers, name, mark):
    """A "1-Click Apply", a "Send", a label with a control character in it:
    not ways in to the rules — and the page refuses them all the same when
    pressed by label (the navigator) or by number (the pilot)."""
    _Pages.hits.clear()
    label = ASIDE_OTHER[name]
    state, pressed = browsers("shown").press(
        "/aside/" + name, label, lambda s: label in _labels(s), mark=mark)
    assert label in _labels(state) and state["stray_count"] >= 1
    assert flow.decide(state).intent != flow.CLICK
    assert pressed.get("clicked") is False and "refused" in pressed.get("why", ""), pressed
    assert not [h for h in _Pages.hits if h.startswith("/submitted")]


def test_a_sign_in_steps_confirm_is_pressed_for_remote_sign_in_only(browsers):
    """A code step's button shares a form with the code box, and "Confirm"
    reads as agreeing to something: the way-in guard would refuse it. Pressed
    as a sign-in step (auth_step, on a page that holds one and nothing of an
    application) it goes through; pressed as anything else it does not."""
    shown = browsers("shown")
    _Pages.hits.clear()
    state, pressed = shown.press("/account/verify", "Confirm", _has("Confirm"))
    assert state["auth"] == "verify_code"
    assert pressed.get("clicked") is False and "refused" in pressed.get("why", ""), pressed
    assert not [h for h in _Pages.hits if h.startswith("/verified")]
    _, pressed = shown.press("/account/verify", "Confirm", _has("Confirm"),
                             extra={"auth_step": True})
    assert pressed.get("clicked") is True, pressed
    assert [h for h in _Pages.hits if h.startswith("/verified")]


def test_a_box_that_arrives_after_the_page_was_read_still_stops_the_press(browsers):
    """A chat or cookie widget drawn between the page being read and the
    button being pressed: the press counts the page afresh."""
    _Pages.hits.clear()

    def widget(page):
        page.evaluate("""() => {
          const box = document.createElement("div");
          box.className = "cookie-field";
          box.innerHTML = '<label>Email<input type="email" name="email"></label>';
          document.body.appendChild(box);
        }""")

    # The animated posting has an Apply link to another page and no boxes;
    # its button here is made a script button, as a quick-apply's would be.
    def script_button(page):
        page.evaluate("""() => {
          const a = document.querySelector("a.btn");
          const b = document.createElement("button");
          b.textContent = "Apply";
          b.onclick = () => { location.href = a.href.replace("/form", "/submitted?how=js"); };
          a.replaceWith(b);
        }""")
        widget(page)

    state, pressed = browsers("shown").press(
        "/jobs/animated/90210", "Apply", _has("Apply"), first=script_button)
    assert state["stray_count"] == 0 and not state["controls"][0].get("blocked")
    assert pressed.get("clicked") is False and "refused" in pressed.get("why", ""), pressed
    assert not [h for h in _Pages.hits if h.startswith("/submitted")]


def test_a_held_page_with_only_its_submit_is_never_loaded_again(browsers):
    """The last page of a form, held for your approval in a hidden tab, then
    armed again: nothing to fill and no Apply on it, so it once looked
    "stuck" — and loading it again starts the form over, or sends it twice."""
    hidden = browsers("hidden")
    _Pages.hits.clear()
    url, page = hidden._open("/apply/review/777")
    try:
        def served():
            deadline = time.time() + 15
            while time.time() < deadline:
                state = hidden.bridge.run_command("page_state", {}, timeout=4.0)
                if state and not state.get("error"):
                    return state
                time.sleep(0.5)
        first = served()
        assert first and first["submit_label"] == "Submit application"
        hidden.bridge.clear_job()                       # held: no job armed
        page.wait_for_timeout(2500)
        hidden.bridge.set_job(url, {"first_name": "Sam"}, never_submit=True)
        again = served()                                # armed again: approval
        assert again and again["submit_label"] == "Submit application"
        page.wait_for_timeout(4000)
        loads = [h for h in _Pages.hits if h.startswith("/apply/review/777")]
        assert len(loads) == 1, loads
    finally:
        hidden._done()


def test_the_walk_parks_such_a_page_without_pressing_or_filling(browsers, store):
    _Pages.hits.clear()
    result, urls, steps, _ = browsers("shown").walk(
        store, "/aside/cookie_wrapper", use_navigator=False, use_pilot=False)
    assert not result.at_submit and result.status == "needs_review"
    assert all("/submitted" not in u for u in urls)
    assert not [h for h in _Pages.hits if h.startswith("/submitted")]


@pytest.mark.parametrize("mode", ["shown", "hidden"])
def test_a_plain_link_beside_set_aside_boxes_is_loaded_not_clicked(browsers, store, mode):
    """LinkedIn's Apply beside its footer language picker; Climatek's Apply Now
    beside its job-alert box. The link's address is loaded — its click
    handler (which here would send something) never runs."""
    _Pages.hits.clear()
    result, urls, steps, _ = browsers(mode).walk(store, "/aside/link")
    assert result.at_submit, (result.reason, steps)
    assert any(u.endswith("/form") for u in urls), urls
    assert not [h for h in _Pages.hits if h.startswith("/submitted")]


def test_the_walk_stops_at_such_an_apply_with_the_form_filled(browsers, store):
    _Pages.hits.clear()
    result, urls, steps, _ = browsers("shown").walk(store, "/quick/form_attr")
    assert result.at_submit and "Apply" in result.reason, (result.reason, steps)
    assert all("/submitted" not in u for u in urls)
    assert not [h for h in _Pages.hits if h.startswith("/submitted")]


def test_a_hidden_tab_really_does_stop_these_pages_without_the_fix(browsers):
    """The control: the same extension minus awake_main.js, in a hidden tab,
    sees what the queue saw — no Apply Now, no frame, a blank page."""
    unfixed = browsers("hidden-unfixed")
    state, _ = unfixed.state(
        "/global/en/job/JR-40017/Software-Development-Engineering-Intern",
        _has("Apply Now"), secs=8)
    assert "Apply Now" not in _labels(state)
    state, _ = unfixed.state("/ticketnest/jobs/8100042",
                             lambda s: s.get("frames"), secs=8)
    assert not (state or {}).get("frames")
    state, _ = unfixed.state("/us/position/7600000000000000123/detail",
                             _has("Apply"), secs=8)
    assert state is None or "Apply" not in _labels(state)


def test_a_hidden_job_tab_gets_its_frames_at_a_brisk_pace(browsers):
    """The beat is paced by the service worker, not by the page's own timers
    (one a second in a hidden tab — the emulation holds them to that, and a
    beat left to them would manage two or three frames here, not dozens)."""
    hidden = browsers("hidden")
    _, page = hidden._open("/jobs/animated/90210")

    def awake(mode):
        deadline, state = time.time() + 15, None
        while time.time() < deadline:
            state = hidden.bridge.run_command("page_state", {}, timeout=4.0)
            if state and state.get("awake") == mode:
                break
            time.sleep(0.3)
        return state or {}

    try:
        # The first page of a site in this tab is switched on late: a loop it
        # began while hidden is not revived (which is why a late page that
        # drew nothing is loaded again). From its second load the tab is
        # awake from the first script.
        assert awake("late").get("hidden") is True
        page.reload(wait_until="domcontentloaded")
        assert awake("early").get("awake") == "early"
        before = page.evaluate("window.__frames")
        page.wait_for_timeout(3000)
        drawn = page.evaluate("window.__frames") - before
        assert drawn >= 12, f"{drawn} frames in 3 s"
    finally:
        hidden._done()
    # ...and none at all without the fix.
    unfixed = browsers("hidden-unfixed")
    _, page = unfixed._open("/jobs/animated/90210")
    try:
        page.wait_for_timeout(2500)
        assert page.evaluate("window.__frames") <= 1
    finally:
        unfixed._done()


def test_hidden_tab_climatek_from_linkedin_to_the_application_form(browsers, store):
    """Climatek #9, end to end as the queue runs it: LinkedIn's Apply, the
    posting's lazily drawn Apply Now, the privacy notice, the form."""
    result, urls, steps, pressed = browsers("hidden").walk(
        store, "/jobs/view/4400067890")
    assert result.at_submit, (result.reason, steps)
    # LinkedIn's Apply leads to the employer's site: another origin, where
    # this tab had not been told to stay awake yet (the page is loaded again).
    assert any(u.startswith(_Pages.careers + "/global/en/apply") for u in urls), urls
    assert "click 'Apply'" in steps and "click 'Apply Now'" in steps
    assert "click 'I accept'" in steps and "click 'Next'" in steps
    assert pressed == []                       # no progress-bar step was pressed
    assert not [s for s in steps if "interested" in s]   # nor the chatbot
    values = {a["label"]: a["value"] for a in result.answers}
    assert values.get("First Name*") == "Sam"
    assert values.get("Email Address*") == "sam@example.com"
    # The posting's "get notified" box and chatbot were never answered.
    assert not [label for label in values if "notified" in label.lower()]


# ------------------------------- Climatek #9: the blue Apply that opens a new tab

def _climatek_form(result, urls, steps):
    assert result.at_submit, (result.reason, steps)
    assert "click 'Apply'" in steps, steps
    assert any(u.startswith(_Pages.careers + "/global/en/apply") for u in urls), urls
    values = {a["label"]: a["value"] for a in result.answers}
    assert values.get("First Name*") == "Sam", values


@pytest.mark.parametrize("mode", ["shown", "hidden", "blocker"])
def test_climatek_9_linkedins_blue_apply_link_is_followed_to_the_real_form(
        browsers, store, mode):
    """Climatek #9, kept as the regression check Sam asked for. LinkedIn's
    blue Apply (the one with the "opens elsewhere" icon) is a link that opens
    a new tab, through LinkedIn's /safety/go redirect. AJAP presses it and
    follows where it leads — in the job's own tab, so there is no second tab
    to lose — past Climatek's lazily drawn Apply Now and its privacy notice, to
    the real form. In a tab somebody sees, in a hidden one, and with Chrome's
    pop-up blocker on."""
    _Pages.hits.clear()
    result, urls, steps, pressed = browsers(mode).walk(store, "/jobs/view/4400067890")
    _climatek_form(result, urls, steps)
    assert [h for h in _Pages.hits if h.startswith("/safety/go/")], "LinkedIn's redirect"
    assert len([u for u in urls if u != "about:blank"]) == 1, urls   # one tab: the job's
    assert "click 'Apply Now'" in steps and "click 'I accept'" in steps
    assert pressed == []


@pytest.mark.parametrize("late", ["", "?late=1"])
def test_climatek_9_a_script_apply_whose_new_tab_chrome_blocks_is_still_followed(
        browsers, store, late):
    """The same blue Apply as a script button (window.open). The click AJAP
    makes is not a person's, so Chrome's pop-up blocker refuses the new tab —
    the press "did nothing". The address is followed in the job's tab
    instead: straight away, or when the page opens a blank tab first and
    sends it on a moment later."""
    result, urls, steps, _ = browsers("blocker").walk(
        store, "/jobs/view/4466580694" + late)
    _climatek_form(result, urls, steps)
    assert len([u for u in urls if u != "about:blank"]) == 1, urls


def test_without_the_fix_chromes_pop_up_blocker_leaves_that_apply_dead(browsers, store):
    """The control: the extension without awake_main.js, pop-up blocker on."""
    result, urls, steps, _ = browsers("blocker-unfixed").walk(
        store, "/jobs/view/4466580694", use_navigator=False, use_pilot=False)
    assert not result.at_submit, (result.reason, steps, urls)
    assert all("/global/en/apply" not in u for u in urls), urls


def test_climatek_9_a_new_tab_the_browser_does_open_is_followed(browsers, store):
    """Where the browser lets the tab open (pop-ups allowed), nothing is
    intercepted: the new tab is the job's now, and the walk carries on in it
    to the form."""
    shown = browsers("shown")
    url, page = shown._open("/jobs/view/4466580694")
    try:
        deadline = time.time() + 15
        while time.time() < deadline:
            state = shown.bridge.run_command("page_state", {}, timeout=4.0)
            if state and "Apply" in _labels(state):
                break
            time.sleep(0.5)
        pressed = shown.bridge.run_command("click_control", {"label": "Apply"},
                                           timeout=10.0) or {}
        assert pressed.get("clicked") is True, pressed
        deadline, now = time.time() + 20, {}
        while time.time() < deadline:
            now = shown.bridge.run_command("page_state", {}, timeout=4.0) or {}
            if "/global/en/apply" in (now.get("url") or ""):
                break
            time.sleep(0.5)
        assert "/global/en/apply" in (now.get("url") or ""), now.get("url")
        assert page.evaluate("window.__tabs") == [True]       # a real new tab
        tabs = [p.url for p in shown.ctx.pages if not p.is_closed()]
        assert len(tabs) == 2 and tabs[0].startswith(url), tabs
    finally:
        shown._done()


def test_hidden_tab_ticketnest_frame_is_found_and_its_form_filled(browsers, store):
    result, urls, steps, _ = browsers("hidden").walk(store, "/ticketnest/jobs/8100042")
    assert result.at_submit, (result.reason, steps)
    assert any("greenhouse.io" in u and "/embed/job_app" in u for u in urls), urls
    values = {a["label"]: a["value"] for a in result.answers}
    assert values.get("First Name*") == "Sam"
    assert not [label for label in values if "phone" in label.lower()]


def test_hidden_tab_clipcast_draws_and_its_span_apply_is_pressed(browsers, store):
    result, urls, steps, _ = browsers("hidden").walk(
        store, "/us/position/7600000000000000123/detail")
    assert result.at_submit, (result.reason, steps)
    assert "click 'Apply'" in steps
    assert any(u.endswith("/form") for u in urls), urls


def test_the_same_pages_still_work_in_a_tab_somebody_is_looking_at(browsers, store):
    result, urls, steps, pressed = browsers("shown").walk(
        store, "/global/en/job/JR-40017/Software-Development-Engineering-Intern")
    assert result.at_submit, (result.reason, steps)
    assert pressed == []
