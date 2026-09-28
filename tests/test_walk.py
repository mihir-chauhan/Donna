"""Walking a multi-page application, and where the walk stops.

test_flow.py covers the decision in isolation. This covers the driver that acts
on it: that it actually advances through pages, that it stops at Submit and
pings rather than pressing it, and that the loop cannot run away — a click that
does nothing, or a form longer than the cap, has to end the walk rather than
spin.
"""
from ajap import notify
from ajap.config import AppConfig
from ajap.deterministic import AutofillAgent

from .test_deterministic import _listing


class ScriptedBridge:
    """Answers page_state from a script and records every click attempted."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.clicks = []
        self.autofills = 0
        self.hits = {"job": 1}          # a live extension has polled at least once

    def run_command(self, name, payload=None, timeout=30.0):
        if name == "page_state":
            return dict(self.pages[0]) if self.pages else None
        if name == "autofill_now":
            self.autofills += 1
            return {"ok": True}
        if name == "click_control":
            self.clicks.append(payload["label"])
            self.pages.pop(0)          # the click navigates
            return {"clicked": True}
        return {"error": "unknown"}

    def wait_for_report(self, timeout):
        return None

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass


def _cfg(**kw):
    base = dict(enable_autofill_bridge=False, walk_pages=True,
                page_load_secs=0, autofill_wait_secs=1)
    base.update(kw)
    return AppConfig(**base)


def _page(url, controls, field_count=0, unfilled_required=0):
    return {"url": url, "controls": [{"label": c} for c in controls],
            "field_count": field_count, "unfilled_required": unfilled_required,
            "errors": []}


def _run(store, pages, monkeypatch, **cfgkw):
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    bridge = ScriptedBridge(pages)
    agent = AutofillAgent(store, _cfg(**cfgkw), bridge)
    return agent.apply(_listing()), bridge


# ------------------------------------------------------------- the happy path

def test_walks_posting_then_form_then_stops_at_submit(store, monkeypatch):
    """The whole flow: press Apply on the posting, fill and press Next, then
    find Submit and hand over without touching it."""
    result, bridge = _run(store, [
        _page("https://acme.com/jobs/1", ["Apply Now"]),
        _page("https://acme.com/jobs/1/apply", ["Back", "Next"], field_count=9),
        _page("https://acme.com/jobs/1/review", ["Submit Application"],
              field_count=3),
    ], monkeypatch)

    assert bridge.clicks == ["Apply Now", "Next"]
    assert result.status == "prepared" and result.at_submit
    assert "Submit Application" in result.reason


def test_the_form_pages_get_filled_on_the_way_through(store, monkeypatch):
    _, bridge = _run(store, [
        _page("https://acme.com/1", ["Apply"]),
        _page("https://acme.com/2", ["Next"], field_count=5),
        _page("https://acme.com/3", ["Submit"], field_count=2),
    ], monkeypatch)
    # Only pages that actually had fields.
    assert bridge.autofills == 2


def test_reaching_submit_hands_the_decision_back(store, monkeypatch):
    """The engine stops in front of Submit and names it; whether to press it
    is the controller's call, not the walk's."""
    result, bridge = _run(store, [_page("https://acme.com/1", ["Submit"],
                                        field_count=4)], monkeypatch)
    assert result.submit_label == "Submit"
    assert bridge.clicks == []


def test_a_clean_form_at_submit_is_confident(store, monkeypatch):
    """Nothing flagged, nothing empty, no blocker: the submit page itself must
    not count as one, or auto mode could never fire."""
    result, _ = _run(store, [_page("https://acme.com/1", ["Submit Application"],
                                   field_count=4)], monkeypatch)
    assert result.confident is True
    assert not [i for i in store.review_items("L1") if i["kind"] == "blocker"]


def test_a_required_field_left_empty_is_not_confident(store, monkeypatch):
    result, _ = _run(store, [_page("https://acme.com/1", ["Submit"],
                                   field_count=4, unfilled_required=1)],
                     monkeypatch)
    assert result.status == "prepared" and result.confident is False


# ------------------------------------------------------------ never submitting

def test_submit_is_never_clicked(store, monkeypatch):
    _, bridge = _run(store, [
        _page("https://acme.com/1", ["Apply"]),
        _page("https://acme.com/2", ["Submit Application", "Next"],
              field_count=6),
    ], monkeypatch)
    assert "Submit Application" not in bridge.clicks
    assert bridge.clicks == ["Apply"]


def test_apply_on_a_filled_form_is_treated_as_submit(store, monkeypatch):
    """The subtle one: same label, opposite meaning, decided by the form."""
    result, bridge = _run(store, [
        _page("https://acme.com/1", ["Apply"], field_count=15),
    ], monkeypatch)
    assert bridge.clicks == []
    assert result.status == "prepared" and result.submit_label == "Apply"


# ------------------------------------------------------------- runaway guards

def test_a_click_that_does_not_navigate_ends_the_walk(store, monkeypatch):
    """Same URL twice means the click did nothing; pressing again just loops."""
    class StuckBridge(ScriptedBridge):
        def run_command(self, name, payload=None, timeout=30.0):
            if name == "click_control":
                self.clicks.append(payload["label"])
                return {"clicked": True}      # navigates nowhere
            return super().run_command(name, payload, timeout)

    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    bridge = StuckBridge([_page("https://acme.com/1", ["Apply"])])
    result = AutofillAgent(store, _cfg(), bridge).apply(_listing())

    assert len(bridge.clicks) == 1
    assert result.status == "needs_review"
    assert "did not change" in result.reason


def test_the_page_cap_ends_a_form_that_never_finishes(store, monkeypatch):
    pages = [_page(f"https://acme.com/{i}", ["Next"], field_count=2)
             for i in range(20)]
    result, bridge = _run(store, pages, monkeypatch,
                          max_pages_per_application=3)
    assert len(bridge.clicks) == 3
    assert "page cap" in result.reason


def test_an_unreachable_first_page_falls_back_to_single_page(store, monkeypatch):
    """No answer on page one means the tab never claimed the job. Returning None
    lets apply() fall through to the old wait-for-report path rather than
    reporting a walk failure that hides the real cause."""
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    result = AutofillAgent(store, _cfg(), ScriptedBridge([])).apply(_listing())
    assert "never reported" in result.reason


def test_stop_ends_the_walk(store, monkeypatch):
    from ajap.controller import Control
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    control = Control()
    control.stopped.set()
    result = AutofillAgent(
        store, _cfg(), ScriptedBridge([_page("https://acme.com/1", ["Apply"])]),
        control=control).apply(_listing())
    assert result.status == "skipped"


def test_walking_can_be_turned_off(store, monkeypatch):
    """walk_pages=False restores the single-page behavior exactly."""
    monkeypatch.setattr(notify, "ping", lambda *a, **kw: True)
    store.upsert_listing(_listing(), "queued")
    bridge = ScriptedBridge([_page("https://acme.com/1", ["Apply"])])
    AutofillAgent(store, _cfg(walk_pages=False), bridge).apply(_listing())
    assert bridge.clicks == []


# ------------------------------------------------------------- form errors

def test_validation_errors_reach_the_review_list(store, monkeypatch):
    page = _page("https://acme.com/1", ["Submit"], field_count=4)
    page["errors"] = ["Email is required", "Phone number is invalid"]
    _run(store, [page], monkeypatch)
    questions = [i["question"] for i in store.review_items("L1")]
    assert any("Email is required" in q for q in questions)
