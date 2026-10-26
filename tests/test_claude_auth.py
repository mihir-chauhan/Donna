"""The Claude plan -> API key switch (donna/claude_auth.py) and every call
site that goes through it: a simulated limit moves the call to the key, the
switch flips back after the reset, the spend cap stops it, and the key never
shows up in a log, the state, a notice, a text or a task log."""

import glob
import json
import logging
import os
import subprocess
import sys
import time
import types

import pytest

from donna import claude_auth as ca

# Built at run time so no key-shaped string sits in the repo.
FAKE_KEY = "sk-" + "ant-api03-" + "Zq7" * 30
LIMIT = "You've hit your session limit · resets 11:20pm (America/Chicago)"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def key(monkeypatch, tmp_path):
    f = tmp_path / "fallback.env"
    f.write_text(f"# test\nANTHROPIC_FALLBACK_API_KEY={FAKE_KEY}\n")
    monkeypatch.setenv("DONNA_CLAUDE_KEY_FILE", str(f))
    return FAKE_KEY


def texts_queued():
    """The notify requests Donna's daemon would text."""
    from donna import proactive
    out = []
    for p in sorted(glob.glob(os.path.join(proactive.pdir(), "requests", "*.json"))):
        with open(p) as fh:
            r = json.load(fh)
        if r.get("action") == "notify":
            out.append(r["text"])
    return out


def everything_written() -> str:
    """Every file Donna wrote in the test's data dirs, as one string."""
    blobs = []
    for d in (os.environ["DONNA_DATA_DIR"], os.environ["DONNA_CLAUDE_AUTH_DIR"]):
        for p in glob.glob(os.path.join(d, "**", "*"), recursive=True):
            if os.path.isfile(p):
                with open(p, errors="replace") as fh:
                    blobs.append(fh.read())
    return "\n".join(blobs)


# ----------------------------------------------------------------- detection
def test_detects_the_plans_own_limit_wording_only():
    for t in (LIMIT, "You've hit your limit · resets 3pm",
              "You’ve hit your weekly limit · resets 3pm (America/Chicago)",
              "Claude AI usage limit reached|1791060000", "API Error: You've hit your 5-hour limit"):
        assert ca.is_limit(t), t
    for t in ("", None, "You haven't hit your limit yet.", "ok",
              "Your rate limit questions: here is how usage limits work. " * 3,
              "x" * 400 + LIMIT):
        assert not ca.is_limit(t), t
    # an error may carry it anywhere, and a plan 429 counts there
    assert ca.is_limit("Command failed: " + LIMIT, error=True)
    assert ca.is_limit('API Error: 429 {"type":"rate_limit_error"}', error=True)
    assert not ca.is_limit("Here is the answer about HTTP 429 handling", error=False)


def test_reset_time_reads_clock_and_epoch_forms():
    now = time.mktime((2026, 10, 25, 20, 0, 0, 0, 0, -1))      # 8pm local
    at = ca.reset_time(LIMIT, now)
    assert at and 0 < at - now <= 24 * 3600
    assert time.strftime("%H:%M", time.localtime(at)) in ("23:20", "22:20", "00:20")
    assert ca.reset_time("Claude AI usage limit reached|1999999999", now) == 1999999999
    assert ca.reset_time("no time here", now) is None


def test_reset_time_reads_the_weekly_forms_with_a_date():
    now = time.mktime((2026, 10, 26, 18, 0, 0, 0, 0, -1))      # Mon Oct 26, 6pm
    for t in ("You've hit your weekly limit \u00b7 resets Oct 30, 5pm (America/Chicago)",
              "You've hit your weekly limit \u00b7 resets Oct 30 at 5:00pm",
              "You've hit your weekly limit \u00b7 resets Fri, Oct 30, 5pm"):
        at = ca.reset_time(t, now)
        assert at and 3.5 * 86400 < at - now < 4.5 * 86400, t
    assert ca.reset_time("resets 3pm (UTC)", now) is not None
    assert ca.reset_time("resets Foo 30, 5pm", now) is None


def test_another_sites_429_is_not_the_plans_limit():
    assert not ca.is_limit("Scrape failed: linkedin.com returned HTTP 429 Too Many Requests", error=True)
    assert not ca.is_limit("Error executing tool web_fetch: 429 from github api", error=True)
    assert ca.is_limit("API Error: 429 Too many requests", error=True)


def test_flip_back_text_at_most_every_six_hours(key):
    t0 = time.time()
    ca.limit_hit("You've hit your limit", now=t0)            # no time: an hour's hold
    assert ca.mode(now=t0 + 3700) == ca.PLAN
    ca.limit_hit("You've hit your limit", now=t0 + 3800)
    assert ca.mode(now=t0 + 7600) == ca.PLAN
    assert sum("Back on the Claude plan" in t for t in texts_queued()) == 1


def test_rate_event_rejected_counts_unless_overage():
    assert ca.rate_refused({"status": "rejected", "resetsAt": 1999999999}) == (True, 1999999999.0)
    assert ca.rate_refused({"status": "rejected", "isUsingOverage": True})[0] is False
    assert ca.rate_refused({"status": "allowed_warning"})[0] is False
    info = types.SimpleNamespace(status="rejected", resets_at=1999999999)
    assert ca.rate_refused(info) == (True, 1999999999.0)


# --------------------------------------------------------------- the switch
def test_default_is_the_plan_and_the_key_is_never_in_plan_env(key):
    assert ca.mode() == ca.PLAN
    e = ca.env()
    assert e["ANTHROPIC_API_KEY"] == "" and e["DONNA_CLAUDE_MODE"] == "plan"


def test_limit_switches_to_the_key_then_back_after_the_reset(key):
    now = time.time()
    assert ca.limit_hit(LIMIT, source="test", now=now)
    assert ca.mode(now=now + 60) == ca.API
    e = ca.env(now=now + 60)
    # the key is never in the environment: it comes through the apiKeyHelper
    assert e["ANTHROPIC_API_KEY"] == "" and e["DONNA_CLAUDE_MODE"] == "api"
    assert e["CLAUDE_CODE_OAUTH_TOKEN"] == "" and e["ANTHROPIC_AUTH_TOKEN"] == ""
    assert "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB" not in e      # it would switch bypassPermissions off
    assert json.loads(ca.settings(e)) == {"apiKeyHelper": ca.KEY_HELPER}
    helper = subprocess.run([ca.KEY_HELPER], capture_output=True, text=True, env=os.environ)
    assert helper.returncode == 0 and helper.stdout.strip() == key
    until = ca.status()["until"]
    assert until > now
    # after the reset it is the plan again, on its own, with a text saying so
    assert ca.mode(now=until + 1) == ca.PLAN
    assert ca.env(now=until + 2)["DONNA_CLAUDE_MODE"] == "plan"
    assert ca.settings(ca.env(now=until + 2)) is None
    msgs = texts_queued()
    assert any("plan limit hit" in m.lower() and "api key" in m.lower() for m in msgs)
    assert any("back on the claude plan" in m.lower() for m in msgs)
    assert key not in everything_written()


def test_no_key_means_no_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("DONNA_CLAUDE_KEY_FILE", str(tmp_path / "missing.env"))
    assert not ca.limit_hit(LIMIT)
    assert ca.mode() == ca.PLAN


def test_a_limit_without_a_time_holds_an_hour(key):
    now = time.time()
    ca.limit_hit("You've hit your limit", now=now)
    assert ca.status()["until"] == pytest.approx(now + ca.DEFAULT_HOLD, abs=2)


def test_spend_cap_texts_at_half_and_full_then_stops(key):
    ca.set_config("daily_cap_usd", "10")
    ca.limit_hit(LIMIT)
    ca.spend(4.0, "a")
    assert ca.mode(ca.PERSON) == ca.API
    assert ca.mode(ca.BACKGROUND) == ca.API             # 4 < 6 (60% of 10)
    ca.spend(2.5, "b")                                  # 6.5: background is held, chat still goes
    assert ca.mode(ca.BACKGROUND) == ca.PLAN
    assert ca.mode(ca.PERSON) == ca.API
    assert ca.headroom(ca.PERSON) == pytest.approx(3.5)
    ca.spend(4.0, "c")                                  # 10.5: the cap
    assert ca.mode(ca.PERSON) == ca.PLAN
    assert ca.env(ca.PERSON)["DONNA_CLAUDE_MODE"] == "plan"
    msgs = texts_queued()
    assert sum("50% of today's $10 cap" in m for m in msgs) == 1
    assert sum("hit today's $10 cap" in m for m in msgs) == 1
    assert not ca.limit_hit(LIMIT)                      # the cap: no retry on the key
    assert ca.status()["spent_today_usd"] == pytest.approx(10.5)


def test_refused_key_is_benched_for_an_hour(key):
    ca.limit_hit(LIMIT)
    ca.key_failed("Your credit balance is too low to access the Anthropic API")
    assert ca.mode() == ca.PLAN
    assert any("no credit left" in m for m in texts_queued())


def test_config_is_validated():
    with pytest.raises(ValueError):
        ca.set_config("daily_cap_usd", "-1")
    with pytest.raises(ValueError):
        ca.set_config("nope", "1")
    assert ca.set_config("daily_cap_usd", "25") == "daily_cap_usd = 25.0"
    assert ca.config()["daily_cap_usd"] == 25.0


def test_estimate_uses_list_prices():
    usd = ca.estimate_usd("claude-opus-5-5", {"input_tokens": 1_000_000, "output_tokens": 1_000_000})
    assert usd == pytest.approx(24.0)
    usd = ca.estimate_usd("claude-haiku-4-5", {"input_tokens": 1_000_000,
                                               "cache_read_input_tokens": 1_000_000})
    assert usd == pytest.approx(1.1)


def test_redact_blanks_the_key(key):
    assert key not in ca.redact(f"error with {key} inside")
    assert "sk-ant-" not in ca.redact("other sk-" + "ant-api03-abcdefghijk123").replace("sk-ant-[redacted]", "")


# ---------------------------------------------------- donna/llm.py (chat etc.)
class _SDK:
    """Just enough of claude_agent_sdk: the plan answers with its limit, the key answers."""

    def __init__(self, cost=0.02):
        class ResultMessage:
            pass

        class AssistantMessage:
            pass
        self.ResultMessage, self.AssistantMessage = ResultMessage, AssistantMessage
        self.TextBlock = self.ToolUseBlock = type("B", (), {})
        self.ClaudeAgentOptions = lambda **kw: types.SimpleNamespace(**kw)
        self.calls = []

        async def query(prompt, options):
            on_key = bool(options.settings) and options.env.get("DONNA_CLAUDE_MODE") == "api"
            self.calls.append(dict(options.env, settings=options.settings))
            m = ResultMessage()
            m.session_id, m.num_turns, m.errors = "s", 1, []
            if on_key:
                m.is_error, m.subtype, m.result, m.total_cost_usd = False, "success", "hello from the key", cost
            else:
                m.is_error, m.subtype, m.result, m.total_cost_usd = True, "success", LIMIT, 0.0
            yield m
        self.query = query


def test_chat_call_that_hits_the_limit_is_answered_on_the_key(key, monkeypatch, caplog):
    from donna import llm
    sdk = _SDK()
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)
    caplog.set_level(logging.DEBUG)
    res = llm.run("hi", "sys", model="claude-sonnet-5-5")
    assert res.text == "hello from the key" and not res.error and res.on_key
    assert [bool(c.get("settings")) for c in sdk.calls] == [False, True]
    assert not any(c.get("ANTHROPIC_API_KEY") for c in sdk.calls)
    assert ca.status()["spent_today_usd"] == pytest.approx(0.02)
    # the next call goes straight to the key (no second failed plan call)
    llm.run("again", "sys", model="claude-sonnet-5-5")
    assert [bool(c.get("settings")) for c in sdk.calls] == [False, True, True]
    assert key not in caplog.text
    assert key not in everything_written()


def test_chat_without_a_key_returns_the_limit_as_before(monkeypatch, tmp_path):
    from donna import llm
    monkeypatch.setenv("DONNA_CLAUDE_KEY_FILE", str(tmp_path / "none.env"))
    sdk = _SDK()
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)
    res = llm.run("hi", "sys", model="claude-sonnet-5-5")
    assert len(sdk.calls) == 1 and ca.is_limit(res.text)


# ------------------------------------------------ donna/tasks.py (start_task)
def test_task_that_dies_on_the_limit_resumes_on_the_key(key, tmp_path):
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock
    from tests.test_donna_tasks import FakeClient, Harness

    def result(text, is_error=False, cost=0.0):
        return ResultMessage(subtype="success", duration_ms=5, duration_api_ms=5, is_error=is_error,
                             num_turns=1, session_id="sess-1", total_cost_usd=cost, result=text)

    async def script(h, c, prompt):
        if c.options.settings and ca.KEY_HELPER in c.options.settings:
            return [AssistantMessage(content=[TextBlock("finishing")], model="claude-opus-5-5",
                                     usage={"input_tokens": 1000, "output_tokens": 100}),
                    result("Done on the key.", cost=0.3)]
        return [result(LIMIT, is_error=True)]

    FakeClient.instances.clear()            # clients left over from earlier tests
    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "general", "Write a short note")
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", 15), h.tm.store.get(tid)
    envs = [c.options.env for c in FakeClient.instances]
    assert [bool(c.options.settings) for c in FakeClient.instances] == [False, True]
    assert not any(e.get("ANTHROPIC_API_KEY") for e in envs)
    assert envs[1]["CLAUDE_CODE_OAUTH_TOKEN"] == "" and envs[1]["DONNA_CLAUDE_MODE"] == "api"
    assert FakeClient.instances[1].prompts[0].startswith("A model usage limit")
    assert FakeClient.instances[1].options.resume == "sess-1"
    assert FakeClient.instances[1].options.max_budget_usd <= ca.config()["daily_cap_usd"]
    assert ca.status()["spent_today_usd"] == pytest.approx(0.3)
    logs = open(os.path.join(str(tmp_path / "data"), "task_logs", f"{tid}.jsonl")).read()
    assert "limit_retry" in logs and key not in logs
    assert not any("failed" in t for _, t in h.notes)


def test_task_waits_for_the_reset_when_the_key_cant_be_used(monkeypatch, tmp_path):
    from claude_agent_sdk import ResultMessage
    from tests.test_donna_tasks import Harness
    monkeypatch.setenv("DONNA_CLAUDE_KEY_FILE", str(tmp_path / "none.env"))

    async def script(h, c, prompt):
        return [ResultMessage(subtype="success", duration_ms=5, duration_api_ms=5, is_error=True,
                              num_turns=1, session_id="sess-1", total_cost_usd=0, result=LIMIT)]
    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "general", "Write a short note")
    assert h.wait_for(lambda: "resuming when it resets" in (h.tm.store.get(tid)["last_update"] or ""), 10)
    assert h.tm.store.get(tid)["state"] == "queued"


# ------------------------------------------- the shim for outside scripts
def _shim_env(tmp_path, key_file):
    real = tmp_path / "realbin"
    real.mkdir()
    fake = real / "claude"
    fake.write_text("#!/bin/bash\n"
                    'if [[ " $* " == *" --output-format json "* ]]; then\n'
                    '  echo "{\\"type\\":\\"result\\",\\"is_error\\":false,\\"result\\":\\"helper=$([[ " $* " == *apiKeyHelper* ]] && echo yes)\\",'
                    '\\"total_cost_usd\\":0.07}"\nelse\n  echo "key=${ANTHROPIC_API_KEY:+SET} args=$*"\nfi\n')
    fake.chmod(0o755)
    shim_dir = os.path.join(REPO, "donna", "bin")
    return {**os.environ, "PATH": f"{shim_dir}:{real}:/usr/bin:/bin", "DONNA_CLAUDE_KEY_FILE": key_file}


def test_shim_changes_nothing_on_the_plan_and_uses_the_key_on_api(tmp_path, key):
    env = _shim_env(tmp_path, os.environ["DONNA_CLAUDE_KEY_FILE"])
    env.pop("DONNA_CLAUDE_MODE", None)
    run = lambda *a: subprocess.run(["claude", *a], env=env, capture_output=True, text=True,
                                    timeout=30).stdout.strip()
    assert run("-p", "hi") == "key= args=-p hi"
    ca.limit_hit(LIMIT)
    assert run("-p", "hi") == "helper=yes"          # text format, cost read from JSON
    assert ca.status()["spent_today_usd"] == pytest.approx(0.07)
    assert run("--version") == "key= args=--version"   # not a -p run: untouched
    env["DONNA_CLAUDE_MODE"] = "plan"                   # the caller already chose
    assert run("-p", "hi") == "key= args=-p hi"


def test_shim_retries_a_call_the_plan_refused_on_the_key_with_the_same_stdin(tmp_path, key):
    real = tmp_path / "realbin2"
    real.mkdir()
    fake = real / "claude"
    # The plan says its limit; with the apiKeyHelper the call answers with stdin echoed.
    fake.write_text("#!/bin/bash\n"
                    'in=$(cat)\n'
                    'if [[ " $* " == *apiKeyHelper* ]]; then\n'
                    '  echo "{\\"type\\":\\"result\\",\\"is_error\\":false,\\"result\\":\\"got $in\\",\\"total_cost_usd\\":0.03}"\n'
                    "else\n"
                    f'  echo "{{\\"type\\":\\"result\\",\\"is_error\\":true,\\"result\\":\\"{LIMIT}\\"}}"\n'
                    "  exit 1\nfi\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{os.path.join(REPO, 'donna', 'bin')}:{real}:/usr/bin:/bin"}
    env.pop("DONNA_CLAUDE_MODE", None)
    done = subprocess.run(["claude", "-p", "--output-format", "json"], input="the prompt", env=env,
                          capture_output=True, text=True, timeout=30)
    assert json.loads(done.stdout)["result"] == "got the prompt"
    assert done.returncode == 0
    assert ca.status()["mode"] == "api"
    assert ca.status()["spent_today_usd"] == pytest.approx(0.03)


def test_on_the_key_donnas_own_tasks_use_the_cheaper_model(key, tmp_path, monkeypatch):
    from tests.test_donna_tasks import Harness
    from donna import budget
    from donna.tasks import _Runtime
    monkeypatch.setattr(budget, "level", lambda s=None, max_age=120.0: "normal")

    async def script(h, c, prompt):
        return []
    h = Harness(tmp_path, script)
    base = {"person_id": "me", "kind": "general", "folder": str(tmp_path / "f"),
            "workspace": str(tmp_path), "session_id": None, "size": "small", "worktrees": []}
    models = {}
    for mode in ("plan", "api"):
        if mode == "api":
            ca.limit_hit(LIMIT)
        for origin in ("person", "self"):
            tid = f"{mode}-{origin}"
            h.tm._rt[tid] = _Runtime()
            models[tid] = h.tm._options(dict(base, id=tid, origin=origin), False).model
    assert models["plan-person"] == models["plan-self"] == models["api-person"] == h.tm.model
    assert models["api-self"] == "claude-sonnet-5-5"
