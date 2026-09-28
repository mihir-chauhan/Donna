"""One application through the controller: accounts, blockers, the walk, and
what Stop / Skip / a broken worker leave behind.

The bridge is scripted (tests/pipeline_fakes.py), so each test is a page
sequence and an assertion about what was sent and recorded.
"""
import sqlite3
import threading

from ajap import claudecode
from ajap.db import Store

from .pipeline_fakes import (FakeCoverLetter, ScriptBridge, auth, form, install,
                             kinds, listing, make_controller, posting)

WORKDAY = "https://acme.wd5.myworkdayjobs.com/en-US/External/job/123"


def _status(store, lid="L1"):
    return store.get_listing(lid)["status"]


def _run_one(monkeypatch, tmp_path, store, pages, url=None, events=None,
             bridge=None, **cfg):
    bridge = bridge or ScriptBridge(pages)
    events = events if events is not None else []
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events, **cfg)
    job = listing(url=url) if url else listing()
    store.upsert_listing(job, "queued")
    ctl._apply_one(store, job)
    return ctl, bridge, events


# ------------------------------------------------------------------ accounts

def test_a_login_wall_signs_in_with_the_stored_account(monkeypatch, tmp_path,
                                                       store):
    store.profile_set("email", "me@example.com")
    ctl, bridge, _ = _run_one(monkeypatch, tmp_path, store,
                              [auth("login"), form()], url=WORKDAY)

    sent = bridge.sent("fill_login")[0]
    assert sent["mode"] == "login" and sent["email"] == "me@example.com"
    creds = store.get_credentials("myworkdayjobs.com/acme")
    assert creds["status"] == "signed_in" and creds["password"] == sent["password"]
    assert _status(store) == "awaiting_approval"
    account = [a for a in store.application("L1")["answers"]
               if a["source"] == "account"]
    assert account and account[0]["value"] == "me@example.com"


def test_a_signup_page_creates_the_account(monkeypatch, tmp_path, store):
    _run_one(monkeypatch, tmp_path, store, [auth("signup"), form()],
             url=WORKDAY, account_email="jobs@example.com")
    creds = store.get_credentials("myworkdayjobs.com/acme")
    assert creds["status"] == "created" and creds["email"] == "jobs@example.com"


def test_a_rejected_password_parks_and_is_remembered(monkeypatch, tmp_path,
                                                     store):
    # The password worked here before (AJAP made the account), and now does not.
    store.get_or_create_credentials("myworkdayjobs.com/acme", "me@example.com")
    store.update_credentials("myworkdayjobs.com/acme", status="signed_in")
    bridge = ScriptBridge([auth("login"), form()], login_ok=False)
    _run_one(monkeypatch, tmp_path, store, None, url=WORKDAY, bridge=bridge)

    assert _status(store) == "needs_review"
    assert store.get_credentials("myworkdayjobs.com/acme")["status"] == "failed"
    items = store.review_items("L1")
    assert any(i["kind"] == "login" and "sign in yourself" in i["question"]
               for i in items)
    assert len(bridge.sent("fill_login")) == 1, "a bad password is tried once"


def test_an_account_made_before_ajap_asks_for_its_password(monkeypatch, tmp_path,
                                                           store):
    # A password made up here and never used cannot be the account's (Sonor's
    # iCIMS login): it is not "rejected", the account predates AJAP.
    bridge = ScriptBridge([auth("login"), form()], login_ok=False)
    _run_one(monkeypatch, tmp_path, store, None, url=WORKDAY, bridge=bridge)

    assert _status(store) == "needs_review"
    creds = store.get_credentials("myworkdayjobs.com/acme")
    assert creds["status"] == "failed" and "before AJAP" in creds["notes"]
    items = store.review_items("L1")
    assert any(i["kind"] == "login" and "already has an account" in i["question"]
               for i in items)
    sent = bridge.sent("fill_login")
    assert len(sent) == 1 and sent[0]["prefer_signup"] is True


def test_accounts_can_be_left_to_you(monkeypatch, tmp_path, store):
    _, bridge, _ = _run_one(monkeypatch, tmp_path, store, [auth("login")],
                            url=WORKDAY, auto_accounts=False)
    assert bridge.sent("fill_login") == []
    assert _status(store) == "needs_review"


def test_a_verification_code_parks_with_the_tab_open(monkeypatch, tmp_path,
                                                     store):
    ctl, _, events = _run_one(monkeypatch, tmp_path, store,
                              [auth("signup"), auth("verify_code")],
                              url=WORKDAY)
    assert _status(store) == "needs_review"
    assert [i["kind"] for i in store.review_items("L1")] == ["verify"]
    assert ctl.closed == []
    assert "needs_review" in kinds(events)


def test_a_captcha_before_next_is_handed_to_you(monkeypatch, tmp_path, store):
    page = form(submit=None, captcha=True)
    _run_one(monkeypatch, tmp_path, store, [page])
    assert _status(store) == "needs_review"
    assert any(i["kind"] == "captcha" for i in store.review_items("L1"))


# ------------------------------------------------------------------ the walk

def test_a_single_url_form_walks_every_step(monkeypatch, tmp_path, store):
    """Workday-style single-page apps keep one URL for every step; the walk
    must compare the form, not the address."""
    url = "https://acme.com/apply"
    step = lambda label: {"label": label, "value": "x", "source": "profile",
                          "flagged": False, "required": True, "index": 0}
    pages = [form(url=url, submit=None, filled=[step("Name")]),
             form(url=url, submit=None, filled=[step("School")]),
             form(url=url, filled=[step("Essay consent")])]
    _, bridge, _ = _run_one(monkeypatch, tmp_path, store, pages)
    assert bridge.sent("click_control") == [{"label": "Next"}] * 2
    assert _status(store) == "awaiting_approval"
    labels = [a["label"] for a in store.application("L1")["answers"]]
    assert labels == ["Name", "School", "Essay consent"]


def test_a_remembered_answer_is_used_before_the_model(monkeypatch, tmp_path,
                                                      store):
    store.qa_save("Are you willing to relocate?", "Yes")
    monkeypatch.setattr(claudecode, "available", lambda: True)

    def no_model(*a, **k):
        raise AssertionError("the model must not be asked a remembered question")

    monkeypatch.setattr(claudecode, "run_text", no_model)
    page = form(unfilled=[{"label": "Are you willing to relocate?",
                           "required": True, "kind": "select",
                           "options": ["Yes", "No"], "index": 4}])
    _, bridge, _ = _run_one(monkeypatch, tmp_path, store, [page],
                            use_local_ai=True, submit_mode="auto")

    assert {"index": 4, "value": "Yes"} in bridge.sent("fill_field")
    answer = [a for a in store.application("L1")["answers"]
              if a["source"] == "qa"][0]
    assert answer["flagged"] is False
    assert _status(store) == "applied", "a Q&A answer counts as confident"


def test_model_answers_are_flagged_and_block_auto_submit(monkeypatch, tmp_path,
                                                         store):
    class Answerer:
        def answer(self, field):
            return {"answer": "I like robots.", "confidence": "high", "why": ""}

    from ajap import deterministic
    monkeypatch.setattr(deterministic.AutofillAgent, "_answerer",
                        lambda self, listing: Answerer())
    page = form(unfilled=[{"label": "Why us?", "required": True,
                           "kind": "textarea", "index": 7}])
    _, bridge, _ = _run_one(monkeypatch, tmp_path, store, [page],
                            use_local_ai=True, submit_mode="auto")

    model = [a for a in store.application("L1")["answers"]
             if a["source"] == "model"][0]
    assert model["flagged"] is True and model["field"]["index"] == 7
    assert bridge.sent("submit") == []
    assert _status(store) == "awaiting_approval"


def test_a_cover_letter_slot_gets_a_generated_letter(monkeypatch, tmp_path,
                                                     store):
    letters = FakeCoverLetter()
    install(monkeypatch, "coverletter", letters)
    page = form(file_slots=[{"label": "Resume", "index": 1, "kind": "resume",
                             "filled": True},
                            {"label": "Cover Letter", "index": 2,
                             "kind": "cover_letter", "filled": False}])
    _, bridge, _ = _run_one(monkeypatch, tmp_path, store, [posting(), page],
                            cover_letter_engine="claude_code", submit_mode="auto")

    assert letters.generated[0]["posting_text"] == "We build robots."
    assert letters.written == [letters.text]
    assert bridge.sent("attach_file") == [
        {"index": 2, "kind": "cover_letter", "listing_id": "L1"}]
    app = store.application("L1")
    assert app["cover_letter"] == letters.text
    letter = [a for a in app["answers"] if a["source"] == "cover_letter"][0]
    assert letter["flagged"] is True, "a written letter is read before it is sent"
    assert _status(store) == "awaiting_approval"


# --------------------------------------------------------- stop and skip

def test_stop_records_nothing_and_leaves_the_tab(monkeypatch, tmp_path, store):
    holder = {}

    def stop_on_click(name, payload):
        if name == "click_control":
            holder["ctl"].stop()

    bridge = ScriptBridge([posting(), form()], on_command=stop_on_click)
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events)
    holder["ctl"] = ctl
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())

    assert _status(store) == "queued", "back in the queue, not a verdict"
    assert ctl.ledger.entries() == []
    assert ctl.closed == []
    assert "stopped" in kinds(events)


def test_skip_moves_on_without_writing_the_ledger(monkeypatch, tmp_path, store):
    holder = {}
    bridge = ScriptBridge([posting(), form()], on_command=lambda n, p: (
        n == "click_control" and holder["ctl"].skip_current()))
    ctl = make_controller(monkeypatch, tmp_path, store, bridge)
    holder["ctl"] = ctl
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())

    assert _status(store) == "skipped"
    assert ctl.ledger.entries() == []
    assert not ctl.control.stopped.is_set()


def test_a_skip_before_the_extension_answers_is_not_a_halt(monkeypatch, tmp_path,
                                                           store):
    """Skip pressed while the page is still loading used to be reported as
    "extension not loaded" and halt the whole run."""
    holder = {}
    bridge = ScriptBridge([], hits={}, on_command=lambda n, p: (
        n == "page_state" and holder["ctl"].control.skip.set()))
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events)
    holder["ctl"] = ctl
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing())

    assert _status(store) == "skipped"
    assert "halted" not in kinds(events)
    assert not ctl.control.stopped.is_set()


def test_a_missing_extension_halts_the_run(monkeypatch, tmp_path, store):
    events = []
    ctl, _, _ = _run_one(monkeypatch, tmp_path, store, None, events=events,
                         bridge=ScriptBridge([], hits={}))
    assert _status(store) == "queued"
    halted = [e for e in events if e["type"] == "halted"][0]
    assert "not loaded" in halted["error"]
    assert events[-1] == {"type": "stopped", "reason": halted["error"]}


def test_continue_uses_the_held_tab(monkeypatch, tmp_path, store):
    """After you sign in by hand, Continue picks up on the open tab rather
    than opening the posting again."""
    bridge = ScriptBridge([form()], replay_on_arm=False)
    ctl = make_controller(monkeypatch, tmp_path, store, bridge)
    opened = []
    from ajap import controller as controller_mod
    monkeypatch.setattr(controller_mod.browser, "open_window",
                        lambda url, **k: opened.append(url) or True)
    store.upsert_listing(listing(), "queued")
    ctl._apply_one(store, listing(), resume=True)
    assert opened == []
    assert _status(store) == "awaiting_approval"
    assert store.applies_since(60) == 0, "a continue is not a new application"


# ------------------------------------------------------------ the worker

def test_a_failing_step_does_not_kill_the_worker(monkeypatch, tmp_path, store):
    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, ScriptBridge([]), events)
    calls = {"n": 0}
    real = Store.next_queued

    def flaky(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        if calls["n"] >= 3:
            ctl.stop(reason="test over")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Store, "next_queued", flaky)
    monkeypatch.setattr(ctl.control.stopped, "wait", lambda t=None: False)
    thread = threading.Thread(target=ctl._run)
    thread.start()
    thread.join(10)

    assert not thread.is_alive()
    errors = [e for e in events if e["type"] == "error"]
    assert errors and "database is locked" in errors[0]["message"]
    assert calls["n"] >= 3, "the worker carried on after the error"
    assert events[-1] == {"type": "stopped", "reason": "test over"}
    assert kinds(events).count("stopped") == 1


def test_a_worker_that_stops_itself_says_why(monkeypatch, tmp_path, store):
    """The paid engines' run cap ends the run from inside the worker; the GUI
    must hear "stopped" with the reason rather than show a run still going."""
    from ajap import controller as controller_mod
    from ajap.agent import AgentResult
    from ajap.fakes import FakeExecutor

    class Engine:
        usage = {}

        def apply(self, listing, resume=False):
            return AgentResult("needs_review", "left for you")

    events = []
    ctl = make_controller(monkeypatch, tmp_path, store, ScriptBridge([]), events,
                          engine="api", max_applications_per_run=1)
    ctl.executor_factory, ctl.client_factory = FakeExecutor, object
    monkeypatch.setattr(controller_mod, "make_agent", lambda *a, **k: Engine())
    store.upsert_listing(listing(), "queued")
    store.upsert_listing(listing("L2", "https://jobs.lever.co/acme/2"), "queued")
    ctl.start()
    ctl._worker.join(10)

    assert ctl.is_running is False
    assert events[-1]["type"] == "stopped"
    assert "run cap" in events[-1]["reason"]
    # One application, whichever the queue order put first; the other waits.
    assert sorted([_status(store, "L1"), _status(store, "L2")]) == \
        ["needs_review", "queued"]


def test_every_run_requeues_what_a_crash_left_applying(monkeypatch, tmp_path,
                                                       store):
    store.upsert_listing(listing(), "queued")
    store.set_status("L1", "applying")
    ctl = make_controller(monkeypatch, tmp_path, store, ScriptBridge([]))
    ctl._requeue(store)
    assert _status(store) == "queued"


# ----------------------------------------------------------- the recap

def test_uploads_already_on_the_page_are_in_the_recap(monkeypatch, tmp_path,
                                                      store):
    """Greenhouse swaps the file input for a filename chip once the page-load
    pass attaches the resume; the extension still reports that slot (with no
    index) so the recap shows what was uploaded."""
    store.save_application("L1", cover_letter="Dear Acme, ...")
    page = form(file_slots=[
        {"label": "Resume/CV*", "index": None, "kind": "resume",
         "required": True, "filled": True, "name": "Resume.pdf"},
        {"label": "Cover Letter", "index": 8, "kind": "cover_letter",
         "filled": True, "name": "Cover Letter.pdf"}])
    _, bridge, _ = _run_one(monkeypatch, tmp_path, store, [page])

    answers = {a["label"]: a for a in store.application("L1")["answers"]}
    resume = answers["Resume/CV*"]
    assert (resume["value"], resume["source"], resume["flagged"]) == \
        ("Resume.pdf", "profile", False)
    assert resume["required"] is True and resume["field"]["kind"] == "file"
    letter = answers["Cover Letter"]
    assert letter["source"] == "cover_letter"
    assert letter["value"] == "Dear Acme, ...", "compared on approval"
    assert bridge.sent("attach_file") == [], "nothing re-attached"


def test_a_model_that_times_out_leaves_the_field_for_you(monkeypatch, tmp_path,
                                                         store):
    class SlowModel:
        def answer(self, field):
            return None               # what LocalAnswerer says on a timeout

    from ajap import deterministic
    monkeypatch.setattr(deterministic.AutofillAgent, "_answerer",
                        lambda self, listing: SlowModel())
    page = form(unfilled=[{"label": "Why us?", "required": True,
                           "kind": "textarea", "index": 7}],
                unfilled_required=1)
    _run_one(monkeypatch, tmp_path, store, [page], use_local_ai=True)

    assert _status(store) == "awaiting_approval"
    items = store.review_items("L1")
    assert [(i["question"], i["kind"]) for i in items] == \
        [("Why us? (required)", "question")]


def test_a_finished_walk_files_no_page_actions_note(monkeypatch, tmp_path,
                                                    store):
    """The button list explains a walk that stopped; one that reached Submit
    has nothing to explain, and the note only padded the review."""
    _run_one(monkeypatch, tmp_path, store, [posting(), form()])
    assert store.review_items("L1") == []
    assert store.application("L1")["confident"]


def test_a_closed_posting_is_skipped_not_parked(monkeypatch, tmp_path, store):
    """Queues go stale: Lever answers a removed posting with a 404 page that
    has no form and no buttons, which used to park as "never reported"."""
    closed = {"state": {"url": "https://jobs.lever.co/acme/1", "controls": [],
                        "field_count": 0, "errors": [], "closed": True}}
    _, bridge, events = _run_one(monkeypatch, tmp_path, store, [closed])
    assert _status(store) == "skipped"
    assert "closed" in store.get_listing("L1")["status_reason"]
    assert bridge.sent("autofill_now") == [] and store.review_items("L1") == []
