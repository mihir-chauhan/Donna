"""AJAP hosted headlessly in the Donna daemon (donna/ajap_host.py), and the
Donna fixes that came with it: task-approval replies, draft display, the
AJAP snapshot's wording, plan-usage labels, secrets out of tracked
databases and the pre-commit check.

Nothing real is touched: no browser (the controller's browser calls are
patched as in pipeline_fakes), no Messages (FakeIO), no Claude (a fake
llm.run), every database in a temporary folder.
"""
import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import types

import pytest

from ajap import config as ajap_config, people
from ajap.config import AppConfig
from ajap.db import Store
from donna import ajap_host, brain, daemon, kb as kbmod, persons, signin, \
    style, tools
from donna.messages import FakeIO

from .pipeline_fakes import (URL, ScriptBridge, form, kinds, listing,
                             make_controller, posting)
from .test_donna import FakeLLM, FakeTasks  # noqa: F401  (fixtures below)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def fake_llm(monkeypatch):
    from donna import llm
    f = FakeLLM()
    monkeypatch.setattr(llm, "run", f.run)
    monkeypatch.setattr(llm, "text", f.text)
    return f


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "donna"))
    monkeypatch.setenv("DONNA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    return str(tmp_path / "donna")


@pytest.fixture
def donna(root, fake_llm):
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    for pid in persons.IDS:
        d.poll_person(pid)
    yield d
    d.shutdown()


def _wait(pred, secs=15.0):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


# ------------------------------------------------------------ the controller

def _hosted(monkeypatch, tmp_path, store, bridge, events, **cfg):
    """make_controller's patched world, as a HostedController."""
    base = make_controller(monkeypatch, tmp_path, store, bridge, events, **cfg)
    ctl = ajap_host.HostedController(
        client_factory=lambda: None, executor_factory=lambda: None,
        cfg=base.cfg, on_event=events.append, bridge=bridge,
        store_factory=lambda: Store(db_path=store.db_path))
    ctl.ledger = base.ledger
    return ctl


def test_hosted_controller_leaves_messages_to_donna(monkeypatch, tmp_path,
                                                    store):
    from ajap import replies
    monkeypatch.setattr(replies, "AUTO_START", True)
    monkeypatch.setattr(replies, "enabled", lambda cfg: True)
    ctl = _hosted(monkeypatch, tmp_path, store, ScriptBridge([]), [])
    ctl.start_review_service()
    try:
        assert getattr(ctl, "_messages_thread", None) is None
    finally:
        ctl.shutdown()


def test_a_target_stops_the_run_after_that_many(monkeypatch, tmp_path, store):
    events = []
    bridge = ScriptBridge([posting(), form()])
    ctl = _hosted(monkeypatch, tmp_path, store, bridge, events,
                  submit_mode="auto")
    for lid, url in (("A", URL + "?a"), ("B", "https://jobs.lever.co/acme/2"),
                     ("C", "https://jobs.lever.co/acme/3")):
        store.upsert_listing(listing(lid, url), "queued")
    ctl.set_target(2)
    ctl.start()
    assert _wait(lambda: "stopped" in kinds(events)), kinds(events)
    ctl._worker.join(5)
    statuses = sorted(store.get_listing(l)["status"] for l in "ABC")
    assert statuses == ["applied", "applied", "queued"]
    reached = [e for e in events if e["type"] == "target_reached"]
    assert reached and reached[0]["count"] == 2
    stopped = [e for e in events if e["type"] == "stopped"][-1]
    assert stopped["reason"].startswith(ajap_host.TARGET_REASON)


def test_a_failing_target_run_gives_up(monkeypatch, tmp_path, store):
    """Every job failing: the run stops after target x ATTEMPTS_PER_TARGET."""
    ctl = _hosted(monkeypatch, tmp_path, store, ScriptBridge([]), [])
    ctl.set_target(1, since=time.time() - 5)
    for i in range(3):
        store.upsert_listing(listing(f"F{i}", f"https://jobs.lever.co/x/{i}"),
                             "queued")
        store.log_apply_start(f"F{i}")
        store.set_status(f"F{i}", "failed", reason="boom")
    assert ctl.progress(store) == (0, 3)
    assert ctl._room_for_another(store) is False
    assert ctl._stop_reason.startswith(ajap_host.TARGET_REASON)
    assert "after 3 tries" in ctl._stop_reason


# ------------------------------------------------------------ the host

class Hub:
    """What the host needs from the daemon: kb and event."""

    def __init__(self, root):
        self.root = root
        self.kbs = {}
        self.events = []

    def kb(self, pid):
        if pid not in self.kbs:
            self.kbs[pid] = kbmod.KnowledgeBase(pid, self.root)
        return self.kbs[pid]

    def event(self, pid, event, fallback):
        self.events.append((pid, event, fallback))
        return [fallback]


def _household(tmp_path, **shared):
    cfg = AppConfig(engine="autofill", enable_autofill_bridge=True,
                    page_load_secs=0, autofill_wait_secs=1,
                    use_local_ai=False, cover_letter_engine="off",
                    email_enabled=False, notify_channel="email",
                    max_per_hour=0, max_per_day=0, keep_awake=False,
                    approval_warmup_count=0, watch_mode=True,
                    review_enabled=False, auto_poll=False, **shared)
    cfg.watch_mode = False            # as AjapHost.household sets it
    folks = [people.Person("me", name="Sam",
                           data_dir=str(tmp_path / "me"), bridge_port=38995,
                           chrome_profile="Profile 1"),
             people.Person("alex", name="Alex",
                           data_dir=str(tmp_path / "alex"), bridge_port=38997,
                           chrome_profile="Default")]
    for p in folks:
        with _closing(p.store()) as st:
            st.profile_set("first_name", p.name)
    return people.Household(folks, path=str(tmp_path / "people.json"),
                            explicit=True, shared=cfg)


def _closing(x):
    from contextlib import closing
    return closing(x)


def _queue(household, pid, lid, url):
    with _closing(household.require(pid).store()) as st:
        st.upsert_listing(listing(lid, url), "queued")


def _patch_browser(monkeypatch, opened=None):
    from ajap import controller as controller_mod, notify
    opened = opened if opened is not None else []
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda a: True)
    monkeypatch.setattr(controller_mod.browser, "open_url",
                        lambda *a, **k: opened.append(("url", a, k)) or True)
    monkeypatch.setattr(controller_mod.browser, "open_window",
                        lambda *a, **k: opened.append(("window", a, k)) or True)
    monkeypatch.setattr(controller_mod.browser, "close_windows_for",
                        lambda *a, **k: 1)
    monkeypatch.setattr(controller_mod.browser, "focus_tab",
                        lambda *a, **k: True)
    monkeypatch.setattr(notify, "ping", lambda *a, **k: True)
    return opened


class OkBridge(ScriptBridge):
    def __init__(self, port):
        super().__init__([posting(), form()])
        self.port = port
        self.state = types.SimpleNamespace(hits={"job": 0})
        self.started = self.stopped = 0

    def start(self):
        self.started += 1
        return True

    def stop(self):
        self.stopped += 1


@pytest.fixture
def host(tmp_path, root, monkeypatch):
    opened = _patch_browser(monkeypatch)
    household = _household(tmp_path)
    bridges = {}

    def factory(cfg, person):
        bridges[person.id] = OkBridge(cfg.autofill_port)
        return bridges[person.id]

    hub = Hub(root)
    h = ajap_host.AjapHost(hub, household=household, review_page=False,
                           discovery=False, bridge_factory=factory)
    h.opened, h.bridges, h.hub_ = opened, bridges, hub
    yield h
    h.shutdown()
    for k in hub.kbs.values():
        k.close()


def test_services_bring_up_each_persons_bridge_and_review_service(host):
    host.start_services()
    assert set(host.bridges) == {"me", "alex"}
    assert host.bridges["me"].port == 38995
    assert host.bridges["alex"].port == 38997
    for pid in ("me", "alex"):
        ctl = host.controller(pid)
        assert isinstance(ctl, ajap_host.HostedController)
        assert ctl._review_thread is not None and ctl._review_thread.is_alive()
        assert ctl.cfg.watch_mode is False          # background windows
    assert host.cfg("me").chrome_profile == "Profile 1"
    assert host.cfg("alex").chrome_profile == "Default"
    assert not host.app_open


def test_start_pause_resume_stop_by_text_and_what_is_kept(host):
    host.start_services()
    assert host.start("me").startswith("Not started: nothing is queued")
    _queue(host.household, "me", "A", URL + "?a")
    out = host.start("me", limit=5)
    assert out.startswith("Started (target 5, "), out   # 0 or 1 by now
    assert "holds every application for approval" in out
    assert host.is_running("me") and not host.is_running("alex")
    state = host._state("me")
    assert state["want"] == "running" and state["target"] == 5
    assert state["target_day"] == ajap_host._today()

    assert _wait(lambda: host.household.require("me").store()
                 .get_listing("A")["status"] == "awaiting_approval")
    # The posting opened in its own background window, on Sam's profile.
    kind, args, kw = host.opened[0]
    assert kind == "window" and kw["background"] is True
    assert kw["cfg"].chrome_profile == "Profile 1"

    assert host.pause("me").startswith("Paused")
    assert host._state("me")["want"] == "paused"
    assert "paused" in host.status("me")
    assert host.pause("me") == "Already paused."
    assert host.resume("me") == "Resumed."
    assert host._state("me")["want"] == "running"

    assert host.stop("me").startswith("Stopped")
    assert _wait(lambda: not host.is_running("me"))
    assert host._state("me")["want"] == "stopped"
    assert host.hub_.events == [], "a stop they asked for isn't news"
    assert host.stop("me") == "Not running."
    assert "Run: stopped" in host.status("me")


def test_a_run_that_stops_itself_is_texted_about(host):
    host.start_services()
    _queue(host.household, "alex", "A", URL + "?a")
    host.start("alex", limit=1)
    assert _wait(lambda: not host.is_running("alex"))
    assert _wait(lambda: host.hub_.events)
    pid, event, fallback = host.hub_.events[0]
    assert pid == "alex" and "target reached: 1 of 1" in event
    assert host._state("alex")["want"] == "stopped"


def test_autostart_picks_runs_back_up_but_not_yesterdays_target(host):
    host.start_services()
    _queue(host.household, "me", "A", URL + "?a")
    _queue(host.household, "alex", "B", URL + "?b")
    host._save("me", want="paused", target=0)
    host._save("alex", want="running", target=5,
               target_since=time.time() - 86400 * 2, target_day="2000-01-01")
    assert host.autostart() == ["me"]
    assert host.is_paused("me")
    assert not host.is_running("alex")
    assert host._state("alex")["want"] == "stopped"


def test_the_host_steps_aside_while_the_ajap_app_is_open(tmp_path, root,
                                                        monkeypatch):
    _patch_browser(monkeypatch)
    household = _household(tmp_path)
    taken = {"on": True}

    class Busy(OkBridge):
        bind_error = ("port 1 is already owned by another running copy of "
                      "AJAP. Quit that one")

        def start(self):
            return not taken["on"]

    hub = Hub(root)
    h = ajap_host.AjapHost(hub, household=household, review_page=False,
                           discovery=False,
                           bridge_factory=lambda cfg, p: Busy(cfg.autofill_port))
    try:
        h.start_services()
        assert h.app_open
        _queue(household, "me", "A", URL + "?a")
        assert "the AJAP app is open" in h.start("me")
        taken["on"] = False                       # the app was quit
        h.housekeeping(now=time.time())
        assert not h.app_open
        assert h.crew.bridge("me") is not None
        assert h.controller("me").bridge is h.crew.bridge("me")
    finally:
        h.shutdown()
        for k in hub.kbs.values():
            k.close()


def test_screen_engines_do_not_run_headless(tmp_path, root, monkeypatch):
    _patch_browser(monkeypatch)
    household = _household(tmp_path)
    household.shared_config().engine = "api"
    h = ajap_host.AjapHost(Hub(root), household=household, review_page=False,
                           discovery=False,
                           bridge_factory=lambda c, p: OkBridge(c.autofill_port))
    try:
        _queue(household, "me", "A", URL + "?a")
        assert "drives the screen" in h.start("me")
    finally:
        h.shutdown()


# ------------------------------------------------------------ tools / daemon

def test_brain_tools_drive_the_host(donna):
    calls = []

    class FakeHost:
        def start(self, pid, limit=0):
            calls.append(("start", pid, limit))
            return "Started (target 5, 0 done so far)."

        def pause(self, pid):
            calls.append(("pause", pid))
            return "Paused."

        def resume(self, pid):
            calls.append(("resume", pid))
            return "Resumed."

        def stop(self, pid):
            calls.append(("stop", pid))
            return "Stopped."

    ts = {t.name: t for t in tools.build(donna, "me")}
    out = asyncio.run(ts["ajap_start"].handler({"limit": 5}))
    assert out.get("is_error"), "no host: says so"
    donna.ajap_host = FakeHost()
    out = asyncio.run(ts["ajap_start"].handler({"limit": 5}))
    assert "Started" in out["content"][0]["text"]
    for name in ("ajap_pause", "ajap_resume", "ajap_stop"):
        asyncio.run(ts[name].handler({}))
    assert calls == [("start", "me", 5), ("pause", "me"), ("resume", "me"),
                     ("stop", "me")]
    donna.ajap_host = None
    for name in ("ajap_start", "ajap_pause", "ajap_resume", "ajap_stop"):
        assert name in brain.OWN_TOOLS


def test_ajap_replies_reach_the_hosted_controller(donna, monkeypatch):
    seen = []
    from ajap import replies
    donna.use_ajap = True
    donna.ajap_host = types.SimpleNamespace(controller=lambda pid: f"ctl-{pid}")
    monkeypatch.setattr(donna, "ajap_cfg", lambda pid: AppConfig())
    monkeypatch.setattr(donna, "_thread_store", lambda pid: object())
    monkeypatch.setattr(replies, "enabled", lambda cfg: True)
    monkeypatch.setattr(replies, "pending_items", lambda store, at=None: [1])
    monkeypatch.setattr(replies, "handle_message",
                        lambda cfg, store, m, ctl, wanted: seen.append(ctl))
    donna.ajap_first("me", {"text": "Q1 ok"}, set())
    assert seen == ["ctl-me"]
    donna.ajap_host = None


def test_daemon_starts_the_host_only_when_enabled(donna, monkeypatch):
    made = []

    class FakeHost:
        def __init__(self, hub):
            made.append(self)
            self.autostarted = False

        def start_services(self):
            pass

        def autostart(self):
            self.autostarted = True

        def shutdown(self):
            pass

    monkeypatch.setattr(ajap_host, "AjapHost", FakeHost)
    assert donna.start_ajap_host() is None          # use_ajap=False
    donna.use_ajap = True
    donna.settings.ajap_host = False
    assert donna.start_ajap_host() is None
    donna.settings.ajap_host = True
    host = donna.start_ajap_host()
    assert host is made[-1] and host.autostarted
    donna.ajap_host = None


# ------------------------------------------------------------ snapshot

def test_the_snapshot_never_says_started_and_queued(store):
    from ajap import assistant
    store.upsert_listing(listing("A", URL + "?a", company="Orbital Works"),
                         "queued")
    store.log_apply_start("A")
    store.set_status("A", "queued", reason="stopped mid-fill")
    store.upsert_listing(listing("B", "https://jobs.lever.co/halberd/1",
                                 company="Halberd"), "queued")
    store.log_apply_start("B")
    store.set_status("B", "applying")
    stopped = types.SimpleNamespace(is_running=False,
                                    control=types.SimpleNamespace(
                                        paused=threading.Event()))
    snap = assistant.snapshot(AppConfig(), store, stopped)
    assert "Orbital Works — SWE Intern: back in the queue, not applied" in snap
    assert "Halberd — SWE Intern: left mid-fill by an earlier run" in snap
    assert "Run state: stopped (not applying). Left mid-fill" in snap
    assert ": queued" not in snap and "Job being filled now" not in snap
    unknown = assistant.snapshot(AppConfig(), store, None)
    assert "Run state: not known here. Marked as mid-fill: Halberd" in unknown


# ------------------------------------------------------------ approvals

def test_approval_verdicts():
    yes = ["yes", "perfect send it 💌", "yes send it!!", "Send it.", "ok",
           "go ahead", "do it", "yep 👍"]
    no = ["no", "nope", "don't send it", "nah hold off", "not yet"]
    other = ["yes but change the subject", "what time is it",
             "send it to Maya instead", "", "who is it to?"]
    assert all(daemon.approval_verdict(t) is True for t in yes)
    assert all(daemon.approval_verdict(t) is False for t in no)
    assert all(daemon.approval_verdict(t) is None for t in other)


def _pending_task_approval(donna, fake_llm):
    donna.tasks = FakeTasks()
    fake_llm.reply = "Want me to send it?"
    aid = donna.task_request_approval("me", "t1", "send_email",
                                      "email the deck to Prof. Lee")
    assert _wait(lambda: donna.io.texts("me"))
    return aid


def test_a_yes_to_a_task_approval_is_one_clean_confirmation(donna, fake_llm):
    aid = _pending_task_approval(donna, fake_llm)
    fake_llm.reply = "Sending now.\n\nAlso I sent it again for good measure."
    before = len(fake_llm.runs)
    donna.io.say("me", "perfect send it 💌")
    donna.poll_person("me")
    # Resolved before the brain, handed to the task, never re-sent in chat.
    assert donna.tasks.resolved == [(aid, True, "perfect send it 💌")]
    assert donna.kb("me").approval(1)["state"] == "used"
    prompt = fake_llm.runs[before]["prompt"]
    assert "SYSTEM NOTE" in prompt and "YES to approval me-1" in prompt
    assert donna.io.texts("me")[-1] == "Sending now."
    assert len(donna.io.texts("me")) == 2           # the ask + one confirm
    hook = brain.make_gate_hook(donna, "me")
    denied = asyncio.run(hook({"tool_name": "mcp__caps__send_email_draft",
                               "tool_input": {"draft_id": "d1"}}, "t", None))
    reason = denied["hookSpecificOutput"]["permissionDecisionReason"]
    assert "background task t1" in reason


def test_a_no_and_a_failed_turn_still_get_one_line(donna, fake_llm):
    _pending_task_approval(donna, fake_llm)
    fake_llm.error = "boom"
    donna.io.say("me", "nope")
    donna.poll_person("me")
    assert donna.tasks.resolved[-1][1] is False
    assert donna.io.texts("me")[-1] == "Held. Nothing goes out."


def test_anything_more_than_yes_or_no_goes_to_the_brain(donna, fake_llm):
    _pending_task_approval(donna, fake_llm)
    donna.io.say("me", "yes but change the subject to Deck v2")
    donna.poll_person("me")
    assert donna.tasks.resolved == []
    assert "SYSTEM NOTE" not in fake_llm.runs[-1]["prompt"]


def _caps_with_draft(body):
    def call(pid, name, args):
        assert name == "email_read"
        return ("From: (you, draft)\nTo: lee@example.edu\nSubject: Deck\n\n"
                + body)
    return types.SimpleNamespace(call=call)


def test_a_short_draft_is_quoted_word_for_word(root, fake_llm):
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=_caps_with_draft("Hi Prof. Lee,\nDeck "
                                                   "attached.\nSam"))
    try:
        d.task_request_approval("me", "t1", "send_email",
                                "send_email_draft draft_id d1")
        assert _wait(lambda: fake_llm.runs)
        prompt = fake_llm.runs[0]["prompt"]
        assert "word for word" in prompt and "Deck attached." in prompt
        assert d.io.files == []
    finally:
        d.shutdown()


def test_a_long_draft_goes_as_a_pdf(root, fake_llm, monkeypatch):
    body = "\n".join(f"Line {i} of a long email." for i in range(12))
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=_caps_with_draft(body))
    made = []

    def fake_pdf(workspace, title, md):
        made.append((title, md))
        path = os.path.join(root, "draft.pdf")
        with open(path, "w") as fh:
            fh.write("pdf")
        return path

    monkeypatch.setattr(tools, "write_pdf", fake_pdf)
    try:
        d.task_request_approval("me", "t1", "send_email",
                                "send_email_draft draft_id d1")
        assert _wait(lambda: fake_llm.runs)
        assert made and made[0][0] == "Draft - Deck"
        assert "Line 11 of a long email." in made[0][1]
        assert d.io.files and d.io.files[0][0] == "me"
        assert "sent to them as a PDF" in fake_llm.runs[0]["prompt"]
    finally:
        d.shutdown()


# ------------------------------------------------------------ voice

def test_a_greeting_is_not_read_as_a_terse_texter():
    g = style.guide_from_stats(style.update({}, "hi"))
    assert "Very terse" not in g and "no pleasantries" not in g
    assert "personality" in g
    terse = {}
    for t in ["ok", "When is it.", "Send it.", "No.", "Tomorrow 9.", "Fine."]:
        terse = style.update(terse, t)
    assert "Very terse" in style.guide_from_stats(terse)
    assert "Donna edge" in style.guide_from_stats(terse)


def test_first_contact_and_the_ajap_glance_are_in_context(donna, tmp_path):
    ctx = brain.build_context(donna, "me", [])
    assert "FIRST CONTACT" in ctx
    cfg = AppConfig(person_id="me", data_dir=str(tmp_path / "a"))
    st = Store.for_config(cfg)
    st.upsert_listing(listing("A", URL), "queued")
    st.upsert_listing(listing("B", "https://jobs.lever.co/acme/2"), "queued")
    st.set_status("B", "awaiting_approval")
    st.close()
    donna.ajap = lambda pid: (cfg, Store.for_config(cfg))
    donna.ajap_host = types.SimpleNamespace(
        status=lambda pid: "Run: stopped. Start it with ajap_start.")
    donna.send("me", "hello")
    ctx = brain.build_context(donna, "me", [])
    assert "FIRST CONTACT" not in ctx
    assert "AJAP: 1 jobs queued, 1 waiting on them" in ctx
    assert "Run: stopped." in ctx
    donna.ajap_host = None
    system = brain.system_prompt("alex", donna.kb("alex"))
    assert "What do you need?" in system and "GREETINGS" in system
    assert "ajap_start with limit 5" in system


def test_cost_is_shown_as_plan_usage(donna, fake_llm, caplog):
    import logging
    assert brain.usage_label(0.0163) == "usage≈$0.0163 (plan)"
    caplog.set_level(logging.INFO, logger="donna.brain")
    donna.io.say("me", "hey")
    donna.poll_person("me")
    line = [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("turn for me")][0]
    assert "(plan)" in line and ", $" not in line


def test_task_status_hides_dollars(donna):
    class T(FakeTasks):
        def status(self, pid, task_id=None):
            return [{"id": "t1", "state": "done", "cost_usd": 0.43}]
    donna.tasks = T()
    ts = {t.name: t for t in tools.build(donna, "me")}
    text = asyncio.run(ts["task_status"].handler({}))["content"][0]["text"]
    assert "0.43" not in text and "cost" not in text


# ------------------------------------------------------------ secrets

def test_university_login_lives_outside_ajaps_database(tmp_path, root):
    cfg = AppConfig(person_id="me", data_dir=str(tmp_path / "me"))
    hub = types.SimpleNamespace(ajap=lambda pid: (cfg, Store.for_config(cfg)))
    creds = signin.CredStore(hub)
    creds.set("me", "samp", "hunter2!")
    path = os.path.join(root, "secrets", "me", "sso.json")
    assert json.load(open(path)) == {"username": "samp",
                                     "password": "hunter2!"}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode) == 0o700
    st = Store.for_config(cfg)
    assert not (st.get_credentials(signin.SSO_SITE) or {}).get("password")
    st.close()
    assert creds.get("me") == ("samp", "hunter2!")
    creds.forget("me")
    assert creds.get("me") is None and not os.path.exists(path)


def test_an_old_password_in_ajaps_database_is_moved_out(tmp_path, root):
    cfg = AppConfig(person_id="alex", data_dir=str(tmp_path / "mh"))
    st = Store.for_config(cfg)
    st.get_or_create_credentials(signin.SSO_SITE, "mrivera")
    st.update_credentials(signin.SSO_SITE, email="mrivera",
                          password="s3cret")
    st.close()
    hub = types.SimpleNamespace(ajap=lambda pid: (cfg, Store.for_config(cfg)))
    creds = signin.CredStore(hub)
    assert creds.get("alex") == ("mrivera", "s3cret")
    st = Store.for_config(cfg)
    row = st.get_credentials(signin.SSO_SITE)
    st.close()
    assert row["password"] == "" and row["email"] == "mrivera"
    assert creds.get("alex") == ("mrivera", "s3cret")      # from the file


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=True).stdout


def _check(repo):
    return subprocess.run([sys.executable,
                           os.path.join(ROOT, "scripts", "precommit_check.py")],
                          cwd=str(repo), capture_output=True, text=True)


def test_the_precommit_check_blocks_staged_secrets(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    db = repo / "data" / "ajap.db"
    db.parent.mkdir()
    st = Store(db_path=str(db))
    st.conn.execute("INSERT INTO boards (key, platform, token) VALUES "
                    "('greenhouse:acme', 'greenhouse', 'acme')")
    st.get_or_create_credentials("acme.wd5", "me@x.com")
    st.update_credentials("acme.wd5", password="")
    st.conn.commit()
    st.close()
    (repo / "people.json").write_text(json.dumps(
        {"people": [{"id": "me", "smtp_password": "",
                     "review_password_hash": "scrypt$abc"}]}))
    _git(repo, "add", "-A")
    ok = _check(repo)
    assert ok.returncode == 0, ok.stderr

    st = Store(db_path=str(db))
    st.update_credentials("acme.wd5", password="Hunter2!xyz")
    st.close()
    (repo / "people.json").write_text(json.dumps(
        {"people": [{"id": "me", "smtp_password": "app-pass"}]}))
    tok = repo / "data" / "donna" / "me" / "tokens" / "google.json"
    tok.parent.mkdir(parents=True)
    tok.write_text("{}")
    _git(repo, "add", "-A", "-f")
    bad = _check(repo)
    assert bad.returncode == 1
    assert "credentials.password" in bad.stderr
    assert "people[0].smtp_password" in bad.stderr
    assert "tokens/google.json" in bad.stderr
    assert "Hunter2" not in bad.stderr, "never prints the secret itself"
    # The working tree is not what's checked: unstaging clears it.
    _git(repo, "rm", "-q", "--cached", "data/ajap.db", "people.json",
         "data/donna/me/tokens/google.json")
    assert _check(repo).returncode == 0


def test_this_clone_runs_the_hook():
    hooks = subprocess.run(["git", "-C", ROOT, "config", "core.hooksPath"],
                           capture_output=True, text=True).stdout.strip()
    if hooks != ".githooks":
        pytest.skip("hooks not enabled in this clone")
    hook = os.path.join(ROOT, ".githooks", "pre-commit")
    assert os.access(hook, os.X_OK)
    assert "precommit_check.py" in open(hook).read()


# ------------------------------------------------ redo on the new code


def test_requeue_file_redoes_jobs_on_the_code_that_starts(host, tmp_path):
    """A task that fixed the walk asks for the jobs to be redone; they are
    re-queued only when the new code starts, at the front, clean, and a batch
    held on exactly those jobs no longer holds the run."""
    _queue(host.household, "me", "A", URL + "1")
    _queue(host.household, "me", "B", URL + "2")
    with _closing(host.household.require("me").store()) as st:
        ids = {"A": "A", "B": "B"}
        st.set_status(ids["A"], "needs_review", reason="apply manually")
        st.add_review_item(ids["A"], "apply manually", kind="blocker")
        st.set_status(ids["B"], "awaiting_approval", reason="filled 0 fields")
        st.save_application(ids["B"], cover_letter="Dear team", review_state="pending",
                            answers=[{"label": "x", "value": "y"}])
    host._save("me", batch={"state": "reviewing", "ids": [ids["A"], ids["B"]]})
    path = str(tmp_path / "requeue.json")
    with open(path, "w") as fh:
        json.dump({"me": [{"id": ids["A"], "url": "https://acme.wd5.myworkdayjobs.com/x/job/R1"},
                          {"id": ids["B"]}, {"id": "nope"}],
                   "stranger": [{"id": "x"}]}, fh)
    assert host.apply_requeues(path) == {"me": 2}
    assert not os.path.exists(path)                       # runs once
    assert host.apply_requeues(path) == {}
    with _closing(host.household.require("me").store()) as st:
        a_old = st.get_listing(ids["A"])
        assert a_old["status"] == "skipped"
        queued = st.queued_in_order(order="found")
        assert {q["url"] for q in queued[:2]} == {
            "https://acme.wd5.myworkdayjobs.com/x/job/R1", URL + "2"}
        b = st.application(ids["B"])
        assert b["answers"] == [] and b["review_state"] == "none"
        assert b["cover_letter"] == "Dear team"            # kept
        assert st.review_items(ids["A"]) == []
    assert host._state("me")["batch"]["state"] == "running"


def test_a_held_batch_is_not_a_run_in_the_middle_of_applying(donna):
    """Held for the person's review (or waiting on the queue), with nothing
    being filled or submitted: a core deploy may restart Donna."""
    lock = threading.RLock()
    ctl = types.SimpleNamespace(batch_hold=True, _waiting=False, _work=lock)

    class St:
        def __init__(self, busy):
            self.conn = types.SimpleNamespace(execute=lambda *a: types.SimpleNamespace(
                fetchone=lambda: [busy]))

        def close(self):
            pass

    busy = {"n": 0}
    host = types.SimpleNamespace(
        is_running=lambda pid: pid == "me", is_paused=lambda pid: False,
        _crew=types.SimpleNamespace(_existing=lambda pid: ctl),
        household=types.SimpleNamespace(
            require=lambda pid: types.SimpleNamespace(store=lambda: St(busy["n"]))))
    donna.ajap_host = host
    assert "AJAP" not in donna.idle_reason()
    busy["n"] = 1                                   # a submit in flight
    assert "AJAP" in donna.idle_reason()
    busy["n"] = 0
    ctl.batch_hold = False                          # actually applying
    assert "AJAP" in donna.idle_reason()
    ctl._waiting = True
    held = threading.Event()

    def worker():
        with lock:
            held.set()
            time.sleep(0.3)
    t = threading.Thread(target=worker)
    t.start()
    held.wait()
    assert "AJAP" in donna.idle_reason()            # a job in hand
    t.join()
    assert "AJAP" not in donna.idle_reason()
