"""Only Donna texts the owner, once every 2 hours. Agent and watchdog news
goes to her supervision inbox; her supervisor job fixes things; the digest is
the one status text."""

import json
import os
import sys
import plistlib
import subprocess
import time
import types

import pytest

from donna import proactive, settings as settingsmod, supervise
from donna._task_store import TaskStore
from tests.test_donna import fake_llm, root  # noqa: F401  (fixtures)
from tests.test_donna_quiet import donna  # noqa: F401  (fixtures)

QUIET = types.SimpleNamespace(task_updates="quiet")


# ------------------------------------------------------------------ policy
@pytest.mark.parametrize("kind,origin,mode,want", [
    ("progress", "person", "quiet", "inbox"),
    ("progress", "self", "quiet", "inbox"),
    ("done", "self", "quiet", "inbox"),
    ("done", "person", "quiet", "text"),       # the thing the owner asked for
    ("done", "person", "silent", "inbox"),
    ("failed", "person", "quiet", "inbox"),    # the supervisor retries; the digest says so
    ("question", "person", "quiet", "inbox"),  # NEEDS <OWNER> in the digest
    ("progress", "person", "live", "text"),
    ("info", "self", "quiet", "text"),         # untagged caller (old task engine)
])
def test_route(kind, origin, mode, want):
    assert supervise.route(kind, origin, "x", types.SimpleNamespace(task_updates=mode)) == want


def test_route_notice():
    assert supervise.route_notice("AJAP: 0 submitted/hour; 82 verified", s=QUIET) == "inbox"
    assert supervise.route_notice("Backup job 4:02am: 3 snapshots kept", s=QUIET) == "inbox"
    assert supervise.route_notice("Claude API spend hit today's $20 cap", s=QUIET) == "interrupt"
    assert supervise.route_notice("anything", urgent=True, s=QUIET) == "text"
    assert supervise.route_notice("x", s=types.SimpleNamespace(task_updates="live")) == "text"
    assert supervise.mode(types.SimpleNamespace(task_updates="loud")) == "quiet"


@pytest.mark.parametrize("text,bg", [
    ("Mac health: memory pressure critical", True), ("Task watch: \"X\" looks stuck", True),
    ("Donna loop: Couldn't fix", True), ("Claude Code nightly digest: 3 updates", True),
    ("Heads up: my Instagram got signed out", True), ("Pay tuition", False),
    ("Heads up: dentist at 3", False)])
def test_background_reminders(text, bg):
    assert supervise.background_reminder(text) is bg


# ------------------------------------------------------------------- inbox
def test_inbox_appends_and_drops_repeats(root):  # noqa: F811
    assert supervise.inbox("ajap", "notice", "AJAP 4:02am: 3 submitted/hour")
    assert not supervise.inbox("ajap", "notice", "AJAP 4:02am:  3 submitted/hour")
    assert supervise.inbox("ajap", "notice", "AJAP 5:02am: 4 submitted/hour")
    assert not supervise.inbox("task", "progress", "   ")
    assert [i["text"][:9] for i in supervise.read_since(0)] == ["AJAP 4:02", "AJAP 5:02"]
    assert {i["person"] for i in supervise.read_since(0)} == {"alex"}      # the owner
    assert oct(os.stat(supervise.inbox_path()).st_mode & 0o777) == "0o600"


def test_interrupt_goes_out_once(root):  # noqa: F811
    sent = []
    req = lambda a, **k: sent.append(k["text"])
    assert supervise.interrupt("site-down-x", "The site is down", request=req)
    assert not supervise.interrupt("site-down-x", "The site is down", request=req)
    assert sent == ["The site is down"]


def test_notify_requests_go_to_inbox_not_phone(root):  # noqa: F811
    sent = []
    hub = types.SimpleNamespace(send=lambda pid, text: sent.append(text) or True, settings=QUIET)
    for _ in range(3):
        proactive.request("notify", text="Backup job 4:02am: 3 snapshots kept")
    proactive.request("notify", text="AJAP: 0 submitted/hour; 82 verified queue submissions")
    proactive.request("notify", text="Claude is out: switched to Codex")
    proactive.request("notify", text="Claude API spend hit today's $20 cap ($20.10).")
    proactive.request("notify", text="Claude API spend hit today's $20 cap ($20.55).")
    proactive.request("notify", text="Status 4pm", urgent=True, source="digest")
    assert proactive.consume_requests(hub) == 8
    assert sent == ["Claude API spend hit today's $20 cap ($20.10).", "Status 4pm"]
    assert {i["source"] for i in supervise.read_since(0)} >= {"ajap", "notify"}


# ------------------------------------------------- daemon routing
def test_task_progress_and_questions_are_not_texted(donna):  # noqa: F811
    assert donna.task_notify("alex", "Ship the site: PRs are still drafts", kind="progress",
                             task_id="b5dccb87", origin="person") == "inbox"
    assert donna.task_notify("alex", "Question about X: which one?", kind="question",
                             task_id="t2", origin="person") == "inbox"
    assert donna.io.sent == []
    assert [i["kind"] for i in supervise.read_since(0)] == ["progress", "question"]
    assert any("not texted" in m["text"] for m in donna.kb("alex").recent(5))


def test_result_he_asked_for_still_texts(donna):  # noqa: F811
    assert donna.task_notify("alex", "Done: the brief is ready.", kind="done",
                             task_id="t1", origin="person") == "text"
    assert supervise.read_since(0) == []


def test_background_reminder_is_not_texted(donna, fake_llm):  # noqa: F811
    fake_llm.reply = "texted"
    donna._caps = types.SimpleNamespace(due_reminders=lambda pid, now: [
        {"id": "r1", "text": "Mac health: memory pressure critical", "due": "2026-11-04"},
        {"id": "r2", "text": "Pay tuition", "due": "2026-11-04"}] if pid == "alex" else [])
    donna.reminders_tick("alex")
    assert len(donna.io.texts("alex")) == 1          # tuition only
    assert "Pay tuition" in fake_llm.runs[0]["prompt"]
    assert [i["source"] for i in supervise.read_since(0)] == ["reminder"]


def test_proactive_urgent_goes_to_needs_not_a_text(root, monkeypatch):  # noqa: F811
    from donna import capabilities
    monkeypatch.setattr(capabilities, "call", lambda *a, **k: pytest.fail("texted"))
    st = proactive.load_state()
    proactive.urgent(st, "fail-x", "Couldn't fix \"X\" after a retry")
    [item] = supervise.read_since(0)
    assert item["kind"] == "needs" and "Couldn't fix" in item["text"]


def test_task_manager_passes_kind_and_origin(tmp_path):
    from tests.test_donna_tasks import Harness, _result

    got = []

    async def script(h, c, prompt):
        r = await c.mgr_tools(h.tm)["report_progress"].handler({"message": "Plan ready"})
        got.append(r["content"][0]["text"])
        return [_result("Created hello.txt.")]

    h = Harness(tmp_path, script)
    calls = []

    def notify(pid, text, kind="info", task_id="", origin="person"):
        calls.append((kind, origin))
        return "inbox" if kind == "progress" else "text"
    h.tm._notify = notify
    tid = h.tm.start_task("me", "general", "Make a hello file please")
    assert h.tm.wait(tid, 5)["state"] == "done"
    assert calls == [("progress", "person"), ("done", "person")]
    assert got[0].startswith("Noted for Donna")
    log = [json.loads(x) for x in open(os.path.join(h.tm.logs_dir, tid + ".jsonl"))]
    assert next(e for e in log if e["event"] == "notified")["via"] == "text"


# ---------------------------------------------------------- the supervisor
def _task(store, tid, title, state, ago=600, origin="person", last="Working", q=None, started_ago=None):
    now = time.time()
    store.insert(id=tid, person_id="alex", kind="general", title=title, brief=title, context="",
                 workspace="/tmp", folder="/tmp/x", state=state,
                 started=now - (started_ago if started_ago is not None else ago + 3600),
                 updated=now - ago, last_update=last, origin=origin, pending_question=q)


# Names the owner never wants mentioned: config (settings.never_mention), not code.
NEVER = {"alex": [r"jordan\s+doe", r"acme\s+ventures", r"(?:call|meeting)\s+(?:with\s+)?jordan\b"]}


@pytest.fixture
def world(root, tmp_path, monkeypatch):  # noqa: F811
    os.makedirs(root, exist_ok=True)
    store = TaskStore(os.path.join(root, "tasks.db"))
    from donna import engine
    monkeypatch.setattr(engine, "status", lambda: {})
    monkeypatch.setattr(supervise, "_settings", lambda: settingsmod.Settings(never_mention=NEVER))
    rec = types.SimpleNamespace(reqs=[], ints=[])
    rec.kw = dict(request=lambda a, **k: rec.reqs.append((a, k)),
                  interrupt_fn=lambda k, t: rec.ints.append((k, t)) or True)
    return types.SimpleNamespace(store=store, root=root, rec=rec)


def _tick(world, **kw):
    return supervise.tick(**{**world.rec.kw, **kw})


def test_tick_writes_a_timestamped_entry_and_compares_runs(world):
    _task(world.store, "b5dccb87", "Ship the site redesign to prod", "running")
    e1 = _tick(world)
    assert e1["run"] == 1 and e1["changes"] == ["first run"] and e1["time"]
    world.store.update("b5dccb87", state="done", updated=time.time())
    _task(world.store, "n2", "Draft the newsletter", "running")
    e2 = _tick(world)
    assert e2["run"] == 2
    assert any("b5dccb87" in c and "running -> done" in c for c in e2["changes"])
    assert any("n2" in c and "new -> running" in c for c in e2["changes"])
    lines = [json.loads(x) for x in open(os.path.join(world.root, "supervision", "supervisor.jsonl"))]
    assert [x["run"] for x in lines] == [1, 2]
    assert [t["id"] for t in lines[1]["facts"]["tasks"]] == ["n2"]
    assert lines[1]["facts"]["tasks"][0]["quiet_min"] is not None


def test_tick_counts_new_inbox_items(world):
    supervise.inbox("ajap", "notice", "AJAP: 3 submitted/hour")
    e = _tick(world)
    assert e["inbox_new"] == {"ajap": 1} and e["actions"] == []
    assert world.rec.reqs == [] and world.rec.ints == []


def test_limit_parked_task_is_woken_once(world):
    _task(world.store, "lim", "Write the brief", "running")
    os.makedirs(os.path.join(world.root, "task_logs"), exist_ok=True)
    with open(os.path.join(world.root, "task_logs", "lim.jsonl"), "w") as f:
        f.write(json.dumps({"t": 0, "event": "start"}) + "\n")
        f.write(json.dumps({"t": time.time() - 4 * 3600, "event": "limit_retry", "delay": 3600}) + "\n")
    _tick(world)
    _tick(world)
    assert [k["task_id"] for a, k in world.rec.reqs if a == "reply"] == ["lim"]


def test_expired_engine_pin_is_cleared(world, monkeypatch):
    from donna import engine
    seen = []
    monkeypatch.setattr(engine, "status", lambda: {"force": "codex", "force_until": time.time() - 10})
    monkeypatch.setattr(engine, "force", lambda to, hours=0.0, now=None: seen.append(to))
    _tick(world)
    assert seen == ["auto"]


def test_every_agent_prompt_is_kept_for_audit(world):
    os.makedirs(os.path.join(world.root, "task_logs"), exist_ok=True)
    _tick(world)                                    # cursor = now
    with open(os.path.join(world.root, "task_logs", "t9.jsonl"), "w") as f:
        f.write(json.dumps({"t": time.time(), "event": "prompt", "text": "Task from the person: do X"}) + "\n")
        f.write(json.dumps({"t": time.time(), "event": "reply", "text": "Alex adds: and Y"}) + "\n")
        f.write(json.dumps({"t": time.time(), "event": "tool", "name": "Bash"}) + "\n")
    e = _tick(world)
    assert e["prompts_logged"] == 2
    rows = [json.loads(x) for x in open(os.path.join(world.root, "supervision", "prompts.jsonl"))]
    assert [r["event"] for r in rows] == ["prompt", "reply"] and rows[0]["task"] == "t9"


# --------------------------------------------------------------- the digest
def _fill(world):
    s = world.store
    _task(s, "b5dccb87", "Ship the site redesign to prod", "running")
    _task(s, "37282298", "Job application recovery", "running")
    _task(s, "d1", "Portfolio demo polish", "done", ago=1200)
    _task(s, "w1", "Pick a poster size", "waiting_input", q="A0 or A1 for the poster?")
    _task(s, "f1", "Acme Ventures follow-up prep for Jordan Doe", "running")
    _task(s, "f2", "Prep the call with Jordan", "waiting_input", q="Jordan Doe wants Thursday?")


def _digest(world):
    return supervise.compose(cur=supervise.gather(time.time()))[0]


def test_digest_shape(world):
    _fill(world)
    supervise.inbox("ajap", "notice", "AJAP: 3 submitted/hour")
    text = _digest(world)
    lines = text.splitlines()
    assert len(lines) <= supervise.MAX_LINES and supervise.words(text) <= supervise.MAX_WORDS
    assert lines[0].startswith("Status ")
    assert lines[1].startswith("Running: BLOCKED (task w1 needs your answer).") and "2 running" in lines[1]
    assert lines[2].startswith("Finished: CONFIRMED (1 done since ") and "Portfolio demo polish" in lines[2]
    assert lines[3].startswith("Other: 1 background notices since ") and "ajap 1" in lines[3]
    assert "NEEDS ALEX: 1) " in text and "A0 or A1" in text
    assert lines[-1].startswith("CHANGED: ")
    assert not any(ch in text for ch in "*`|")
    low = text.lower()
    assert "jordan" not in low and "acme" not in low, text


def test_digest_with_nothing_going_on(world):
    text = _digest(world)
    assert "Running: NOT STARTED (no task running at " in text
    assert "Finished: NOT STARTED. 0 done, 0 failed." in text
    assert "Other: nothing new from background jobs" in text and "NEEDS ALEX: nothing." in text


def test_confirmed_only_with_evidence(world):
    _task(world.store, "b5dccb87", "Ship the site redesign to prod", "failed", ago=60)
    text = _digest(world)
    assert "Finished: CONFIRMED" not in text and "0 done, 1 failed (Ship the site)" in text


def test_needs_from_the_inbox(world):
    supervise.inbox("brightspace", "needs", "Brightspace signed Donna out: text \"brightspace\" and "
                    "forward the school code")
    supervise.inbox("ajap", "notice", "AJAP 4:02pm: 3 submitted/hour")
    text = _digest(world)
    assert "NEEDS ALEX: 1) " in text and "Brightspace signed Donna out" in text
    assert "4:02pm" not in text


@pytest.mark.parametrize("title", ["Jordan Doe intro", "Acme Ventures memo", "call with jordan",
                                   "JORDAN DOE", "J\u200bordan Doe"])
def test_digest_never_names_them(world, title):
    _task(world.store, "z", title, "waiting_input", q=title + "?")
    _task(world.store, "z2", "Site " + title, "running")
    supervise.inbox("x", "needs", title + " wants a call")
    low = _digest(world).lower()
    assert "jordan" not in low and "acme" not in low, low


def test_no_filter_without_config(world, monkeypatch):
    monkeypatch.setattr(supervise, "_settings", lambda: settingsmod.Settings(never_mention={}))
    assert not supervise.blocked("Jordan Doe intro")
    _task(world.store, "z", "Jordan Doe intro", "running")
    assert "Jordan Doe" in _digest(world)


def test_changed_since_last_digest(world, monkeypatch):
    monkeypatch.setattr(supervise, "in_window", lambda now=None: True)
    _task(world.store, "b5dccb87", "Ship the site redesign to prod", "running")
    reqs = []
    r1 = supervise.send(request=lambda a, **k: reqs.append(k) or "rid1", now=time.time() - 2 * 3600,
                        cur=supervise.gather(time.time()))
    assert r1["sent"] == "queued for the daemon" and "CHANGED: first digest." in r1["text"]
    assert supervise.digest_delivered("rid1")
    world.store.update("b5dccb87", state="done", updated=time.time())
    r2 = supervise.send(request=lambda a, **k: reqs.append(k) or "rid2", cur=supervise.gather(time.time()))
    assert "Ship the site done" in r2["text"].splitlines()[-1]
    assert all(k["urgent"] is True and k["source"] == "digest" for k in reqs) and len(reqs) == 2


def test_send_guards(world, monkeypatch):
    monkeypatch.setattr(supervise, "in_window", lambda now=None: False)
    cur = supervise.gather(time.time())
    assert supervise.send(request=lambda *a, **k: pytest.fail("night"), cur=cur)["sent"].startswith("skipped")
    assert supervise.send(dry=True, request=lambda *a, **k: pytest.fail("dry"), cur=cur)["sent"].startswith("dry")
    monkeypatch.setattr(supervise, "in_window", lambda now=None: True)
    sent = []
    supervise.send(request=lambda a, **k: sent.append(1), cur=cur)
    assert supervise.send(request=lambda a, **k: sent.append(1), cur=cur)["sent"].startswith("skipped: one")
    assert sent == [1]


def test_window_8am_to_10pm(monkeypatch):
    import datetime as dt
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(supervise, "_settings", lambda: settingsmod.Settings(quiet_tz="America/Chicago"))
    tz = ZoneInfo("America/Chicago")
    at = lambda h: dt.datetime(2026, 11, 4, h, 5, tzinfo=tz).timestamp()
    assert not supervise.in_window(at(7)) and supervise.in_window(at(8)) and supervise.in_window(at(22))
    assert not supervise.in_window(at(23)) and not supervise.in_window(at(3))


def test_launchd_jobs(tmp_path):
    d = supervise.install(repo=str(tmp_path), load=False, path=str(tmp_path / "d.plist"))
    s = supervise.install(repo=str(tmp_path), load=False, path=str(tmp_path / "s.plist"),
                          label=supervise.SUP_LABEL)
    pd, ps = plistlib.load(open(d, "rb")), plistlib.load(open(s, "rb"))
    assert pd["Label"] == "com.donna.status-digest" and pd["ProgramArguments"][-2:] == ["digest", "send"]
    assert [c["Hour"] for c in pd["StartCalendarInterval"]] == [8, 10, 12, 14, 16, 18, 20, 22]
    assert all(c["Minute"] == 0 for c in pd["StartCalendarInterval"])
    assert ps["Label"] == "com.donna.supervisor" and ps["StartInterval"] == 1200
    assert ps["ProgramArguments"][-2:] == ["supervise", "tick"]


def test_cli_dispatch(monkeypatch):
    from donna import __main__ as cli
    seen = []
    monkeypatch.setattr(supervise, "main", lambda argv: seen.append(("d", argv)) or 0)
    monkeypatch.setattr(supervise, "supervise_main", lambda argv: seen.append(("s", argv)) or 0)
    assert cli.main(["digest", "preview"]) == 0 and cli.main(["supervise", "tick"]) == 0
    assert seen == [("d", ["preview"]), ("s", ["tick"])]


def test_supervisor_is_not_run_twice_by_the_proactive_tick():
    assert all(name != "supervise" for name, _ in proactive.CHECKS)


# --------------------------------------------------------- no direct texts
def test_no_background_module_texts_the_owner_directly():
    """Every background path goes through the notify queue or the inbox; the
    only direct senders are the daemon's own replies and the digest /
    interrupts, the owner's own reminders and calls, sign-in flows they started, and
    the Instagram privacy alarm (a security risk)."""
    import re
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(supervise.__file__))), "donna")
    allowed = {"daemon.py", "proactive.py", "tools.py", "workouts.py", "calls.py", "escalate.py",
               "signin.py", "instagram.py", "messages.py", "brain.py"}
    hits = set()
    for name in os.listdir(root):
        if name.endswith(".py"):
            src = open(os.path.join(root, name)).read()
            if re.search(r"\b(?:hub|self\.hub|self\.io)\.send\(|imessage\.send_text\(", src):
                hits.add(name)
    assert hits <= allowed, hits - allowed
    ig = open(os.path.join(root, "instagram.py")).read()
    assert ig.count("hub.send(") <= 2       # the privacy alarm + the DM-send fallback


def test_watch_pings_go_to_the_inbox(root, tmp_path):  # noqa: F811
    repo = os.path.dirname(os.path.dirname(os.path.abspath(supervise.__file__)))
    data = tmp_path / "wdata"
    data.mkdir()
    db = TaskStore(str(data / "tasks.db"))
    _task(db, "stuck1", "Stuck job", "running", ago=5 * 3600)
    (data / "donna.lock").write_text(str(os.getpid()))
    env = dict(os.environ, DONNA_WATCH_DATA=str(data), DONNA_WATCH_AJAP=repo,
               DONNA_WATCH_STALL_MIN="1", DONNA_WATCH_NIGHTLY_DIR=str(tmp_path / "none"),
               DONNA_DATA_DIR=root, DONNA_WATCH_PYTHON=sys.executable)
    env.pop("DONNA_WATCH_NOTIFY", None)
    subprocess.run(["bash", os.path.join(repo, "donna", "watch", "watch.sh")], env=env, check=True, timeout=60)
    assert any("Stuck job" in i["text"] and i["source"] == "task-watch" for i in supervise.read_since(0))


# ---------------------------------------------------- round-1 QA findings
@pytest.mark.parametrize("title", ["Ｊordan Doe", "Јordan Doe", "Acme-Ventures memo", "ACME_VENTURES"])
def test_name_filter_folds_lookalikes(world, title):
    assert supervise.blocked(title)
    assert supervise.clean("Other: x\n" + title + " call\nNEEDS ALEX: nothing.") == "Other: x\nNEEDS ALEX: nothing."


def test_one_blocked_need_does_not_drop_the_others(world):
    _task(world.store, "w1", "Pick a poster size", "waiting_input", q="A0 or A1?")
    supervise.inbox("x", "needs", "Acme-Ventures wants a call")
    text = _digest(world)
    assert "A0 or A1" in text and "ventures" not in text.lower()


@pytest.mark.parametrize("text,want", [
    ("Claude API spend hit today's $20 cap ($20.10).", "interrupt"),
    ("Claude API spend is at 50% of today's $20 cap", "interrupt"),
    ("AJAP: 3 submitted/hour; $0.00 spent today", "inbox"),
    ("Training job: spent 40 min on refit", "inbox"),
    ("Back on the Claude plan (its limit reset). API spend today: $3.10", "inbox"),
    ("Claude is out (You've hit your monthly spend limit): switched to Codex", "inbox"),
    ("AJAP: payment page stuck on step 3", "inbox")])
def test_money_interrupts_are_narrow(text, want):
    assert supervise.route_notice(text, s=QUIET) == want


def test_a_failing_step_does_not_stop_the_others(world, monkeypatch):
    monkeypatch.setattr(supervise, "_act_engine", lambda *a: 1 / 0)
    _task(world.store, "lim", "Write the brief", "running")
    os.makedirs(os.path.join(world.root, "task_logs"), exist_ok=True)
    with open(os.path.join(world.root, "task_logs", "lim.jsonl"), "w") as f:
        f.write(json.dumps({"t": time.time() - 4 * 3600, "event": "limit_retry", "delay": 3600}) + "\n")
    e = _tick(world)
    assert any(a.startswith("engine step failed: ZeroDivisionError") for a in e["actions"])
    assert [k["task_id"] for a, k in world.rec.reqs if a == "reply"] == ["lim"]   # the task step still ran


def test_failing_launchd_job_is_not_texted(donna, fake_llm):  # noqa: F811
    job = {"label": "com.donna.refresh", "person": "alex", "last_exit": 4, "pid": None,
           "loaded": True, "program": "node refresh.mjs", "log": ""}
    donna.agents_tick(now=1e10, list_agents=lambda: [job])
    time.sleep(0.2)
    assert donna.io.texts("alex") == [] and fake_llm.runs == []
    [item] = supervise.read_since(0)
    assert item["source"] == "launchd" and "com.donna.refresh" in item["text"]


def test_expired_sign_in_is_a_need_not_a_text(donna, monkeypatch):  # noqa: F811
    from donna import _cap_google as g
    from donna import _cap_msgraph as ms
    monkeypatch.setattr(ms, "has_token", lambda pid: pid == "alex")
    monkeypatch.setattr(g, "has_token", lambda pid: False)

    def refresh_fails(pid, http=None):
        raise ms.GraphAuthError("Outlook sign-in expired (invalid_grant)")
    monkeypatch.setattr(ms, "access_token", refresh_fails)
    monkeypatch.setattr(donna.signin, "needed", lambda *a, **k: pytest.fail("started a sign-in text"))
    donna.signin_tick(now=10 ** 10)
    [item] = supervise.read_since(0)
    assert item["kind"] == "needs" and "Outlook sign-in expired" in item["text"]



# ------------------------------------------------ round-1 review findings
def test_digest_keeps_its_lines_through_the_daemon(root):  # noqa: F811
    sent = []
    hub = types.SimpleNamespace(send=lambda pid, text: sent.append(text) or True, settings=QUIET)
    proactive.request("notify", text="Status 4pm\nRunning: IN PROGRESS.\nFinished:  NOT STARTED.", urgent=True,
                      source="digest")
    proactive.consume_requests(hub)
    assert sent == ["Status 4pm\nRunning: IN PROGRESS.\nFinished: NOT STARTED."]


def test_needs_are_never_dropped(world, monkeypatch):
    monkeypatch.setattr(supervise, "in_window", lambda now=None: True)
    for i in range(5):
        supervise.inbox("proactive", "needs", f"Due within 24h: thing {i}")
    reqs = []
    cur = supervise.gather(time.time())
    r1 = supervise.send(request=lambda a, **k: reqs.append(k) or "rid1", cur=cur, now=time.time() - 2 * 3600)
    assert "thing 0" in r1["text"] and "+2 more in the next status." in r1["text"]
    supervise.digest_delivered("rid1")
    r2 = supervise.send(request=lambda a, **k: reqs.append(k) or "rid2",
                        cur=supervise.gather(time.time()))
    assert "thing 3" in r2["text"]               # carried forward, not lost


def test_ajap_stats_line_is_never_a_money_interrupt():
    assert supervise.route_notice("AJAP: 0 submitted/hour; Claude failing (last error: payment required)",
                                  s=QUIET) == "inbox"


# ------------------------------------------------ round-2 review findings
def test_word_cap_never_cuts_needs_or_changed(world):
    _task(world.store, "b5dccb87", "Ship the site redesign to prod", "running")
    _task(world.store, "o1", "Draft the long poster abstract", "running")
    _task(world.store, "o2", "Find more robotics internships", "running")
    _task(world.store, "w1", "Pick a poster size", "waiting_input",
          q="A0 or A1 for the poster, and should the logo go top left or top right of the title block?")
    for i in range(4):
        supervise.inbox("proactive", "needs", f"Email from Prof. Long Name {i}: PhD visit day schedule, reply "
                        "by Friday with your preferred slot and any dietary needs")
    text, cur = supervise.compose(cur=supervise.gather(time.time()))
    assert supervise.words(text) <= supervise.MAX_WORDS, text
    lines = text.splitlines()
    assert lines[-1].startswith("CHANGED:") and any(x.startswith("NEEDS ALEX: 1) ") for x in lines)
    needs = next(x for x in lines if x.startswith("NEEDS ALEX"))
    assert "more in the next status." in needs
    shown = needs.count(") ")
    assert len(cur["carry"]) == 4 - max(0, shown - 1)       # the waiting question goes first


def test_needs_dedupe_on_the_whole_text(world):
    supervise.inbox("proactive", "needs", "Email from Prof. X: PhD visit day schedule, room 101")
    supervise.inbox("proactive", "needs", "Email from Prof. X: PhD visit day schedule, room 202")
    text = _digest(world)
    assert "room 101" in text and "room 202" in text


def test_follow_up_of_the_owners_task_keeps_its_origin(root):  # noqa: F811
    started = []

    class TM:
        def start_task(self, pid, kind, brief, context="", size="small", origin="person", where=None):
            started.append(origin)
            return "t"
    hub = types.SimpleNamespace(tasks=TM(), send=lambda *a: True, settings=QUIET)
    proactive.request("start_task", brief="Fix failed task: poster", origin="person")
    proactive.request("start_task", brief="Supervisor: resume a stalled job")
    proactive.consume_requests(hub)
    assert started == ["person", "self"]


def test_stale_digest_is_dropped_not_sent_late(root, monkeypatch):  # noqa: F811
    sent = []
    hub = types.SimpleNamespace(send=lambda pid, text: sent.append(text) or True, settings=QUIET)
    mp = pytest.MonkeyPatch()
    mp.setattr(proactive.time, "time_ns", lambda: int((time.time() - 3 * 3600) * 1e9))
    proactive.request("notify", text="Status 1pm", urgent=True, source="digest")
    mp.undo()
    proactive.request("notify", text="Status 4pm", urgent=True, source="digest")
    proactive.consume_requests(hub)
    assert sent == ["Status 4pm"]


# ------------------------------------------------ round-3 review findings
def _needs_item_at(ts, text):
    """An inbox "needs" item filed at time ts."""
    supervise.inbox("proactive", "needs", text)
    p = supervise.inbox_path()
    rows = [json.loads(x) for x in open(p)]
    rows[-1]["at"] = ts
    with open(p, "w") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))


def _deliver_all(how="ok"):
    sent = []
    hub = types.SimpleNamespace(send=lambda pid, text: (how == "ok") and (sent.append(text) or True),
                                settings=QUIET)
    proactive.consume_requests(hub)
    return sent


@pytest.mark.parametrize("how", ["stale", "send_failed"])
def test_undelivered_digest_keeps_its_needs(world, monkeypatch, how):
    monkeypatch.setattr(supervise, "in_window", lambda now=None: True)
    now = time.time()
    first = supervise.send(cur=supervise.gather(now), now=now - 4 * 3600)
    _deliver_all()                                          # a delivered baseline 4h ago
    _needs_item_at(now - 150 * 60, "Couldn't fix \"Book flights\" after a retry")
    mp = pytest.MonkeyPatch()
    if how == "stale":
        mp.setattr(proactive.time, "time_ns", lambda: int((time.time() - 50 * 60) * 1e9))
    r1 = supervise.send(cur=supervise.gather(now), now=now - 100 * 60)
    mp.undo()
    assert "Book flights" in r1["text"] and first["sent"] == r1["sent"] == "queued for the daemon"
    assert _deliver_all("ok" if how == "stale" else "fail") == []      # A not delivered
    r2 = supervise.send(cur=supervise.gather(now), now=now)
    assert r2["sent"] == "queued for the daemon"
    assert "Book flights" in r2["text"], r2["text"]


def test_two_queued_digests_lose_nothing(world, monkeypatch):
    """The daemon is down from 9:55 to 12:05: A (10:00) and B (12:00) both
    wait; A goes out stale-dropped, B is delivered and still has A's items."""
    monkeypatch.setattr(supervise, "in_window", lambda now=None: True)
    now = time.time()
    supervise.send(cur=supervise.gather(now), now=now - 5 * 3600)
    _deliver_all()
    _needs_item_at(now - 150 * 60, "Email from Prof. X: reply by Friday")
    mp = pytest.MonkeyPatch()
    mp.setattr(proactive.time, "time_ns", lambda: int((time.time() - 2 * 3600) * 1e9))
    a = supervise.send(cur=supervise.gather(now), now=now - 2 * 3600)
    mp.undo()
    b = supervise.send(cur=supervise.gather(now), now=now)
    assert "Prof. X" in a["text"] and "Prof. X" in b["text"]
    sent = _deliver_all()
    assert len(sent) == 1 and "Prof. X" in sent[0]
    st = json.load(open(os.path.join(world.root, "supervision", "digest.json")))
    assert st["pending"] == {} and st["delivered"]["text"] == b["text"]


def test_cut_need_shows_an_ellipsis():
    assert supervise._item("one two three four five six seven eight nine ten eleven twelve thirteen "
                           "fourteen fifteen sixteen.").endswith("fourteen...")
    assert supervise._item("Short one.") == "Short one."
