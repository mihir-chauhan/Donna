"""Submit policy: what happens once a form is filled up to its Submit button.

Manual (the default) always waits for your approval and moves on meanwhile.
Auto submits only a fully confident application and falls back to manual for
anything less. Either way a listing becomes `applied` only after a confirmation
page is seen, or when you say you submitted it yourself — and submitting is one
authorized command, never a click the walk makes on its own.
"""
import threading
import time

from ajap import controller as controller_mod
from ajap.agent import AgentResult

from .pipeline_fakes import (FakeCoverLetter, FakeMailer, ScriptBridge, URL,
                             form, install, kinds, listing, make_controller,
                             posting)


def _status(store, lid="L1"):
    return store.get_listing(lid)["status"]


def _park(monkeypatch, tmp_path, store, bridge=None, **cfg):
    """Fill one application in manual mode and leave it awaiting approval."""
    bridge = bridge or ScriptBridge([posting(), form()], replay_on_arm=False)
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events, **cfg)
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    assert _status(store) == "awaiting_approval"
    return ctl, bridge, events


# ----------------------------------------------------------------- auto mode

def test_auto_mode_submits_a_confident_application(monkeypatch, tmp_path, store):
    events = []
    bridge = ScriptBridge([posting(), form()])
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events,
                          submit_mode="auto")
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())

    assert _status(store) == "applied"
    assert store.application("L1")["review_state"] == "submitted"
    assert bridge.authorized == [URL], "the submit is authorized for this job"
    assert bridge.sent("submit") == [{}]
    entry = ctl.ledger.entries()[0]
    assert entry["submitted"] is True
    assert kinds(events)[-2:] == ["submitting", "submitted"]


def test_auto_mode_falls_back_to_manual_when_anything_is_flagged(
        monkeypatch, tmp_path, store):
    flagged = [{"label": "Degree", "value": "BS", "source": "closest",
                "flagged": True, "required": True, "index": 0}]
    bridge = ScriptBridge([posting(), form(filled=flagged)])
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events,
                          submit_mode="auto")
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())

    assert _status(store) == "awaiting_approval"
    assert bridge.sent("submit") == []
    app = store.application("L1")
    assert app["review_state"] == "pending" and app["confident"] == 0
    assert app["answers"][0]["flagged"] is True
    parked = [e for e in events if e["type"] == "awaiting_approval"][0]
    assert parked["confident"] is False and parked["listing_id"] == "L1"


def test_auto_mode_falls_back_when_a_required_field_is_empty(
        monkeypatch, tmp_path, store):
    bridge = ScriptBridge([posting(), form(unfilled_required=1)])
    ctl = make_controller(monkeypatch, tmp_path, store, bridge,
                          submit_mode="auto")
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    assert _status(store) == "awaiting_approval"
    assert bridge.sent("submit") == []


def test_a_claude_engine_follows_the_same_policy(monkeypatch, tmp_path, store):
    """The paid engines report `prepared` at the Submit button; submitting is
    still the controller's authorized command, never the model's click."""
    from ajap.fakes import FakeExecutor
    bridge = ScriptBridge([form()])
    ctl = make_controller(monkeypatch, tmp_path, store, bridge,
                          engine="api", submit_mode="auto")
    ctl.executor_factory = FakeExecutor
    ctl.client_factory = object

    class Engine:
        usage = {}

        def apply(self, listing, resume=False):
            return AgentResult("prepared", "filled", at_submit=True,
                               confident=True)

    monkeypatch.setattr(controller_mod, "make_agent", lambda *a, **k: Engine())
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())
    assert _status(store) == "applied"
    assert bridge.authorized == [URL]


# --------------------------------------------------------------- manual mode

def test_manual_mode_parks_holds_the_tab_and_emails(monkeypatch, tmp_path, store):
    mailer = FakeMailer()
    install(monkeypatch, "mailer", mailer)
    ctl, bridge, events = _park(monkeypatch, tmp_path, store,
                                email_enabled=True)
    assert bridge.sent("submit") == []
    assert store.application("L1")["review_state"] == "pending"
    assert mailer.sent == ["L1"]
    assert ctl.closed == [], "the filled tab is held for review"
    assert ctl.ledger.entries() == [], "nothing is recorded until it is sent"
    assert "awaiting_approval" in kinds(events)


def test_without_hold_tab_the_window_is_closed(monkeypatch, tmp_path, store):
    ctl, _, _ = _park(monkeypatch, tmp_path, store, hold_tab_for_review=False)
    assert ctl.closed == ["1"]         # browser.job_key of the posting URL


def test_the_worker_moves_on_instead_of_waiting(monkeypatch, tmp_path, store):
    """No blocking hand-off: two jobs both reach awaiting_approval unattended."""
    bridge = ScriptBridge([posting(), form()])
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events)
    store.upsert_listing(listing("A", URL + "?a"), "queued")
    store.upsert_listing(listing("B", "https://jobs.lever.co/acme/2"), "queued")

    both = threading.Event()

    def watch(event):
        events.append(event)
        if sum(1 for e in events if e["type"] == "awaiting_approval") == 2:
            both.set()

    ctl.on_event = watch
    ctl.start()
    try:
        assert both.wait(15), kinds(events)
    finally:
        ctl.stop()
        ctl._worker.join(5)
    assert _status(store, "A") == _status(store, "B") == "awaiting_approval"
    assert kinds(events)[-1] == "stopped"


# ------------------------------------------------------------------ approval

def test_an_approval_submits_the_held_tab_and_marks_applied(
        monkeypatch, tmp_path, store):
    ctl, bridge, events = _park(monkeypatch, tmp_path, store)
    store.save_application("L1", review_state="approved", approved_at=time.time())

    ctl._service_reviews(store)

    assert _status(store) == "applied"
    assert store.application("L1")["review_state"] == "submitted"
    assert bridge.sent("click_control") == [{"label": "Apply"}], \
        "the held tab was used, not reopened and walked again"
    assert ctl.ledger.entries()[0]["submitted"] is True
    assert "submitted" in kinds(events)


def test_your_edits_are_applied_before_submitting(monkeypatch, tmp_path, store):
    ctl, bridge, _ = _park(monkeypatch, tmp_path, store)
    answers = store.application("L1")["answers"]
    answers[0].update(value="new@example.com", source="user")
    store.save_application("L1", answers=answers, review_state="approved",
                           approved_at=time.time())

    ctl._service_reviews(store)

    names = [n for n, _ in bridge.calls]
    fill = names.index("fill_field")
    assert bridge.calls[fill][1] == {"index": 0, "value": "new@example.com"}
    assert fill < names.index("submit")
    assert _status(store) == "applied"


def test_an_edit_on_an_earlier_page_is_never_silently_dropped(
        monkeypatch, tmp_path, store):
    """The held tab sits on the last page and this form offers no way back to
    page one, so AJAP refuses to submit rather than send the old value.
    (Going back when the form allows it: tests/test_reedit.py.)"""
    first = form(url=URL + "/p1", submit=None,
                 filled=[{"label": "Phone", "value": "1", "source": "profile",
                          "flagged": False, "required": True, "index": 0}])
    bridge = ScriptBridge([posting(), first, form()], replay_on_arm=False)
    ctl, _, events = _park(monkeypatch, tmp_path, store, bridge=bridge)
    answers = store.application("L1")["answers"]
    phone = next(a for a in answers if a["label"] == "Phone")
    phone.update(value="2", source="user")
    store.save_application("L1", answers=answers, review_state="approved",
                           approved_at=time.time())

    ctl._service_reviews(store)

    assert bridge.sent("submit") == []
    assert store.application("L1")["review_state"] == "failed"
    failed = [e for e in events if e["type"] == "submit_failed"][0]
    assert "earlier page" in failed["reason"]


def test_a_closed_tab_is_reopened_and_refilled(monkeypatch, tmp_path, store):
    ctl, bridge, _ = _park(monkeypatch, tmp_path, store)
    answers = store.application("L1")["answers"]
    answers[0].update(value="new@example.com", source="user")
    store.save_application("L1", answers=answers, review_state="approved",
                           approved_at=time.time())
    bridge.replay_on_arm = True           # re-arming finds the posting again
    opened = []
    monkeypatch.setattr(controller_mod.browser, "open_window",
                        lambda url, **k: opened.append(url) or True)

    ctl._service_reviews(store)

    assert opened == [URL]
    assert {"index": 0, "value": "new@example.com"} in bridge.sent("fill_field")
    assert _status(store) == "applied"


def test_approve_is_what_the_review_page_does(monkeypatch, tmp_path, store):
    """approve() writes the same record as the web page, and is serviced even
    with no run going."""
    ctl, _, events = _park(monkeypatch, tmp_path, store)
    done = threading.Event()
    previous = ctl.on_event
    ctl.on_event = lambda e: (previous(e), e["type"] == "submitted" and done.set())

    ctl.approve("L1")
    try:
        assert done.wait(10), kinds(events)
    finally:
        ctl.shutdown()
    app = store.application("L1")
    assert app["approved_at"] and app["review_state"] == "submitted"


def test_no_confirmation_means_not_applied(monkeypatch, tmp_path, store):
    bridge = ScriptBridge([posting(), form()], confirm=False,
                          errors_after_submit=["Phone is invalid"],
                          replay_on_arm=False)
    ctl, _, events = _park(monkeypatch, tmp_path, store, bridge=bridge)
    store.save_application("L1", review_state="approved", approved_at=time.time())

    ctl._service_reviews(store)

    assert _status(store) == "needs_review"
    assert store.application("L1")["review_state"] == "failed"
    assert ctl.ledger.entries() == []
    failed = [e for e in events if e["type"] == "submit_failed"][0]
    assert "Phone is invalid" in failed["reason"]
    blockers = [i for i in store.review_items("L1") if i["kind"] == "blocker"]
    assert any("did not go through" in i["question"] for i in blockers)


def test_a_failed_submit_is_not_retried_in_a_loop(monkeypatch, tmp_path, store):
    bridge = ScriptBridge([posting(), form()], confirm=False, replay_on_arm=False)
    ctl, _, _ = _park(monkeypatch, tmp_path, store, bridge=bridge)
    store.save_application("L1", review_state="approved", approved_at=time.time())
    ctl._service_reviews(store)
    ctl._service_reviews(store)
    assert len(bridge.sent("submit")) == 1


# ----------------------------------------------------------- request changes

def test_changes_requested_rewrites_the_letter_and_resends(
        monkeypatch, tmp_path, store):
    letters, mailer = FakeCoverLetter(), FakeMailer()
    install(monkeypatch, "coverletter", letters)
    install(monkeypatch, "mailer", mailer)
    ctl, _, events = _park(monkeypatch, tmp_path, store, email_enabled=True)
    store.save_application("L1", review_state="changes_requested",
                           review_note="mention ROS")

    ctl._service_reviews(store)
    ctl._wait_for_revisions(10)

    app = store.application("L1")
    assert letters.generated[-1]["note"] == "mention ROS"
    assert "mention ROS" in app["cover_letter"]
    assert letters.written[-1] == app["cover_letter"], "the PDF is rewritten"
    assert app["review_state"] == "pending"
    assert mailer.sent == ["L1", "L1"]           # the first recap, then again
    assert _status(store) == "awaiting_approval"
    assert [e for e in events if e["type"] == "awaiting_approval"][-1]["revised"]


def test_changes_requested_without_a_letter_module_still_settles(
        monkeypatch, tmp_path, store):
    install(monkeypatch, "coverletter", None)     # import raises ImportError
    ctl, _, _ = _park(monkeypatch, tmp_path, store)
    store.save_application("L1", review_state="changes_requested",
                           review_note="shorter")
    ctl._service_reviews(store)
    ctl._wait_for_revisions(10)
    assert store.application("L1")["review_state"] == "pending"


def test_a_slow_revision_does_not_hold_up_approvals(monkeypatch, tmp_path, store):
    """Claude can take minutes over a letter; the worker keeps going."""
    release = threading.Event()

    class SlowLetters(FakeCoverLetter):
        def generate(self, *a, **k):
            release.wait(10)
            return super().generate(*a, **k)

    install(monkeypatch, "coverletter", SlowLetters())
    ctl, _, _ = _park(monkeypatch, tmp_path, store)
    store.save_application("L1", review_state="changes_requested",
                           review_note="x")
    started = time.time()
    ctl._service_reviews(store)
    assert time.time() - started < 2
    release.set()
    ctl._wait_for_revisions(10)
    assert store.application("L1")["review_state"] == "pending"


def test_a_revised_letter_is_reattached_on_approval(monkeypatch, tmp_path, store):
    letters = FakeCoverLetter()
    install(monkeypatch, "coverletter", letters)
    page = form(file_slots=[{"label": "Cover Letter", "index": 2,
                             "kind": "cover_letter", "filled": False}])
    bridge = ScriptBridge([posting(), page], replay_on_arm=False)
    ctl, _, _ = _park(monkeypatch, tmp_path, store, bridge=bridge,
                      cover_letter_engine="claude_code")
    assert len(bridge.sent("attach_file")) == 1
    store.save_application("L1", cover_letter="An edited letter.",
                           review_state="approved", approved_at=time.time())

    ctl._service_reviews(store)

    assert len(bridge.sent("attach_file")) == 2
    names = [n for n, _ in bridge.calls]
    last_attach = max(i for i, n in enumerate(names) if n == "attach_file")
    assert last_attach < names.index("submit")
    assert _status(store) == "applied"


def test_an_unchanged_letter_is_not_reattached(monkeypatch, tmp_path, store):
    install(monkeypatch, "coverletter", FakeCoverLetter())
    page = form(file_slots=[{"label": "Cover Letter", "index": 2,
                             "kind": "cover_letter", "filled": False}])
    bridge = ScriptBridge([posting(), page], replay_on_arm=False)
    ctl, _, _ = _park(monkeypatch, tmp_path, store, bridge=bridge,
                      cover_letter_engine="claude_code")
    store.save_application("L1", review_state="approved", approved_at=time.time())
    ctl._service_reviews(store)
    assert len(bridge.sent("attach_file")) == 1


def test_an_approval_withdrawn_meanwhile_is_not_submitted(monkeypatch, tmp_path,
                                                         store):
    """The review page allows Skip after Approve; the state is read again right
    before the one click that sends anything."""
    holder = {}
    bridge = ScriptBridge([posting(), form()], replay_on_arm=False,
                          on_command=lambda n, p: (
                              n == "page_state" and holder.get("withdraw")
                              and holder["store"].save_application(
                                  "L1", review_state="none")))
    ctl, _, _ = _park(monkeypatch, tmp_path, store, bridge=bridge)
    store.save_application("L1", review_state="approved", approved_at=time.time())
    holder.update(withdraw=True, store=store)

    ctl._service_reviews(store)

    assert bridge.sent("submit") == []
    assert _status(store) == "awaiting_approval"


# ------------------------------------------------------------- by the user

def test_submitted_by_you_marks_applied_and_records_it(monkeypatch, tmp_path,
                                                      store):
    ctl, _, events = _park(monkeypatch, tmp_path, store)
    ctl.mark_submitted_by_user("L1")
    assert _status(store) == "applied"
    assert ctl.ledger.entries()[0]["submitted"] is True
    assert events[-1]["type"] == "submitted" and events[-1]["by"] == "user"


def test_dismissing_records_a_decision(monkeypatch, tmp_path, store):
    ctl, _, _ = _park(monkeypatch, tmp_path, store)
    ctl.dismiss("L1")
    assert _status(store) == "skipped"
    entry = ctl.ledger.entries()[0]
    assert entry["submitted"] is False
