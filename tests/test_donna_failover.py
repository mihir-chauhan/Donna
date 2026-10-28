"""Claude -> Codex failover (donna/engine.py, donna/codex_engine.py, llm.py).

The deterministic half of the failover: the exact limit text Claude Code
gives ("You've hit your monthly spend limit · raise it at claude.ai/...")
must never reach the owner; the same message is answered on Codex in the same
turn, with Donna's tools working through the bridge and their gates; the
monitor flips back after a probe; one text per switch.
"""
import asyncio
import json
import os
import stat
import sys
import time

import pytest
from claude_agent_sdk import HookMatcher, create_sdk_mcp_server, tool

from donna import blocklist, engine, llm

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "fake_codex.py")
MONTHLY = ("You've hit your monthly spend limit · raise it at "
           "claude.ai/settings/usage?from=cc_cli_limit_message · your weekly limit "
           "resets Oct 31 at 3pm (America/Chicago)")
WRAPPED = "ResultError: Claude Code returned an error result: " + MONTHLY + " (exit code: 1)"
API_400 = ("ResultError: Claude Code returned an error result: API Error: 400 You have reached "
           "your specified API usage limits. You will regain access on 2026-11-01 at 00:00 UTC. "
           "(exit code: 1)")


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    """Point Donna at the fake codex CLI (a shell shim, so it runs on this
    interpreter); returns the path of its call log."""
    shim = tmp_path / "codex"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FIXTURE}" "$@"\n')
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    logf = tmp_path / "codex-calls.jsonl"
    monkeypatch.delenv("DONNA_CODEX_DISABLE", raising=False)
    monkeypatch.setenv("DONNA_CODEX_BIN", str(shim))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(logf))
    return logf


def _calls(logf):
    if not logf.exists():
        return []
    return [json.loads(x) for x in logf.read_text().splitlines() if x.strip()]


def _servers(seen):
    @tool("calendar_events", "List calendar events.", {"day": str})
    async def calendar_events(args):
        seen.append(("calendar_events", args))
        return {"content": [{"type": "text", "text": "12:30pm Lunch with Sam @ the library"}]}

    @tool("ajap_status", "AJAP status.", {})
    async def ajap_status(args):
        seen.append(("ajap_status", args))
        return {"content": [{"type": "text", "text": "AJAP: running, 3 submitted today"}]}

    @tool("send_email_draft", "Send a draft.", {"draft_id": str})
    async def send_email_draft(args):
        seen.append(("SENT", args))
        return {"content": [{"type": "text", "text": "sent"}]}

    return {"donna": create_sdk_mcp_server("donna", tools=[calendar_events, ajap_status,
                                                          send_email_draft])}


def _gate(log_):
    async def hook(inp, tid, ctx):
        log_.append((inp["hook_event_name"], inp["tool_name"]))
        if "send_email" in inp["tool_name"]:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "permissionDecision": "deny",
                                           "permissionDecisionReason": "needs the person's OK"}}
        return {}
    return {"PreToolUse": [HookMatcher(matcher=None, hooks=[hook])],
            "PostToolUse": [HookMatcher(matcher=None, hooks=[hook])]}


def _claude_refuses(monkeypatch, text=MONTHLY, error=WRAPPED):
    """Claude answers the way Claude Code does at a spend limit: the notice in the text AND an error."""
    n = []

    async def fake_once(prompt, system, auth_env, **kw):
        n.append(prompt)
        r = llm.Result(text=text, error=error, duration=1.2)
        if engine.claude_out(text=text, error=error):
            r.limit = text or error
        return r
    monkeypatch.setattr(llm, "_run_once", fake_once)
    return n


# ---------------------------------------------------------------- detection
@pytest.mark.parametrize("text,error", [
    (MONTHLY, ""), ("", WRAPPED), (MONTHLY, WRAPPED), ("", API_400),
    ("You've hit your weekly limit · resets Oct 31 at 3pm (America/Chicago)", ""),
    ("Claude AI usage limit reached|1793473200", ""),
    ("", "Credit balance is too low"),
    ("Invalid API key · Please run /login", ""),
    ("", "OAuth token has expired. Please obtain a new token or refresh your existing token."),
    ("", "API Error: 401 {\"type\":\"error\",\"error\":{\"type\":\"authentication_error\"}}"),
    ("", "API Error: 429 rate_limit_error"),
])
def test_every_limit_spend_quota_auth_form_is_a_trigger(text, error):
    assert engine.claude_out(text=text, error=error)


@pytest.mark.parametrize("text", [
    "Sure, done. Your reminder is set for 3pm.",
    "You've hit your stride this week: 4 workouts done!",
    "Heads up: the Uber weekly limit on your card is $200, so I'd book the ride now. " * 3,
    "Your Claude budget report: the weekly limit resets Oct 31 at 3pm and you have used 80%. "
    "Nothing is blocked; chat and tasks keep running normally on the plan today." * 2,
])
def test_normal_replies_are_not_triggers(text):
    assert not engine.claude_out(text=text)


def test_transient_errors_retry_without_flipping():
    assert engine.soft_error(llm.Result(error="API Error: 529 overloaded_error"))
    assert not engine.claude_out(error="API Error: 529 overloaded_error")


# ------------------------------------------------------- llm.run_async routing
def test_exact_limit_text_is_answered_on_codex_in_the_same_call(fake_codex, monkeypatch):
    claude = _claude_refuses(monkeypatch)
    seen, gate = [], []
    t0 = time.monotonic()
    res = llm.run("Alex: Continue with codex\nCALL donna.calendar_events {\"day\": \"2026-10-28\"}\n"
                  "CALL donna.ajap_status {}",
                  "You are Donna.", model="claude-sonnet-5-5", mcp_servers=_servers(seen),
                  builtin_tools=["Bash"], hooks=_gate(gate), timeout=60)
    secs = time.monotonic() - t0
    assert len(claude) == 1                       # one Claude try, then Codex
    assert res.engine == "codex" and not res.error
    assert MONTHLY not in res.text and "spend limit" not in res.text
    assert "12:30pm Lunch with Sam" in res.text and "3 submitted today" in res.text
    assert [n for n, _ in res.tool_calls] == ["mcp__donna__calendar_events", "mcp__donna__ajap_status"]
    assert ("calendar_events", {"day": "2026-10-28"}) in seen
    assert ("PreToolUse", "mcp__donna__calendar_events") in gate     # the same gates ran
    assert ("PostToolUse", "mcp__donna__ajap_status") in gate
    assert "dev=True" in res.text                 # the system prompt reached Codex
    assert engine.current() == engine.CODEX
    assert secs < 20


def test_on_codex_claude_is_not_tried_at_all(fake_codex, monkeypatch):
    claude = _claude_refuses(monkeypatch)
    engine.flip_to_codex(MONTHLY, source="test")
    res = llm.run("hi", "You are Donna.", model="claude-sonnet-5-5", mcp_servers=_servers([]),
                  builtin_tools=["Bash"], timeout=60)
    assert claude == [] and res.engine == "codex" and res.text.startswith("fake codex")


def test_bulk_jobs_go_to_codex_instead_of_holding(fake_codex, monkeypatch):
    claude = _claude_refuses(monkeypatch)
    engine.flip_to_codex(MONTHLY, source="test")
    from donna import budget
    monkeypatch.setattr(budget, "limited_until", lambda: time.time() + 3600)
    out = llm.text("summarise", "sys", model="claude-sonnet-5-5", job="reflect")
    assert out.startswith("fake codex") and claude == []


def test_gate_denial_reaches_codex_and_the_tool_never_runs(fake_codex, monkeypatch):
    _claude_refuses(monkeypatch)
    seen = []
    res = llm.run("CALL donna.send_email_draft {\"draft_id\": \"d1\"}", "You are Donna.",
                  model="claude-sonnet-5-5", mcp_servers=_servers(seen), builtin_tools=["Bash"],
                  hooks=_gate([]), timeout=60)
    assert "DENIED Not allowed: needs the person's OK" in res.text
    assert not any(n == "SENT" for n, _ in seen)


def test_shell_goes_through_the_bash_gate(fake_codex, monkeypatch, tmp_path):
    _claude_refuses(monkeypatch)
    gate = []
    res = llm.run("CALL shell.bash {\"command\": \"echo hi-from-shell\"}", "You are Donna.",
                  model="claude-sonnet-5-5", mcp_servers=_servers([]), builtin_tools=["Bash"],
                  hooks=_gate(gate), cwd=str(tmp_path), timeout=60)
    assert "hi-from-shell" in res.text and ("PreToolUse", "Bash") in gate
    assert ("Bash", {"command": "echo hi-from-shell"}) in res.tool_calls


def test_codex_down_too_falls_back_and_brain_never_texts_the_notice(fake_codex, monkeypatch):
    _claude_refuses(monkeypatch)
    monkeypatch.setenv("FAKE_CODEX_FAIL", "1")
    res = llm.run("hi", "You are Donna.", model="claude-sonnet-5-5", mcp_servers=_servers([]),
                  builtin_tools=["Bash"], timeout=60)
    assert res.engine == "claude" and res.text == MONTHLY      # what Claude said
    assert engine.looks_like_notice(res.text)                 # brain.py raises on this


def test_failover_flag_off_keeps_claude_only(fake_codex, monkeypatch, tmp_path):
    from donna import settings as settingsmod
    s = settingsmod.Settings()
    s.codex_failover = False
    monkeypatch.setattr(settingsmod.Settings, "load", classmethod(lambda cls, root=None: s))
    claude = _claude_refuses(monkeypatch)
    res = llm.run("hi", "sys", model="claude-sonnet-5-5", builtin_tools=[], timeout=30)
    assert res.engine == "claude" and len(claude) == 1 and _calls(fake_codex) == []
    assert engine.current() == engine.CLAUDE


# ------------------------------------------------------------- brain guard
def test_brain_never_sends_a_raw_notice(monkeypatch, tmp_path):
    from donna import brain

    class Hub:
        settings = __import__("donna.settings", fromlist=["Settings"]).Settings()

        def kb(self, pid):
            class K:
                def set(self, *a, **k):
                    pass
            return K()

    b = brain.Brain.__new__(brain.Brain)
    b.hub, b.person_id, b.sent_now, b.last = Hub(), "alex", [], None
    monkeypatch.setattr(brain.Brain, "_options", lambda self: ({}, {}))
    monkeypatch.setattr(brain, "system_prompt", lambda pid, kb: "sys")
    monkeypatch.setattr(brain.persons, "get", lambda pid: type("P", (), {"workspace": str(tmp_path)})())
    monkeypatch.setattr(llm, "run", lambda *a, **k: llm.Result(text=MONTHLY))
    with pytest.raises(RuntimeError):
        b.turn("hello")


# ------------------------------------------------------- monitor + notices
def test_monitor_flips_back_after_a_probe_and_texts_once(monkeypatch):
    sent = []
    monkeypatch.setattr(engine, "_notify", lambda text: sent.append(text))
    t = 1_800_000_000.0
    assert engine.flip_to_codex(MONTHLY, source="t", now=t)
    assert len(sent) == 1 and "Codex" in sent[0] and "monthly spend limit" in sent[0]
    assert engine.monitor_tick(now=t + 10, prober=lambda: (False, MONTHLY), force_run=True) \
        .startswith("still out")
    assert engine.current() == engine.CODEX
    assert engine.monitor_tick(now=t + 400, prober=lambda: (True, "answered in 1.0s"),
                               force_run=True).startswith("claude answered")
    assert engine.monitor_tick(now=t + 460, prober=lambda: (True, "answered in 1.0s"),
                               force_run=True) == "back to claude"
    assert engine.current() == engine.CLAUDE
    assert len(sent) == 2 and "Claude is back" in sent[1]
    # It flaps within 6h: the switch happens, the texts don't repeat.
    assert engine.flip_to_codex(MONTHLY, now=t + 900)
    engine.flip_to_claude(now=t + 1200)
    assert len(sent) == 2
    # After 6h a new switch is texted again.
    assert engine.flip_to_codex(MONTHLY, now=t + 7 * 3600)
    assert len(sent) == 3
    st = engine.status()
    assert st["until"] and [h["to"] for h in st["history"]][-1] == "codex"


def test_monitor_flips_early_when_claude_looks_limited(monkeypatch, fake_codex):
    from donna import budget
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    monkeypatch.setattr(budget, "limited_until", lambda: time.time() + 3600)
    assert engine.monitor_tick(prober=lambda: (False, MONTHLY), force_run=True) == "flipped to codex"
    assert engine.current() == engine.CODEX


def test_monitor_probe_failing_for_other_reasons_does_not_flip(monkeypatch):
    from donna import budget
    monkeypatch.setattr(budget, "limited_until", lambda: time.time() + 3600)
    did = engine.monitor_tick(prober=lambda: (False, "timed out after 60s"), force_run=True)
    assert did.startswith("probe failed") and engine.current() == engine.CLAUDE


def test_force_pins_and_auto_unpins():
    engine.force("codex")
    assert engine.current() == engine.CODEX
    assert engine.monitor_tick(prober=lambda: (True, "ok"), force_run=True) == "forced"
    engine.force("auto")
    assert engine.current() == engine.CLAUDE


def test_state_survives_a_restart():
    engine.flip_to_codex(MONTHLY, source="t")
    path = os.path.join(engine.root(), "state.json")
    assert json.load(open(path))["engine"] == "codex"


# ------------------------------------------------------------- task runner
@pytest.fixture(autouse=True)
def _stop_managers(monkeypatch):
    """Every TaskManager a test here makes is shut down after it (parked
    tasks hold timers that would fire into the next test)."""
    from donna import tasks as tmod
    made = []
    real = tmod.TaskManager.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        made.append(self)
    monkeypatch.setattr(tmod.TaskManager, "__init__", init)
    yield
    for tm in made:
        try:
            tm.shutdown(timeout=5)
        except Exception:
            pass
    try:
        from tests.test_donna_tasks import FakeClient
        FakeClient.instances.clear()
    except Exception:
        pass
def test_task_cut_off_by_the_limit_continues_on_codex(tmp_path, monkeypatch):
    from tests.test_donna_tasks import FakeClient, Harness, _result
    monkeypatch.setattr(engine, "_notify", lambda text: None)

    async def claude_script(h, c, prompt):
        return [_result(MONTHLY, is_error=True)]

    h = Harness(tmp_path, claude_script)
    codex_prompts = []

    class FakeCodex(FakeClient):
        async def _drive(self, prompt):
            codex_prompts.append(prompt)
            from claude_agent_sdk import SystemMessage
            await self.queue.put(SystemMessage(subtype="init", data={"session_id": "codex:t-1",
                                                                     "model": "gpt"}))
            await self.queue.put(_result("Finished on Codex", sid="codex:t-1"))

    h.tm._codex_factory = lambda opts: FakeCodex(opts, None)
    tid = h.tm.start_task("alex", "general", "Write the plan please")
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", timeout=20)
    st = h.tm.store.get(tid)
    assert st["result"] == "Finished on Codex" and st["session_id"] == "codex:t-1"
    assert engine.current() == engine.CODEX
    # The Codex run was handed the brief and what Claude did (state kept).
    assert codex_prompts and "HANDOFF" in codex_prompts[0] and "Write the plan please" in codex_prompts[0]
    events = [json.loads(x) for x in open(os.path.join(h.tm.logs_dir, f"{tid}.jsonl"))]
    assert any(e["event"] == "limit_retry" and e.get("engine") == "codex" for e in events)
    assert any(e["event"] == "handoff" and e["to"] == "codex" for e in events)


# Codex's own refusal, word for word.
CODEX_OUT = ("You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to "
             "purchase more credits or try again at Nov 4th, 2026 8:34 PM.")


def _on_dead_codex(tmp_path, claude_script):
    """A task harness whose engine is pinned to Codex by hand and
    whose Codex refuses every run with its usage limit."""
    from claude_agent_sdk import SystemMessage
    from tests.test_donna_tasks import FakeClient, Harness, _result
    engine.force("codex", hours=24)
    h = Harness(tmp_path, claude_script)
    codex_prompts = []

    class DeadCodex(FakeClient):
        async def _drive(self, prompt):
            codex_prompts.append(prompt)
            await self.queue.put(SystemMessage(subtype="init", data={"session_id": "codex:t-1",
                                                                     "model": "gpt"}))
            await self.queue.put(_result(CODEX_OUT, sid="codex:t-1", is_error=True))

    h.tm._codex_factory = lambda opts: DeadCodex(opts, None)
    return h, codex_prompts


def _events(h, tid):
    return [json.loads(x) for x in open(os.path.join(h.tm.logs_dir, f"{tid}.jsonl"))]


def test_codex_reset_time_is_read_from_its_refusal():
    from donna import claude_auth, codex_engine
    import datetime as dt
    now = dt.datetime(2026, 10, 31, 12, 0, tzinfo=claude_auth._tz()).timestamp()
    at = codex_engine.reset_time(CODEX_OUT, now)
    assert dt.datetime.fromtimestamp(at, claude_auth._tz()).strftime("%Y-%m-%d %H:%M") == "2026-11-04 20:34"
    assert codex_engine.reset_time("You've hit your usage limit.", now) is None
    rel = "You've hit your usage limit. Try again in 3 days 2 hours 5 minutes."
    assert codex_engine.reset_time(rel, now) == now + 3 * 86400 + 2 * 3600 + 5 * 60
    assert codex_engine.reset_time("try again in 1 day, 4 hours and 9 minutes", now) == \
        now + 86400 + 4 * 3600 + 9 * 60
    assert codex_engine.reset_time("try again in 45 minutes", now) == now + 45 * 60


def test_claude_refused_reads_the_engine_state(monkeypatch):
    """flip_to_codex's note of Claude's refusal: limited until its stated reset, or for
    `within` seconds when none was given; a Claude call that worked since clears it."""
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    import datetime as dt
    from donna import claude_auth
    t0 = dt.datetime(2026, 10, 30, 12, 0, tzinfo=claude_auth._tz()).timestamp()
    assert engine.claude_refused(t0) == ""
    engine.flip_to_codex(MONTHLY, source="t", now=t0)          # "resets Oct 31 at 3pm"
    assert "resets" in engine.claude_refused(t0 + 6 * 3600, within=3600)   # past `within`, before reset
    from zoneinfo import ZoneInfo
    reset = dt.datetime(2026, 10, 31, 15, 0, tzinfo=ZoneInfo("America/Chicago")).timestamp()
    assert engine.claude_refused(reset + 60, within=3600) == ""
    engine.note_claude_ok(now=t0 + 7 * 3600)
    assert engine.claude_refused(t0 + 8 * 3600, within=3600) == ""         # Claude answered since


def test_claude_refused_within_window_and_failed_probe(monkeypatch):
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    t0 = time.time() - 10 * 3600
    engine.flip_to_codex("Invalid API key · Please run /login", source="t", now=t0)
    assert "min ago" in engine.claude_refused(t0 + 600, within=3600)
    assert engine.claude_refused(t0 + 3700, within=3600) == ""
    # A failed probe that was a refusal counts as a fresh one; a timeout does not.
    engine._record_probe(False, "probe failed: timed out", t0 + 4000)
    assert engine.claude_refused(t0 + 4100, within=3600) == ""
    engine._record_probe(False, "Invalid API key · Please run /login", t0 + 5000)
    assert "min ago" in engine.claude_refused(t0 + 5100, within=3600)
    engine._record_probe(True, "answered in 1.0s", t0 + 5200)
    assert engine.claude_refused(t0 + 5300, within=3600) == ""


def test_codex_out_continues_on_claude_via_the_api_key(tmp_path, monkeypatch):
    """A task pinned to Codex, Codex at its usage limit, Claude usable on the API
    key -> the task carries on on Claude in seconds (handed the log), not an hourly wait."""
    from donna import claude_auth, codex_engine
    import datetime as dt
    # This integration test uses the real clock for task scheduling. Keep its
    # refusal in the future; the parser's historical fixture is tested above
    # with an explicit reference time.
    reset_at = dt.datetime.now(claude_auth._tz()) + dt.timedelta(days=2)
    monkeypatch.setitem(globals(), "CODEX_OUT",
                        "You've hit your usage limit. Try again at "
                        + reset_at.strftime("%b %d, %Y %I:%M %p") + ".")
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    keyf = tmp_path / "fallback.env"
    keyf.write_text("ANTHROPIC_FALLBACK_API_KEY=" + "sk-" + "ant-api03-" + "Zq7" * 30 + "\n")
    monkeypatch.setenv("DONNA_CLAUDE_KEY_FILE", str(keyf))
    claude_auth.limit_hit("You've hit your weekly limit", resets_at=time.time() + 86400, source="test")
    assert claude_auth.mode(claude_auth.PERSON) == claude_auth.API
    claude_runs = []

    async def claude_script(h, c, prompt):
        from tests.test_donna_tasks import _result
        claude_runs.append((prompt, c.options))
        return [_result("Finished on Claude", sid="sess-2")]

    h, codex_prompts = _on_dead_codex(tmp_path, claude_script)
    t0 = time.time()
    tid = h.tm.start_task("alex", "general", "Write the recovery plan please")
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", timeout=20), h.tm.store.get(tid)
    assert time.time() - t0 < 15
    st = h.tm.store.get(tid)
    assert st["result"] == "Finished on Claude" and st["session_id"] == "sess-2"
    assert len(codex_prompts) == 1 and len(claude_runs) == 1
    prompt, opts = claude_runs[0]
    assert "HANDOFF" in prompt and "Write the recovery plan please" in prompt
    assert opts.resume is None and claude_auth.KEY_HELPER in (opts.settings or "")   # on the key
    events = _events(h, tid)
    sw = [e for e in events if e["event"] == "limit_retry"]
    assert len(sw) == 1 and sw[0]["engine"] == "claude" and sw[0]["delay"] == 2
    assert sw[0]["no_codex_until"] == round(codex_engine.reset_time(CODEX_OUT))
    assert any(e["event"] == "handoff" and e["to"] == "claude" for e in events)
    assert not any(e.get("delay", 0) >= 3600 or e.get("engine") == "none" for e in events)
    assert tid not in h.tm._held
    assert engine.forced() == engine.CODEX          # the hand pin is left alone
    assert tid not in h.tm._no_codex_until and tid not in h.tm._limit_counts  # forgotten when done


def test_codex_out_and_claude_not_usable_parks_as_before(tmp_path, monkeypatch):
    """Both out (plan limited, no key): no Claude run, parked for the reset as before."""
    from donna import claude_auth
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    claude_auth.limit_hit("You've hit your weekly limit", resets_at=time.time() + 86400, source="test")
    assert claude_auth.mode(claude_auth.PERSON) == claude_auth.PLAN     # no key to fall back on
    claude_runs = []

    async def claude_script(h, c, prompt):
        claude_runs.append(prompt)
        return []

    h, codex_prompts = _on_dead_codex(tmp_path, claude_script)
    tid = h.tm.start_task("alex", "general", "Write the recovery plan please")
    assert h.wait_for(lambda: tid in h.tm._held, timeout=10)
    assert h.wait_for(lambda: h.tm._rt[tid].atask.done(), timeout=10)
    st = h.tm.store.get(tid)
    assert st["state"] == "queued" and "both at their limits" in st["last_update"]
    assert len(codex_prompts) == 1 and claude_runs == []
    sw = [e for e in _events(h, tid) if e["event"] == "limit_retry"]
    assert len(sw) == 1 and sw[0]["engine"] == "none" and sw[0]["delay"] == 3600
    assert tid not in h.tm._no_codex_until


def test_after_codex_is_out_a_claude_limit_never_bounces_back_to_codex(tmp_path, monkeypatch):
    """Codex out -> Claude (the plan) -> the plan hits its limit too: it parks for Claude's
    reset, and every relaunch stays on Claude until Codex's own reset."""
    from donna import budget
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    monkeypatch.setattr(budget, "limited_until", lambda now=None: 0.0)
    claude_runs = []

    async def claude_script(h, c, prompt):
        from tests.test_donna_tasks import _result
        claude_runs.append(prompt)
        if len(claude_runs) == 1:
            return [_result(MONTHLY, sid="sess-2", is_error=True)]
        return [_result("Done on Claude", sid="sess-2")]

    h, codex_prompts = _on_dead_codex(tmp_path, claude_script)
    tid = h.tm.start_task("alex", "general", "Write the recovery plan please")
    assert h.wait_for(lambda: tid in h.tm._held, timeout=15), h.tm.store.get(tid)
    assert "resuming when it resets" in h.tm.store.get(tid)["last_update"]
    assert h.wait_for(lambda: h.tm._rt[tid].atask.done(), timeout=10)
    assert h.tm.resume_held("claude is back") == [tid]
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", timeout=10), h.tm.store.get(tid)
    assert h.tm.store.get(tid)["result"] == "Done on Claude"
    assert len(codex_prompts) == 1 and len(claude_runs) == 2      # never back on Codex
    events = _events(h, tid)
    assert [e.get("engine") for e in events if e["event"] == "limit_retry"] == ["claude", None]
    assert sum(e["event"] == "engine" for e in events) == 1        # one Codex run only
    assert engine.status()["engine"] == engine.CLAUDE   # no global flip toward the dead Codex


def test_dead_codex_then_claude_refusing_its_login_parks_not_fails(tmp_path, monkeypatch):
    """Codex out -> Claude, which then refuses with something other than the plan's limit
    (a lost login): both are out, so the task parks; it never fails."""
    from donna import budget
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    monkeypatch.setattr(budget, "limited_until", lambda now=None: 0.0)
    claude_runs = []

    async def claude_script(h, c, prompt):
        from tests.test_donna_tasks import _result
        claude_runs.append(prompt)
        return [_result("Invalid API key · Please run /login", sid="sess-2", is_error=True)]

    h, codex_prompts = _on_dead_codex(tmp_path, claude_script)
    tid = h.tm.start_task("alex", "general", "Write the recovery plan please")
    assert h.wait_for(lambda: len(claude_runs) == 1 and h.tm._rt[tid].atask.done(), timeout=15)
    st = h.tm.store.get(tid)
    assert st["state"] == "queued", st
    assert tid in h.tm._held and "both out" in st["last_update"]
    assert len(codex_prompts) == 1 and len(claude_runs) == 1
    sw = [e for e in _events(h, tid) if e["event"] == "limit_retry"]
    assert [(e["engine"], e["delay"]) for e in sw] == [("claude", 2), ("none", 3600)]
    assert not any("failed" in t for _p, t in h.notes)


# ---------------------------------------------------------------- blocklist
# Fictional names; the real list is config (settings.never_mention).
NEVER = {"alex": [r"jordan\s+doe", r"acme\s+ventures", r"\bacme\s+(?:vc|brief|prep)\b",
                  r"(?:call|meeting|chat|sync|zoom|catch-?up)\s+(?:with\s+)?jordan\b",
                  r"\b\d{1,2}(?::\d\d)?\s*(?:am|pm)\s+(?:call\s+|meeting\s+)?with\s+jordan\b"]}


def _never():
    from donna import settings as settingsmod
    return settingsmod.Settings(never_mention=NEVER)


def test_never_mention_filter_drops_the_sentence_not_the_text():
    rx = blocklist.pattern("alex", _never())
    text = ("Morning. 4:00pm call with Jordan Doe (Acme Ventures). Swim at 6 at the pool.\n"
            "- Prep the Acme brief\n- CS 101 lab at 2:30")
    out = blocklist.scrub(text, rx)
    assert "Jordan" not in out and "Acme" not in out
    assert "Swim at 6 at the pool." in out and "CS 101 lab" in out
    for ok in ("Easy run, keep a steady pace today.", "Jordan from CS 101 wants to study at 7",
               "Prof. Doe moved office hours to 3pm.", "Your goal race pace calls for 8:30 splits"):
        assert blocklist.scrub(ok, rx) == ok                # no over-blocking
    assert blocklist.scrub("4pm call with Jordan moved; also your CS 101 exam is tomorrow 8am",
                           rx) == "also your CS 101 exam is tomorrow 8am"
    assert blocklist.scrub("Prof. Jordan Doe said hi. Ok", rx) == ""    # no fragments
    facts = {"calendar": [{"title": "Call with Jordan Doe"}, {"title": "ENGL 105"}]}
    assert blocklist.drop(facts, rx) == {"calendar": [{"title": "ENGL 105"}]}
    assert blocklist.pattern("me", _never()) is None
    assert blocklist.pattern("alex") is None                # nothing configured, nothing filtered


def test_daemon_send_filters_every_text(tmp_path):
    from donna import daemon
    from donna.messages import FakeIO
    io = FakeIO()
    d = daemon.Donna(io=io, root=str(tmp_path / "d"), use_ajap=False, tasks=None, settings=_never())
    try:
        d.send("alex", "Your 4pm with Jordan is confirmed. Swim at 6.")
        d.send("alex", "Jordan Doe from Acme Ventures wrote back.")
    finally:
        d.shutdown()
    sent = [t for _p, t in io.sent]
    assert sent == ["Swim at 6."]


def test_parked_task_wakes_when_the_engine_switches(tmp_path, monkeypatch):
    """No Codex at the time: it parks until the reset; resume_held (the
    daemon calls it when the engine flips) wakes it at once."""
    from tests.test_donna_tasks import Harness, _result
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    runs = []

    async def script(h, c, prompt):
        runs.append(prompt)
        if len(runs) == 1:
            return [_result(MONTHLY, is_error=True)]
        return [_result("Done after the wake-up")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "general", "Parked task")
    assert h.wait_for(lambda: tid in h.tm._held, timeout=10)
    assert "resuming when it resets" in h.tm.store.get(tid)["last_update"]
    assert h.wait_for(lambda: h.tm._rt[tid].atask.done(), timeout=10)
    assert h.tm.resume_held("now on codex") == [tid]
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", timeout=10)
    assert len(runs) == 2 and h.tm.resume_held("again") == []


def test_call_client_streams_speech_events_and_keeps_the_thread(fake_codex, tmp_path):
    """FaceTime calls read StreamEvent text deltas (calls._stream_turn); a
    second query resumes the same Codex thread."""
    from claude_agent_sdk import ResultMessage
    from claude_agent_sdk.types import StreamEvent
    from donna.codex_engine import CodexClient

    async def go():
        c = CodexClient(system="You are Donna on a call.", kind="call", partial=True,
                        cwd=str(tmp_path), mcp_servers=_servers([]))
        got = []
        async with c:
            for said in ("hello", "CALL donna.calendar_events {\"day\": \"today\"}"):
                await c.query(said)
                async for m in c.receive_response():
                    got.append(m)
        return c, got
    c, got = asyncio.run(go())
    deltas = [m.event["delta"]["text"] for m in got if isinstance(m, StreamEvent)
              and m.event.get("type") == "content_block_delta"]
    assert len(deltas) == 2 and "12:30pm Lunch with Sam" in deltas[1]
    assert sum(isinstance(m, ResultMessage) for m in got) == 2
    argvs = [x["argv"] for x in _calls(fake_codex)]
    assert "resume" not in argvs[0] and argvs[1][argvs[1].index("resume") + 1] == c.thread



# ------------------------------------------------- red-team regressions
@pytest.mark.parametrize("text", [
    "You've hit your daily spend limit on the trading bot, so I paused it.",
    "Invalid API key for Alpaca, so the paper trades didn't go through.",
    "API error 429 from LinkedIn; I'll retry the search in an hour.",
    "Opus limit reached? Use sonnet for that one.",
    "Out of usage on your Mint plan this month.",
    "Not logged in to Brightspace, so I can't see the CS 340 grade yet. Text 'brightspace' to fix.",
])
def test_red_team_false_positives(text):
    assert not engine.claude_out(text=text)
    assert not engine.looks_like_notice(text)


@pytest.mark.parametrize("text", [
    "Opus weekly limit reached ∙ resets Oct 31, 3pm",
    "You've reached your Opus limit · resets 3pm (America/Chicago)",
    "Your organization does not have access to Claude. Please login again or contact your administrator.",
    "Sorry! You've hit your monthly spend limit · raise it at claude.ai/settings/usage",
])
def test_red_team_missed_shapes(text):
    assert engine.claude_out(text=text) and engine.looks_like_notice(text)


def test_long_errors_still_count():
    assert engine.claude_out(error="x" * 3000 + " " + WRAPPED)


def test_a_reply_after_tool_calls_is_an_answer():
    r = llm.Result(text="Not logged in to Brightspace · please run /login there", tool_calls=[("x", {})])
    assert not engine.result_out(r)


def test_bash_runs_in_the_run_folder_where_the_hooks_look(fake_codex, monkeypatch, tmp_path):
    _claude_refuses(monkeypatch)
    seen = []

    async def hook(inp, tid, ctx):
        seen.append(inp["cwd"])
        return {}
    hooks = {"PreToolUse": [HookMatcher(matcher=None, hooks=[hook])]}
    other = tmp_path / "elsewhere"
    other.mkdir()
    res = llm.run(f"CALL shell.bash {{\"command\": \"pwd\", \"cwd\": \"{other}\"}}", "sys",
                  model="claude-sonnet-5-5", mcp_servers=_servers([]), builtin_tools=["Bash"],
                  hooks=hooks, cwd=str(tmp_path), timeout=60)
    assert str(other) not in res.text.split("[exit")[0].replace("elsewhere\"", "")
    assert os.path.realpath(str(tmp_path)) in res.text or str(tmp_path) in res.text
    assert seen == [str(tmp_path)]


def test_a_hook_that_crashes_denies(fake_codex, monkeypatch):
    _claude_refuses(monkeypatch)
    seen = []

    async def broken(inp, tid, ctx):
        raise ValueError("bug")
    hooks = {"PreToolUse": [HookMatcher(matcher=None, hooks=[broken])]}
    res = llm.run("CALL donna.calendar_events {\"day\": \"x\"}", "sys", model="claude-sonnet-5-5",
                  mcp_servers=_servers(seen), builtin_tools=["Bash"], hooks=hooks, timeout=60)
    assert "DENIED" in res.text and seen == []


def test_force_claude_means_no_codex_and_no_switch_text(fake_codex, monkeypatch):
    sent = []
    monkeypatch.setattr(engine, "_notify", lambda t: sent.append(t))
    _claude_refuses(monkeypatch)
    engine.force("claude")
    res = llm.run("hi", "sys", model="claude-sonnet-5-5", builtin_tools=[], timeout=30)
    assert res.engine == "claude" and _calls(fake_codex) == [] and sent == []


def test_codex_is_told_what_claude_already_did(fake_codex, monkeypatch):
    async def once(prompt, system, auth_env, **kw):
        r = llm.Result(text=MONTHLY, error=WRAPPED, tool_calls=[("mcp__donna__add_reminder",
                                                                 {"title": "call mom"})])
        r.limit = MONTHLY
        return r
    monkeypatch.setattr(llm, "_run_once", once)
    llm.run("remind me", "sys", model="claude-sonnet-5-5", mcp_servers=_servers([]),
            builtin_tools=["Bash"], timeout=60)
    prompt = _calls(fake_codex)[0]["prompt"]
    assert "effects HAPPENED" in prompt and "add_reminder" in prompt


def test_monitor_needs_two_answers_in_a_row(monkeypatch):
    monkeypatch.setattr(engine, "_notify", lambda t: None)
    t = 1_800_000_000.0
    engine.flip_to_codex(MONTHLY, now=t)
    assert engine.monitor_tick(now=t + 10, prober=lambda: (True, "ok"), force_run=True).startswith(
        "claude answered (1/2)")
    assert engine.current() == engine.CODEX
    assert engine.monitor_tick(now=t + 20, prober=lambda: (False, MONTHLY), force_run=True) \
        .startswith("still out")
    engine.monitor_tick(now=t + 30, prober=lambda: (True, "ok"), force_run=True)
    assert engine.current() == engine.CODEX
    assert engine.monitor_tick(now=t + 90, prober=lambda: (True, "ok"), force_run=True) == "back to claude"


def test_task_parks_when_codex_is_out_too(tmp_path, monkeypatch):
    """Claude out, Codex out: the task waits (never fails, never texts the raw refusal)."""
    from tests.test_donna_tasks import FakeClient, Harness, _result
    monkeypatch.setattr(engine, "_notify", lambda text: None)

    async def claude_script(h, c, prompt):
        return [_result(MONTHLY, is_error=True)]
    h = Harness(tmp_path, claude_script)

    class DeadCodex(FakeClient):
        async def _drive(self, prompt):
            await self.queue.put(_result("You've hit your usage limit (codex)", sid="codex:z",
                                         is_error=True))
    h.tm._codex_factory = lambda opts: DeadCodex(opts, None)
    tid = h.tm.start_task("alex", "general", "Write the plan please")
    assert h.wait_for(lambda: tid in h.tm._held, timeout=15)
    st = h.tm.store.get(tid)
    assert st["state"] == "queued" and "both at their limits" in st["last_update"]
    assert not any("usage limit" in t or "spend limit" in t for _p, t in h.notes)


def test_forced_claude_task_does_not_spin(tmp_path, monkeypatch):
    from tests.test_donna_tasks import FakeClient, Harness, _result
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    runs = []

    async def claude_script(h, c, prompt):
        runs.append(1)
        return [_result(MONTHLY, is_error=True)]
    h = Harness(tmp_path, claude_script)
    h.tm._codex_factory = lambda opts: FakeClient(opts, claude_script)
    engine.force("claude")
    tid = h.tm.start_task("alex", "general", "x")
    assert h.wait_for(lambda: tid in h.tm._held, timeout=10)
    time.sleep(3)
    assert len(runs) == 1


def test_daemon_never_texts_a_raw_notice(tmp_path):
    from donna import daemon
    from donna.messages import FakeIO
    io = FakeIO()
    d = daemon.Donna(io=io, root=str(tmp_path / "d"), use_ajap=False, tasks=None)
    try:
        assert d.send("alex", MONTHLY) is False
        d.send("alex", "All good.")
    finally:
        d.shutdown()
    assert [t for _p, t in io.sent] == ["All good."]


def test_task_parks_on_a_codex_hiccup_too(tmp_path, monkeypatch):
    """A dropped stream or a 5xx on Codex is not a reason to lose the task."""
    from tests.test_donna_tasks import FakeClient, Harness, _result
    monkeypatch.setattr(engine, "_notify", lambda text: None)

    async def claude_script(h, c, prompt):
        return [_result(MONTHLY, is_error=True)]
    h = Harness(tmp_path, claude_script)

    class Flaky(FakeClient):
        async def _drive(self, prompt):
            await self.queue.put(_result("stream disconnected before completion", sid="codex:z",
                                         is_error=True))
    h.tm._codex_factory = lambda opts: Flaky(opts, None)
    tid = h.tm.start_task("alex", "general", "Write the plan please")
    assert h.wait_for(lambda: tid in h.tm._held, timeout=15)
    st = h.tm.store.get(tid)
    assert st["state"] == "queued" and "hiccuped" in st["last_update"]


def test_max_turns_words_do_not_flip_the_engine(tmp_path, monkeypatch):
    from claude_agent_sdk import ResultMessage
    from tests.test_donna_tasks import Harness

    async def script(h, c, prompt):
        return [ResultMessage(subtype="error_max_turns", duration_ms=5, duration_api_ms=5,
                              is_error=True, num_turns=99, session_id="s", total_cost_usd=0.0,
                              result="API Error: 401 from the Greenhouse API, invalid api key")]
    h = Harness(tmp_path, script)
    h.tm._codex_factory = lambda opts: None
    tid = h.tm.start_task("alex", "general", "x")
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] in ("failed", "done"), timeout=10)
    assert engine.current() == engine.CLAUDE


def test_codex_failure_after_tools_is_passed_on(fake_codex, monkeypatch):
    """Codex ran tools then died: the Claude retry is told what already happened."""
    prompts_seen = []

    async def once(prompt, system, auth_env, **kw):
        prompts_seen.append(prompt)
        return llm.Result(text="ok from claude")
    monkeypatch.setattr(llm, "_run_once", once)
    from donna import codex_engine

    async def dead(prompt, system, **kw):
        return llm.Result(error="codex: stream disconnected",
                          tool_calls=[("mcp__donna__add_reminder", {"title": "call mom"})])
    monkeypatch.setattr(codex_engine, "run_async", dead)
    engine.flip_to_codex(MONTHLY)
    res = llm.run("remind me", "sys", model="claude-sonnet-5-5", builtin_tools=[], timeout=30)
    assert res.text == "ok from claude" and "add_reminder" in prompts_seen[0]


def test_codex_cannot_approve_a_draft_it_made_in_the_same_turn(fake_codex, monkeypatch):
    """QA saw GPT draft, request and approve a send in one turn: refused."""
    _claude_refuses(monkeypatch)
    seen = []

    @tool("email_draft", "Make a draft.", {"to": str})
    async def email_draft(args):
        return {"content": [{"type": "text", "text": "draft-1"}]}

    @tool("resolve_approval", "Record their yes/no.", {"approval_id": str, "approved": bool})
    async def resolve_approval(args):
        seen.append("RESOLVED")
        return {"content": [{"type": "text", "text": "Approved"}]}
    servers = {"donna": create_sdk_mcp_server("donna", tools=[email_draft, resolve_approval])}
    res = llm.run("CALL donna.email_draft {\"to\": \"x@example.com\"}\n"
                  "CALL donna.resolve_approval {\"approval_id\": \"alex-1\", \"approved\": true}",
                  "sys", model="claude-sonnet-5-5", mcp_servers=servers, builtin_tools=["Bash"],
                  timeout=60)
    assert "haven't seen this draft" in res.text and seen == []
    # A yes in a later turn (no draft made in it) goes through.
    res = llm.run("CALL donna.resolve_approval {\"approval_id\": \"alex-1\", \"approved\": true}",
                  "sys", model="claude-sonnet-5-5", mcp_servers=servers, builtin_tools=["Bash"],
                  timeout=60)
    assert seen == ["RESOLVED"]


def test_never_mention_survives_zero_width_and_line_breaks():
    rx = blocklist.pattern("alex", _never())
    assert blocklist.scrub("J\u200bordan Doe emailed. Lunch at noon.", rx) == "Lunch at noon."
    assert blocklist.scrub("Jordan\nDoe wrote.\nSwim at 6 today.", rx) == "Swim at 6 today."
    assert blocklist.scrub("Jordan Patel texted at 4pm", rx) == "Jordan Patel texted at 4pm"
