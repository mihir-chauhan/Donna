"""Living with open tabs: the held-tab limit, waiting, keeping awake, presence.

A filled application waits for you on its open tab. These pin what happens
around that: the cap on how many wait at once, the one digest email per
stretch of waiting, the Mac kept awake while anything is in flight, the jobs
that need you at the Mac ("at_mac" / "later"), tabs closed once a job is done,
and Request changes revising the model's answers as well as the letter.
"""
import time

from ajap import controller as controller_mod, deterministic
from ajap.agent import AgentResult
from ajap.keepawake import KeepAwake

from .pipeline_fakes import (FakeCoverLetter, FakeMailer, FakeProcess,
                             ScriptBridge, form, install, kinds, listing,
                             make_controller, posting)

A = "https://boards.greenhouse.io/acme/jobs/1111"
B = "https://boards.greenhouse.io/acme/jobs/2222"
C = "https://boards.greenhouse.io/acme/jobs/3333"


def _controller(monkeypatch, tmp_path, store, bridge=None, **cfg):
    events = []
    bridge = bridge or ScriptBridge([posting(), form()])
    ctl = make_controller(monkeypatch, tmp_path, store, bridge, events, **cfg)
    # _step waits between turns; the tests take the turns themselves.
    monkeypatch.setattr(ctl.control.stopped, "wait", lambda t=None: False)
    return ctl, bridge, events


def _park(store, ctl, lid, url):
    store.upsert_listing(listing(lid, url), "queued")
    ctl._apply_one(store, listing(lid, url))
    assert store.get_listing(lid)["status"] == "awaiting_approval"


def _status(store, lid):
    return store.get_listing(lid)["status"]


# ------------------------------------------------------------ held-tab limit

def test_past_the_limit_the_oldest_held_tab_is_closed(monkeypatch, tmp_path,
                                                      store):
    ctl, _, events = _controller(monkeypatch, tmp_path, store, max_held_tabs=2)
    _park(store, ctl, "A", A)
    _park(store, ctl, "B", B)
    assert [h["id"] for h in ctl.held_tabs(store)] == ["A", "B"]

    assert ctl._room_for_another(store) is True

    assert ctl.closed == ["1111"]
    assert [h["id"] for h in ctl.held_tabs(store)] == ["B"]
    assert _status(store, "A") == "awaiting_approval", "still waiting for you"


def test_an_approved_tab_is_never_closed_to_make_room(monkeypatch, tmp_path,
                                                      store):
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, max_held_tabs=1)
    _park(store, ctl, "A", A)
    store.save_application("A", review_state="approved")
    ctl._room_for_another(store)
    assert ctl.closed == []


def test_approving_a_closed_held_tab_reopens_and_refills_it(monkeypatch,
                                                            tmp_path, store):
    ctl, bridge, _ = _controller(monkeypatch, tmp_path, store, max_held_tabs=1)
    _park(store, ctl, "A", A)
    ctl._room_for_another(store)
    opened = []
    monkeypatch.setattr(controller_mod.browser, "open_window",
                        lambda url, **k: opened.append(url) or True)
    store.save_application("A", review_state="approved", approved_at=time.time())

    ctl._service_reviews(store)

    assert opened == [A], "reopened straight away, not probed for"
    assert _status(store, "A") == "applied"


def test_the_pause_policy_starts_nothing_new_until_a_tab_frees(
        monkeypatch, tmp_path, store):
    ctl, _, events = _controller(monkeypatch, tmp_path, store, max_held_tabs=1,
                                 held_tab_policy="pause")
    _park(store, ctl, "A", A)
    store.upsert_listing(listing("B", B), "queued")

    ctl._step(store)
    ctl._step(store)

    assert _status(store, "B") == "queued"
    assert kinds(events).count("held_limit") == 1, "announced once"
    assert ctl.closed == []

    ctl.dismiss("A")
    ctl._step(store)
    assert _status(store, "B") == "awaiting_approval"


def test_approvals_are_still_serviced_while_paused_at_the_limit(
        monkeypatch, tmp_path, store):
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, max_held_tabs=1,
                            held_tab_policy="pause")
    _park(store, ctl, "A", A)
    store.save_application("A", review_state="approved", approved_at=time.time())
    ctl._step(store)
    assert _status(store, "A") == "applied"


# ------------------------------------------------------------ waiting

def test_one_digest_per_stretch_of_waiting(monkeypatch, tmp_path, store):
    mailer = FakeMailer()
    install(monkeypatch, "mailer", mailer)
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, email_enabled=True,
                            email_mode="when_waiting")

    ctl._step(store)                     # queue empty: waiting
    ctl._step(store)
    assert mailer.digests == 1

    store.upsert_listing(listing("A", A), "queued")
    ctl._step(store)                     # works a job: the stretch is over
    ctl._step(store)                     # waiting again
    assert mailer.digests == 2


def test_waiting_out_the_pace_limit_sends_the_digest(monkeypatch, tmp_path,
                                                     store):
    mailer = FakeMailer()
    install(monkeypatch, "mailer", mailer)
    ctl, _, events = _controller(monkeypatch, tmp_path, store, email_enabled=True,
                                 email_mode="when_waiting", max_per_hour=1)
    store.log_apply_start("earlier")
    store.upsert_listing(listing("A", A), "queued")
    ctl._step(store)
    assert "pace_wait" in kinds(events) and mailer.digests == 1


def test_per_application_mode_sends_no_digest(monkeypatch, tmp_path, store):
    mailer = FakeMailer()
    install(monkeypatch, "mailer", mailer)
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, email_enabled=True)
    ctl._step(store)
    assert mailer.digests == 0


def test_a_mailer_without_digests_is_tolerated(monkeypatch, tmp_path, store):
    install(monkeypatch, "mailer", object())
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, email_enabled=True,
                            email_mode="when_waiting")
    ctl._step(store)                     # no AttributeError


# ------------------------------------------------------------ keep awake

class FakePopen:
    def __init__(self):
        self.started = []

    def __call__(self, argv, **kw):
        self.started.append(FakeProcess(argv))
        return self.started[-1]


def _awake(popen):
    return KeepAwake(popen=popen, which=lambda name: "/usr/bin/" + name, pid=42)


def test_caffeinate_is_one_managed_process():
    popen = FakePopen()
    awake = _awake(popen)
    awake.want(True)
    awake.want(True)
    assert [p.argv for p in popen.started] == [
        ["/usr/bin/caffeinate", "-i", "-m", "-s", "-w", "42"]]
    assert awake.active
    awake.want(False)
    assert not awake.active and popen.started[0].returncode is not None


def test_no_caffeinate_means_nothing_to_hold():
    popen = FakePopen()
    awake = KeepAwake(popen=popen, which=lambda name: None)
    awake.want(True)
    assert popen.started == [] and not awake.active


def test_the_mac_stays_awake_while_a_tab_is_held(monkeypatch, tmp_path, store):
    popen = FakePopen()
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, keep_awake=True)
    ctl.keep_awake = _awake(popen)

    ctl._update_keep_awake(store)
    assert not ctl.keep_awake.active, "idle, nothing held"

    _park(store, ctl, "A", A)
    ctl._update_keep_awake(store)
    assert ctl.keep_awake.active

    ctl.dismiss("A")
    ctl._update_keep_awake(store)
    assert not ctl.keep_awake.active

    _park(store, ctl, "B", B)
    ctl._update_keep_awake(store)
    ctl.shutdown()
    assert not ctl.keep_awake.active, "released on shutdown"


def test_keep_awake_off_holds_nothing(monkeypatch, tmp_path, store):
    popen = FakePopen()
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, keep_awake=False)
    ctl.keep_awake = _awake(popen)
    _park(store, ctl, "A", A)
    ctl._update_keep_awake(store)
    assert popen.started == []


# ------------------------------------------------------------ presence

def _needs_you(monkeypatch, tmp_path, store):
    """A job parked on a CAPTCHA, its tab open."""
    bridge = ScriptBridge([posting(), form(submit=None, captcha=True)],
                          replay_on_arm=False)
    ctl, bridge, events = _controller(monkeypatch, tmp_path, store, bridge)
    store.upsert_listing(listing("A", A), "queued")
    ctl._apply_one(store, listing("A", A))
    assert _status(store, "A") == "needs_review"
    store.save_application("A", review_state="none")
    return ctl, bridge, events


def test_at_the_mac_brings_the_tab_to_the_front_once(monkeypatch, tmp_path,
                                                     store):
    ctl, _, events = _needs_you(monkeypatch, tmp_path, store)
    store.save_application("A", presence="at_mac")

    ctl._service_reviews(store)
    ctl._service_reviews(store)

    assert ctl.focused == ["1111"]
    assert kinds(events).count("at_mac") == 1
    assert _status(store, "A") == "needs_review", "waits for you"


def test_at_the_mac_reopens_a_tab_that_is_gone(monkeypatch, tmp_path, store):
    ctl, bridge, _ = _needs_you(monkeypatch, tmp_path, store)
    bridge.alive = False
    opened = []
    monkeypatch.setattr(controller_mod.browser, "open_window",
                        lambda url, **k: opened.append(url) or True)
    store.save_application("A", presence="at_mac")
    ctl._service_reviews(store)
    assert opened == [A]


def test_continue_on_the_review_page_carries_the_job_on(monkeypatch, tmp_path,
                                                        store):
    from ajap import webreview
    ctl, _, _ = _needs_you(monkeypatch, tmp_path, store)
    store.save_application("A", presence="at_mac")
    ctl._service_reviews(store)
    monkeypatch.setattr(type(ctl), "is_running", property(lambda self: True))

    webreview.set_presence(store, store.application("A"), "continue")
    ctl._service_reviews(store)

    assert ctl._take(ctl._resume_q) == "A"
    assert store.application("A")["presence"] == ""


def test_later_closes_the_tab_and_moves_on(monkeypatch, tmp_path, store):
    ctl, _, _ = _needs_you(monkeypatch, tmp_path, store)
    store.save_application("A", presence="later")

    ctl._service_reviews(store)
    ctl._service_reviews(store)

    assert ctl.closed == ["1111"], "closed once"
    assert _status(store, "A") == "needs_review"
    assert store.application("A")["presence"] == "later"


def test_picking_a_later_job_up_reopens_it(monkeypatch, tmp_path, store):
    ctl, bridge, _ = _needs_you(monkeypatch, tmp_path, store)
    store.save_application("A", presence="later")
    ctl._service_reviews(store)
    opened = []
    monkeypatch.setattr(controller_mod.browser, "open_window",
                        lambda url, **k: opened.append(url) or True)
    probes = len(bridge.sent("page_state"))

    store.save_application("A", presence="")
    ctl.resume_application("A")
    ctl._step(store)

    assert opened == [A]
    assert bridge.sent("page_state")[probes:], "walked again once reopened"


# ------------------------------------------------------------ tabs close

def test_a_skipped_job_closes_its_tab(monkeypatch, tmp_path, store):
    class Closed:
        usage = {}

        def apply(self, listing, resume=False):
            return AgentResult("skipped", "the posting has closed")

    ctl, _, _ = _controller(monkeypatch, tmp_path, store)
    monkeypatch.setattr(controller_mod, "make_agent", lambda *a, **k: Closed())
    store.upsert_listing(listing("A", A), "queued")
    ctl._apply_one(store, listing("A", A))
    assert ctl.closed == ["1111"]


def test_a_stopped_job_keeps_its_tab(monkeypatch, tmp_path, store):
    class Stopped:
        usage = {}

        def apply(self, listing, resume=False):
            return AgentResult("skipped", "stopped by operator")

    ctl, _, _ = _controller(monkeypatch, tmp_path, store)
    monkeypatch.setattr(controller_mod, "make_agent", lambda *a, **k: Stopped())
    ctl.control.stopped.set()
    store.upsert_listing(listing("A", A), "queued")
    ctl._apply_one(store, listing("A", A))
    assert ctl.closed == []


def test_a_dismissed_job_closes_its_tab(monkeypatch, tmp_path, store):
    ctl, _, _ = _controller(monkeypatch, tmp_path, store)
    _park(store, ctl, "A", A)
    ctl.dismiss("A")
    assert ctl.closed == ["1111"]


# ------------------------------------------------------------ screening

def test_the_resume_naming_the_company_flags_screening_answers(
        monkeypatch, tmp_path, store):
    monkeypatch.setattr(deterministic, "load_resume_text",
                        lambda store, cfg: "Intern, Kestrel Research, 2025")
    ctl, bridge, _ = _controller(monkeypatch, tmp_path, store)
    ctl._arm(store, listing("A", A, company="Kestrel Capital Partners"))
    ctl._arm(store, listing("B", B, company="Acme"))
    assert [j["screening_note"] for j in bridge.jobs] == [
        "resume mentions Kestrel Capital Partners", ""]


# ------------------------------------------------------------ request changes

class FakeAnswerer:
    def __init__(self):
        self.asked = []

    def revise(self, field, previous, note):
        self.asked.append((field, previous, note))
        return {"answer": f"{previous} (per: {note})", "confidence": "high"}


def _with_model_answer(ctl, store):
    _park(store, ctl, "A", A)
    answers = store.application("A")["answers"]
    answers.append({"label": "Why us?", "value": "Robots.", "source": "model",
                    "flagged": True, "required": True, "type": "textarea",
                    "field": {"page": 2, "index": 0}})
    answers.append({"label": "Email", "value": "me@example.com",
                    "source": "profile", "flagged": False,
                    "field": {"page": 2, "index": 0}})
    store.save_application("A", answers=answers)


def test_request_changes_revises_flagged_model_answers(monkeypatch, tmp_path,
                                                       store):
    answerer, mailer = FakeAnswerer(), FakeMailer()
    install(monkeypatch, "coverletter", FakeCoverLetter())
    install(monkeypatch, "mailer", mailer)
    monkeypatch.setattr(deterministic, "make_answerer",
                        lambda *a, **k: answerer)
    ctl, _, events = _controller(monkeypatch, tmp_path, store,
                                 use_local_ai=True, email_enabled=True)
    _with_model_answer(ctl, store)
    store.save_application("A", review_state="changes_requested",
                           review_note="mention ROS")

    ctl._service_reviews(store)
    ctl._wait_for_revisions(10)

    app = store.application("A")
    why = next(a for a in app["answers"] if a["label"] == "Why us?")
    assert why["value"] == "Robots. (per: mention ROS)"
    assert why["flagged"] and why["revised"], "still the model's; still to write"
    assert [q[0]["label"] for q in answerer.asked] == ["Why us?"]
    assert "mention ROS" in app["cover_letter"]
    assert app["review_state"] == "pending"
    assert mailer.sent == ["A", "A"]
    assert [e for e in events if e["type"] == "awaiting_approval"][-1][
        "answers_revised"] == 1


def test_a_revised_answer_is_written_before_submitting(monkeypatch, tmp_path,
                                                       store):
    answerer = FakeAnswerer()
    install(monkeypatch, "coverletter", None)
    monkeypatch.setattr(deterministic, "make_answerer",
                        lambda *a, **k: answerer)
    bridge = ScriptBridge([posting(), form(url=A + "/apply", filled=[
        {"label": "Why us?", "value": "Robots.", "source": "model",
         "flagged": True, "required": True, "index": 0}])], replay_on_arm=False)
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, bridge,
                            use_local_ai=True)
    _park(store, ctl, "A", A)
    store.save_application("A", review_state="changes_requested",
                           review_note="shorter")
    ctl._service_reviews(store)
    ctl._wait_for_revisions(10)
    store.save_application("A", review_state="approved", approved_at=time.time())

    ctl._service_reviews(store)

    assert {"index": 0, "value": "Robots. (per: shorter)"} in bridge.sent("fill_field")
    assert _status(store, "A") == "applied"
    why = store.application("A")["answers"][0]
    assert "revised" not in why, "written, so no longer pending"


def test_when_waiting_mode_resends_as_a_digest(monkeypatch, tmp_path, store):
    mailer = FakeMailer()
    install(monkeypatch, "coverletter", FakeCoverLetter())
    install(monkeypatch, "mailer", mailer)
    ctl, _, _ = _controller(monkeypatch, tmp_path, store, email_enabled=True,
                            email_mode="when_waiting")
    _park(store, ctl, "A", A)
    sent = list(mailer.sent)
    store.save_application("A", review_state="changes_requested",
                           review_note="x")
    ctl._service_reviews(store)
    ctl._wait_for_revisions(10)
    assert mailer.digests == 1 and mailer.sent == sent
