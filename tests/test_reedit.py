"""Approving a multi-page application after editing an earlier page.

The held tab waits on the last page. An edit on page one has to be carried
there — Back to the page, the field found again by its label (indices change on
every render), filled, checked, then Next forward to the last page without ever
pressing Submit on the way — and only then is the application submitted. Any
doubt on the way ends it unsubmitted, with a reason you can act on.

FormBridge (tests/pipeline_fakes.py) is the form: its pages keep their values,
renumber their fields on every render, and record what a submit really sent.
"""
import time

from ajap import reedit
from ajap.reedit import Edit, label_key, pending_edits, value_stuck

from .pipeline_fakes import FormBridge, kinds, listing, make_controller

PAGES = [[("First name", "Tran"), ("Email", "me@example.com")],
         [("School", "State University"), ("Major", "Computer Science")],
         [("Gender", "Female"), ("Veteran status", "No")]]


def _park(monkeypatch, tmp_path, store, bridge, **cfg):
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events, **cfg)
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    assert store.get_listing("L1")["status"] == "awaiting_approval", kinds(events)
    return ctl, events


def _edit_and_approve(store, **edits):
    answers = store.application("L1")["answers"]
    for answer in answers:
        if answer["label"] in edits:
            answer.update(value=edits[answer["label"]], source="user",
                          flagged=False)
    store.save_application("L1", answers=answers, review_state="approved",
                           approved_at=time.time())


def _failure(events):
    return [e for e in events if e["type"] == "submit_failed"][0]["reason"]


# ------------------------------------------------------------ going back

def test_an_edit_on_page_one_is_made_from_the_last_page(monkeypatch, tmp_path,
                                                        store):
    bridge = FormBridge(PAGES, review=True)
    ctl, events = _park(monkeypatch, tmp_path, store, bridge)
    assert bridge.page == 3, "held on the review step"
    _edit_and_approve(store, **{"First name": "Sam"})

    ctl._service_reviews(store)

    assert store.get_listing("L1")["status"] == "applied", kinds(events)
    assert bridge.submissions == [{
        "First name": "Sam", "Email": "me@example.com",
        "School": "State University", "Major": "Computer Science",
        "Gender": "Female", "Veteran status": "No"}]
    # Review -> page 3 -> page 2 -> page 1, then Next three times.
    assert bridge.sent("go_back") == [{"label": "Back"}] * 3
    names = [n for n, _ in bridge.calls]
    tail = names[names.index("go_back"):]
    assert tail.count("click_control") == 3
    assert all(p == {"label": "Next"} for p in
               bridge.sent("click_control")[-3:]), "the walk never presses Submit"
    assert tail.index("fill_field") < tail.index("submit")
    answer = next(a for a in store.application("L1")["answers"]
                  if a["label"] == "First name")
    assert answer["value"] == "Sam"


def test_edits_on_several_pages_of_a_multi_url_form(monkeypatch, tmp_path,
                                                    store):
    """No Back button: the browser's history steps back through a form whose
    pages are separate URLs. Revisiting a page resets it (the site's own
    autofill), so every edit is written on arrival, not only the first."""
    bridge = FormBridge(PAGES, multi_url=True, back_label=None,
                        refill_on_visit=True)
    ctl, events = _park(monkeypatch, tmp_path, store, bridge)
    _edit_and_approve(store, **{"Email": "new@example.com", "Major": "Math"})

    ctl._service_reviews(store)

    assert bridge.submissions and bridge.submissions[0]["Email"] == "new@example.com"
    assert bridge.submissions[0]["Major"] == "Math"
    assert all(p == {"history": True} for p in bridge.sent("go_back"))
    assert store.get_listing("L1")["status"] == "applied", kinds(events)


def test_an_edit_on_the_last_page_needs_no_trip(monkeypatch, tmp_path, store):
    bridge = FormBridge(PAGES)
    ctl, _ = _park(monkeypatch, tmp_path, store, bridge)
    _edit_and_approve(store, **{"Gender": "Decline to state"})

    ctl._service_reviews(store)

    assert bridge.sent("go_back") == []
    assert bridge.submissions[0]["Gender"] == "Decline to state"


def test_a_value_that_does_not_stick_is_never_submitted(monkeypatch, tmp_path,
                                                        store):
    bridge = FormBridge(PAGES, review=True, sticky={"First name"})
    ctl, events = _park(monkeypatch, tmp_path, store, bridge)
    _edit_and_approve(store, **{"First name": "Sam"})

    ctl._service_reviews(store)

    assert bridge.submissions == [] and bridge.sent("submit") == []
    assert "did not stick" in _failure(events)
    assert store.application("L1")["review_state"] == "failed"
    assert store.get_listing("L1")["status"] == "needs_review"


def test_a_review_step_showing_something_else_blocks_the_submit(
        monkeypatch, tmp_path, store):
    class StaleReview(FormBridge):
        def run_command(self, name, payload=None, timeout=30.0):
            result = super().run_command(name, payload, timeout)
            if name == "page_text" and "Review" in (result or {}).get("text", ""):
                result = {"text": result["text"].replace("Sam", "Tran")}
            return result

    bridge = StaleReview(PAGES, review=True)
    ctl, events = _park(monkeypatch, tmp_path, store, bridge)
    _edit_and_approve(store, **{"First name": "Sam"})

    ctl._service_reviews(store)

    assert bridge.sent("submit") == []
    assert "review step shows 'Tran'" in _failure(events)


def test_no_way_back_means_no_submit(monkeypatch, tmp_path, store):
    bridge = FormBridge(PAGES, back_label=None)       # one URL, no Back button
    ctl, events = _park(monkeypatch, tmp_path, store, bridge)
    _edit_and_approve(store, **{"First name": "Sam"})

    ctl._service_reviews(store)

    assert bridge.sent("submit") == []
    assert "could not go back" in _failure(events)
    assert bridge.sent("go_back") == [], "history is never used on a one-URL form"


# ------------------------------------------------------------ tab gone

def test_a_closed_tab_is_reopened_and_every_page_refilled(monkeypatch, tmp_path,
                                                         store):
    bridge = FormBridge(PAGES, review=True)
    ctl, events = _park(monkeypatch, tmp_path, store, bridge)
    bridge.alive = False                              # you closed it
    opened = bridge.reopened
    _edit_and_approve(store, **{"First name": "Sam", "Major": "Math"})

    ctl._service_reviews(store)

    assert bridge.reopened == opened + 1
    assert bridge.submissions[0]["First name"] == "Sam"
    assert bridge.submissions[0]["Major"] == "Math"
    assert store.get_listing("L1")["status"] == "applied", kinds(events)


def test_a_refill_that_loses_an_edit_is_not_submitted(monkeypatch, tmp_path,
                                                      store):
    bridge = FormBridge(PAGES, sticky={"Major"})
    ctl, events = _park(monkeypatch, tmp_path, store, bridge)
    bridge.alive = False
    _edit_and_approve(store, **{"Major": "Math"})

    ctl._service_reviews(store)

    assert bridge.sent("submit") == []
    assert "after reopening, 'Major' holds" in _failure(events)


# ------------------------------------------------------------ tabs close

def test_the_tab_is_closed_once_submitted(monkeypatch, tmp_path, store):
    bridge = FormBridge(PAGES, review=True)
    ctl, _ = _park(monkeypatch, tmp_path, store, bridge)
    assert bridge.alive, "held open while it waits for you"
    _edit_and_approve(store)

    ctl._service_reviews(store)

    assert ctl.closed == ["1"] and bridge.alive is False, "no tab left behind"


# ------------------------------------------------------------ the pieces

def test_labels_compare_without_markers_case_or_spacing():
    assert label_key("First Name *") == label_key("first name (required)")


def test_a_reformatted_value_still_counts_as_stuck():
    assert value_stuck("2125550100", "(212) 555-0100")
    assert value_stuck("Springfield", "Springfield, Illinois, United States")
    assert not value_stuck("Sam", "Tran")
    assert not value_stuck("Yes", "")
    assert value_stuck("", "cover.pdf", kind="file")


def test_pending_edits_are_user_edits_revisions_and_a_changed_letter():
    answers = [
        {"label": "A", "value": "1", "source": "profile", "field": {"page": 1}},
        {"label": "B", "value": "2", "source": "user", "field": {"page": 1}},
        {"label": "C", "value": "3", "source": "model", "revised": True,
         "field": {"page": 2}},
        {"label": "Cover letter", "value": "old", "source": "cover_letter",
         "field": {"page": 2, "index": 4, "kind": "file"}},
        {"label": "D", "value": "4", "source": "user", "field": {"index": 3}},
    ]
    edits = pending_edits(answers, letter="new")
    assert [(e.label, e.value, e.page) for e in edits] == [
        ("B", "2", 1), ("C", "3", 2), ("Cover letter", "new", 2), ("D", "4", 2)]
    assert [e.label for e in pending_edits(answers, letter="old")] == ["B", "C", "D"]


def test_a_field_is_found_by_label_and_a_shared_label_by_index():
    edit = Edit({"label": "Phone", "field": {"page": 1, "index": 7}}, "1", 1)
    fields = [{"idx": 3, "label": "Phone"}, {"idx": 7, "label": "Phone"}]
    assert reedit.ReEditor.find(edit, fields)["idx"] == 7
    assert reedit.ReEditor.find(edit, [{"idx": 40, "label": "Phone *"}])["idx"] == 40
    assert reedit.ReEditor.find(edit, [{"idx": 7, "label": "Email"}]) is None


def test_a_page_is_recognised_by_its_recorded_labels():
    answers = [{"label": l, "field": {"page": p, "index": i}}
               for i, (l, p) in enumerate([("First name", 2), ("Email", 2),
                                           ("School", 3), ("Major", 3)])]
    editor = reedit.ReEditor(None, answers)
    assert editor.identify({"fields": [{"label": "School"}, {"label": "Major"},
                                       {"label": "Minor"}]}) == 3
    assert editor.identify({"fields": []}) is None
    assert editor.identify({"fields": [{"label": "Email"},
                                       {"label": "Major"}]}) is None, "a tie"
