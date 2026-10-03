"""Claude budget (budget.py), free hosted models (freellm.py) and how llm.py,
the task runner and the proactive loop follow them. Temp data and fake
transcripts only: no Claude, no network."""
import datetime as dt
import json
import os
import stat
import time
import types
import urllib.error
from zoneinfo import ZoneInfo

import pytest

from donna import budget, freellm, llm, proactive, settings as settingsmod
from donna._task_store import TaskStore

TZ = ZoneInfo("America/New_York")


def at(day, hour=12, minute=0):
    """Epoch for a local time in the week of Sat Oct 3, 2026."""
    return dt.datetime(2026, 10, day, hour, minute, tzinfo=TZ).timestamp()


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "donna"))
    monkeypatch.setenv("DONNA_CLAUDE_PROJECTS", str(tmp_path / "projects"))
    for k in ("GROQ_API_KEY", "CEREBRAS_API_KEY", "GEMINI_API_KEY",
              "OPENROUTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(budget, "_cached", (0.0, None))
    # The fixed Oct 2026 week must not age out of the scan window as the
    # real clock moves on (it did on Nov 8, 35 days after Oct 4).
    monkeypatch.setattr(budget, "KEEP_DAYS",
                        (time.time() - at(1)) / 86400 + budget.KEEP_DAYS)
    os.makedirs(tmp_path / "projects")
    return tmp_path


def turn(root, mid, when, out_tokens=1_000_000, model="claude-opus-5-5",
         project="-Users-x-proj", name="s.jsonl"):
    """Append one assistant record; 1M Opus output tokens = $25."""
    d = root / "projects" / project
    os.makedirs(d, exist_ok=True)
    ts = dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")
    rec = {"type": "assistant", "timestamp": ts, "message": {
        "id": mid, "model": model, "usage": {"output_tokens": out_tokens}}}
    with open(d / name, "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def spend(root, usd, when, mid=None):
    turn(root, mid or f"m{when}-{usd}", when, out_tokens=int(usd / 25 * 1e6))


def S(**kw):
    """The Oct 2026 policy these tests were written for: a Saturday 3pm
    reset and the per-day rule (test_donna_pacing.py covers budget_pace "hour")."""
    s = settingsmod.Settings()
    s.budget_weekly_cap_usd, s.budget_reserve_frac = 700.0, 0.2
    s.budget_week_reset_day, s.budget_week_reset_hour, s.budget_pace = "sat", 15, "day"
    for k, v in kw.items():
        setattr(s, k, v)
    return s


# ------------------------------------------------------------------ usage
def test_cost_uses_list_rates_and_cache_multipliers():
    u = {"input_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000,
         "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000,
                            "ephemeral_5m_input_tokens": 1_000_000},
         "output_tokens": 1_000_000}
    assert budget.turn_cost(u, "claude-opus-5-5") == pytest.approx(
        5 * (1 + 0.1 + 2 + 1.25) + 25)
    assert budget.turn_cost({"output_tokens": 1_000_000},
                            "claude-sonnet-5-5") == pytest.approx(15)


def test_scan_is_incremental_and_never_counts_a_message_twice(root):
    turn(root, "a", at(4))
    turn(root, "a", at(4))                 # same message, second content block
    turn(root, "b", at(4, 13), model="claude-sonnet-5-5")
    hours = budget.scan()["hours"]
    assert budget._used(hours, at(4, 0), at(5, 0)) == pytest.approx(40)
    hours = budget.scan()["hours"]         # nothing new: nothing added
    assert budget._used(hours, at(4, 0), at(5, 0)) == pytest.approx(40)
    turn(root, "b", at(4, 13))             # a repeat that arrives after a scan
    turn(root, "c", at(4, 14))
    with open(root / "projects" / "-Users-x-proj" / "s.jsonl", "a") as fh:
        fh.write('{"type": "assistant", "message": {"id": "half')   # mid-write
    hours = budget.scan()["hours"]
    assert budget._used(hours, at(4, 0), at(5, 0)) == pytest.approx(65)
    assert budget._used(hours, at(4, 13), at(4, 14)) == pytest.approx(15)


def test_scan_counts_pipeline_logs_that_leave_no_transcript(root):
    logs = root / "seed" / "logs"
    os.makedirs(logs)
    rec = {"type": "assistant", "timestamp": "2026-10-04T16:00:00.000Z",
           "message": {"id": "p1", "model": "claude-opus-5-5",
                       "usage": {"output_tokens": 2_000_000}}}
    (logs / "paper.author.1.jsonl").write_text(json.dumps(rec) + "\n")
    cache = budget.scan(extra=[str(logs / "*.jsonl")])
    [(name, usd, calls)] = budget._by_project(cache["hours"], at(4, 0), at(5, 0))
    assert (name, usd, calls) == ("pipeline: seed", pytest.approx(50), 1)


# ----------------------------------------------------------------- levels
def test_week_runs_from_the_saturday_3pm_reset():
    s = S()
    assert budget.week_window(s, at(5)) == (at(3, 15), at(10, 15))
    assert budget.week_window(s, at(3, 14, 59))[1] == at(3, 15)
    assert budget.week_window(s, at(3, 15)) == (at(3, 15), at(10, 15))
    # Claude's own reset time, when a rate-limit event carried one, wins
    state = {"rate": {"seven_day": {"resets_at": at(9, 9)}}}
    assert budget.week_window(s, at(5), state)[1] == at(9, 9)


def test_daily_budget_spreads_what_is_left_over_the_days_left(root):
    s = S()                                 # cap 700, 20% reserve: 560 usable
    st = budget.status(s, now=at(4, 12))
    # first full day: 560 over Sun 0:00 -> Sat 3pm (6.625 days)
    assert st.usable_usd == pytest.approx(560)
    assert st.daily_budget_usd == pytest.approx(560 / 6.625)
    assert st.level == "normal"
    spend(root, 300, at(4, 10))             # a heavy Sunday...
    st = budget.status(s, now=at(5, 9))     # ...shrinks Monday's share
    assert st.daily_budget_usd == pytest.approx((560 - 300) / 5.625)
    assert budget.status(S(budget_daily_usd=50.0), now=at(5, 9)
                         ).daily_budget_usd == 50


def test_levels_normal_save_reserve_limited(root):
    s = S()
    spend(root, 50, at(5, 9))
    assert budget.status(s, now=at(5, 10)).level == "normal"
    spend(root, 60, at(5, 11))              # over Monday's ~$99
    st = budget.status(s, now=at(5, 12))
    assert (st.level, round(st.today_usd)) == ("save", 110)
    assert budget.status(s, now=at(6, 9)).level == "normal"   # a new day
    spend(root, 460, at(6, 10))             # week 570 >= 560 usable
    assert budget.status(s, now=at(7, 9)).level == "reserve"
    budget.note_limit("You've hit your weekly limit · resets 3pm "
                      "(America/New_York)", s, now=at(7, 9))
    assert budget.status(s, now=at(7, 10)).level == "limited"
    assert budget.status(s, now=at(7, 15, 1)).level == "reserve"
    assert budget.status(S(budget_enabled=False), now=at(7, 10)).level == "normal"


def test_limit_message_sets_the_hold_and_recalibrates_the_cap(root):
    s = S()
    spend(root, 400, at(5, 9))
    until = budget.note_limit(
        "You've hit your weekly limit · resets 3pm (America/New_York)",
        s, now=at(5, 21, 47))
    assert until == at(6, 15)               # the next 3pm, not today's
    assert budget.limited_until(now=at(6, 14)) == at(6, 15)
    assert budget.limited_until(now=at(6, 16)) == 0
    # the cap is what the week had used when Claude said stop
    assert budget.status(s, now=at(6, 16)).weekly_cap_usd == pytest.approx(400)
    assert budget.status(S(budget_auto_calibrate=False), now=at(6, 16)
                         ).weekly_cap_usd == 700
    assert budget.is_limit("You've hit your 5-hour limit · resets 9:30pm")
    assert not budget.is_limit("the speed limit is 55")
    # a call that goes through lifts a hold still on the books
    budget.note_limit("You've hit your usage limit", s, now=time.time())
    assert budget.limited_until()
    budget.note_ok()
    assert budget.limited_until() == 0


def test_claudes_own_meter_puts_the_week_in_reserve(root):
    info = types.SimpleNamespace(rate_limit_type="seven_day",
                                 status="allowed_warning", utilization=0.85,
                                 resets_at=at(10, 15))
    budget.note_rate_event(info, now=at(8, 9))
    st = budget.status(S(), now=at(8, 10))
    assert (st.level, st.utilization) == ("reserve", 0.85)
    assert budget.status(S(), now=at(9, 10)).utilization is None   # stale


def test_check_command_exit_codes_and_reports(root, capsys):
    assert budget.main(["check"]) == 0
    budget.note_limit("You've hit your weekly limit · resets 3pm")
    budget._cached = (0.0, None)
    assert budget.main(["check"]) == budget.HOLD
    assert budget.main(["check", "--priority", "priority"]) == budget.HOLD
    assert "limited: hold" in capsys.readouterr().out
    assert budget.main(["report"]) == 0
    out = capsys.readouterr().out
    assert "LIMITED" in out and "$" in out and "no key" in out
    texted = budget.report(detail=True, dollars=False)
    assert "$" not in texted and "weekly limit used" in texted


def test_set_policy_changes_one_key_only(root):
    assert budget.set_policy("budget_reserve_frac", "0.3") == \
        "budget_reserve_frac = 0.3"
    budget.set_policy("budget_free_always", '["picks"]')
    budget.set_policy("budget_weekly_cap_usd", "2500")
    raw = json.load(open(root / "donna" / "config.json"))
    assert raw == {"budget_reserve_frac": 0.3, "budget_free_always": ["picks"],
                   "budget_weekly_cap_usd": 2500.0}
    for name, value in (("chat_model", "x"), ("budget_reserve_frac", "2"),
                        ("budget_enabled", "maybe"), ("nope", "1")):
        with pytest.raises(ValueError):
            budget.set_policy(name, value)


# ------------------------------------------------------------ free models
class FakeHTTP:
    """Stands in for freellm._http: per-provider scripted replies."""

    def __init__(self, **replies):
        self.replies, self.calls = replies, []

    def __call__(self, url, key, body=None, timeout=60.0):
        name = next(n for n, p in freellm.PROVIDERS.items()
                    if url.startswith(p["base"]))
        self.calls.append((name, url.rsplit("/", 1)[-1], key, body))
        if url.endswith("/models"):
            return {"data": [{"id": "llama-3.3-70b-versatile"},
                             {"id": "tiny-guard"}, {"id": "gpt-oss-120b"},
                             {"id": "models/gemini-flash-lite-latest"},
                             {"id": "models/gemini-flash-latest"}]}
        r = self.replies.get(name, "fine")
        if isinstance(r, Exception):
            raise r
        return {"choices": [{"message": {"content": r}}]}


def http_error(code, retry_after=None):
    import io
    hdrs = {"Retry-After": str(retry_after)} if retry_after else {}
    return urllib.error.HTTPError("u", code, "x", hdrs, io.BytesIO(b"nope"))


def test_keys_are_stored_private_and_only_sent_to_their_provider(root, monkeypatch):
    freellm.set_key("groq", "gsk_" + "a" * 30)
    freellm.set_key("gemini", "AIza" + "b" * 30)
    path = root / "donna" / "secrets" / "free_llm.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with pytest.raises(ValueError):
        freellm.set_key("groq", "short")
    with pytest.raises(ValueError):
        freellm.set_key("someone-else", "x" * 40)
    http = FakeHTTP()
    monkeypatch.setattr(freellm, "_http", http)
    assert freellm.text("hi", "sys") == ("fine", "groq")
    assert {(n, k[:4]) for n, _, k, _ in http.calls} == {("groq", "gsk_")}
    freellm.set_key("groq", "")
    assert freellm.usable() == ["gemini"]


def test_falls_back_in_order_and_cools_down_a_rate_limited_provider(root, monkeypatch):
    for name in ("cerebras", "groq", "gemini"):
        freellm.set_key(name, name + "-key-" + "k" * 20)
    http = FakeHTTP(cerebras=http_error(429, retry_after=300), groq="from groq")
    monkeypatch.setattr(freellm, "_http", http)
    assert freellm.text("classify this") == ("from groq", "groq")
    assert freellm.usable() == ["groq", "gemini"]          # cerebras cooling
    assert "cerebras (cooling down, rate limited" in freellm.summary()
    http.calls.clear()
    freellm.text("again")
    assert {n for n, *_ in http.calls} == {"groq"}         # not asked again
    # a rejected key is parked for hours; nothing left -> Unavailable
    http.replies = {"groq": http_error(401), "gemini": OSError("down")}
    with pytest.raises(freellm.Unavailable):
        freellm.text("once more")
    assert freellm.usable() == []


def test_private_jobs_only_go_to_providers_that_dont_keep_inputs(root, monkeypatch):
    freellm.set_key("gemini", "AIza" + "b" * 30)
    freellm.set_key("openrouter", "sk-or-" + "c" * 30)
    monkeypatch.setattr(freellm, "_http", FakeHTTP())
    assert freellm.ready() and not freellm.ready(private=True)
    with pytest.raises(freellm.Unavailable):
        freellm.text("my inbox", private=True)
    freellm.set_key("cerebras", "csk-" + "d" * 30)
    assert freellm.text("my inbox", private=True)[1] == "cerebras"
    s = settingsmod.Settings()
    s.free_private_providers = ["gemini"]                  # his call to make
    assert freellm.usable(private=True, s=s) == ["gemini"]


def test_model_is_picked_from_the_live_list_and_prompt_size_is_respected(root, monkeypatch):
    freellm.set_key("groq", "gsk_" + "a" * 30)
    freellm.set_key("gemini", "AIza" + "b" * 30)
    http = FakeHTTP()
    monkeypatch.setattr(freellm, "_http", http)
    assert freellm.model_for("groq") == "llama-3.3-70b-versatile"
    s = settingsmod.Settings()
    s.free_models = {"groq": "pinned-model"}
    assert freellm.model_for("groq", s) == "pinned-model"
    assert freellm.model_for("openrouter") == "openrouter/free"
    assert freellm.model_for("gemini") == "gemini-flash-latest"   # not -lite
    http.calls.clear()
    big = "x" * 100_000                    # too big for Groq's free tier
    assert freellm.text(big)[1] == "gemini"
    assert [n for n, what, *_ in http.calls if what == "completions"] == ["gemini"]


# ---------------------------------------------------- routing in llm/tasks
def test_bulk_jobs_go_free_only_past_the_budget(root, monkeypatch):
    freellm.set_key("cerebras", "csk-" + "d" * 30)
    http = FakeHTTP(cerebras='{"keep": []}')
    monkeypatch.setattr(freellm, "_http", http)
    claude = []

    async def fake_sdk(*a, **k):           # reached only when Claude is chosen
        claude.append(1)
        raise RuntimeError("no sdk in tests")
    monkeypatch.setattr(llm, "_bulk", llm._bulk)
    assert budget.route("triage") == "claude"              # under budget
    assert llm._bulk("mail", "sys", "triage", plain=True) is None
    monkeypatch.setattr(budget, "level", lambda s=None, max_age=120.0: "save")
    assert budget.route("triage") == "free"
    assert budget.route("briefing") == "claude"            # not a bulk job
    res = llm._bulk("mail", "sys", "triage", plain=True)
    assert (res.text, res.error, res.cost_usd) == ('{"keep": []}', "", 0.0)
    assert llm._bulk("mail", "sys", "triage", plain=False) is None   # tools: Claude
    # no provider for it -> Claude, as before
    freellm.set_key("cerebras", "")
    assert budget.route("triage") == "claude"
    assert llm._bulk("mail", "sys", "triage", plain=True) is None
    assert claude == []


def test_free_always_jobs_skip_claude_even_under_budget(root, monkeypatch):
    freellm.set_key("gemini", "AIza" + "b" * 30)
    monkeypatch.setattr(freellm, "_http", FakeHTTP())
    s = settingsmod.Settings()
    assert budget.route("picks", s) == "claude"
    s.budget_free_always = ["picks"]
    assert budget.route("picks", s) == "free"
    assert budget.route("reflect", s) == "claude"   # private: gemini may not see it


def test_while_limited_a_bulk_job_fails_at_once_without_claude(root, monkeypatch):
    budget.note_limit("You've hit your weekly limit · resets 3pm")
    res = llm._bulk("notes", "sys", "reflect", plain=True)
    assert res is not None and "Claude limit hit" in res.error and not res.text
    monkeypatch.setattr(llm, "run_async", llm.run_async)
    with pytest.raises(RuntimeError, match="Claude limit hit"):
        llm.text("notes", "sys", model="claude-sonnet-5-5", job="reflect")


def test_a_broken_budget_never_breaks_a_call(root, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(budget, "status", boom)
    assert budget.level() == "normal"
    monkeypatch.setattr(budget, "route", boom)
    assert llm._bulk("x", "y", "triage", plain=True) is None


def test_donnas_own_tasks_drop_to_the_cheaper_model_past_the_budget(root, monkeypatch):
    s = settingsmod.Settings()
    assert budget.task_model("claude-opus-5-5", "self", s) == "claude-opus-5-5"
    monkeypatch.setattr(budget, "level", lambda s=None, max_age=120.0: "save")
    assert budget.task_model("claude-opus-5-5", "self", s) == "claude-sonnet-5-5"
    assert budget.task_model("claude-opus-5-5", "person", s) == "claude-opus-5-5"
    s.budget_enabled = False
    assert budget.task_model("claude-opus-5-5", "self", s) == "claude-opus-5-5"


def test_task_store_remembers_who_started_a_task(root):
    import sqlite3
    path = str(root / "tasks.db")
    db = sqlite3.connect(path)             # a database from before `origin`
    db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, person_id TEXT NOT NULL,"
               " kind TEXT NOT NULL, title TEXT NOT NULL, brief TEXT NOT NULL,"
               " context TEXT NOT NULL DEFAULT '', workspace TEXT NOT NULL,"
               " folder TEXT NOT NULL, state TEXT NOT NULL, session_id TEXT,"
               " started REAL NOT NULL, updated REAL NOT NULL,"
               " last_update TEXT NOT NULL DEFAULT '',"
               " artifacts TEXT NOT NULL DEFAULT '[]', pending_question TEXT,"
               " pending_replies TEXT NOT NULL DEFAULT '[]',"
               " result TEXT NOT NULL DEFAULT '', cost_usd REAL NOT NULL DEFAULT 0,"
               " error TEXT NOT NULL DEFAULT '')")
    db.execute("INSERT INTO tasks (id, person_id, kind, title, brief, workspace,"
               " folder, state, started, updated) VALUES ('old', 'alex',"
               " 'general', 't', 'b', 'w', 'f', 'done', 1, 1)")
    db.commit()
    db.close()
    store = TaskStore(path)
    assert store.get("old")["origin"] == "person"
    store.insert(id="new", person_id="alex", kind="general", title="t",
                 brief="b", workspace="w", folder="f", state="queued",
                 session_id=None, started=2, updated=2, artifacts=[],
                 pending_replies=[], origin="self")
    assert store.get("new")["origin"] == "self"
    store.close()


def test_donnas_own_task_requests_wait_while_the_week_is_in_reserve(root, monkeypatch):
    started = []
    tm = types.SimpleNamespace(
        start_task=lambda pid, kind, brief, context="", size="small",
        origin="person": started.append((brief, origin)) or "t1",
        reply=lambda pid, tid, text: True)
    proactive.request("start_task", kind="general", brief="Prep the quiz")
    proactive.request("reply", task_id="a1", text="status?")
    monkeypatch.setattr(proactive, "_budget_level", lambda: "reserve")
    assert proactive.consume_requests(types.SimpleNamespace(tasks=tm)) == 1
    assert started == []                    # held, and still on file
    monkeypatch.setattr(proactive, "_budget_level", lambda: "save")
    assert proactive.consume_requests(types.SimpleNamespace(tasks=tm)) == 1
    assert started == [("Prep the quiz", "self")]


# ------------------------------------------------- found by the ship gate
def test_a_reply_that_only_mentions_limits_is_not_a_limit(root):
    for text in ("Good news: you haven't hit your weekly limit yet, you're at 10%.",
                 "He wrote: \"You've hit your weekly limit\" in the email.",
                 "Claude budget: LIMITED (Claude reported the limit is hit)",
                 "You've hit your weekly limit " + "and here is a long essay " * 20,
                 "", None):
        assert not budget.is_limit(text)
    for text in ("You've hit your weekly limit · resets 3pm (America/New_York)",
                 "You’ve hit your limit · resets 3pm",
                 "You've hit your 5-hour limit · resets 9:30pm",
                 "Claude AI usage limit reached|1791060000"):
        assert budget.is_limit(text)


class _FakeSDK:
    """Just enough of claude_agent_sdk for llm.run_async."""

    def __init__(self, result, is_error=False, subtype="success"):
        class ResultMessage:
            pass

        class AssistantMessage:
            pass
        self.ResultMessage, self.AssistantMessage = ResultMessage, AssistantMessage
        self.TextBlock = self.ToolUseBlock = type("B", (), {})
        self.ClaudeAgentOptions = lambda **kw: types.SimpleNamespace(**kw)
        m = ResultMessage()
        m.session_id, m.total_cost_usd, m.num_turns = "s", 0.0, 1
        m.is_error, m.subtype, m.errors, m.result = is_error, subtype, [], result

        async def query(prompt, options):
            yield m
        self.query = query


def _run_with(monkeypatch, sdk):
    import sys
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)
    return llm.run("hi", "sys", model="claude-sonnet-5-5")


def test_run_notes_claudes_limit_notice_but_not_talk_about_limits(root, monkeypatch):
    spend(root, 400, time.time() - 3600)
    res = _run_with(monkeypatch, _FakeSDK(
        "You haven't hit your weekly limit yet; you've hit your stride."))
    assert not res.error and budget.limited_until() == 0
    assert "observed_cap" not in budget._read("state.json")
    # the real notice, the way the CLI returns it (an error result whose
    # subtype is still "success")
    res = _run_with(monkeypatch, _FakeSDK(
        "You've hit your weekly limit · resets 3pm (America/New_York)",
        is_error=True))
    until = budget.limited_until()
    assert until and time.localtime(until).tm_hour == 15
    assert budget._read("state.json")["observed_cap"] == pytest.approx(400)
    _run_with(monkeypatch, _FakeSDK("all good"))        # it works again
    assert budget.limited_until() == 0


def test_an_explicit_cap_replaces_a_measured_one(root):
    spend(root, 400, time.time() - 3600)
    budget.note_limit("You've hit your weekly limit · resets 3pm")
    assert budget.status().weekly_cap_usd == pytest.approx(400)
    budget.set_policy("budget_weekly_cap_usd", "3000")
    assert budget.status().weekly_cap_usd == 3000


def test_set_policy_range_checks_and_odd_state_files_dont_crash(root):
    for name, value in (("budget_week_reset_hour", "99"),
                        ("budget_week_reset_day", "xyz"),
                        ("budget_weekly_cap_usd", "-5")):
        with pytest.raises(ValueError):
            budget.set_policy(name, value)
    os.makedirs(root / "donna" / "budget", exist_ok=True)
    for junk in ('"a string"', '{"limited_until": "abc", "rate": 7}', "[1]",
                 '{"rate": {"seven_day": "x"}}'):
        (root / "donna" / "budget" / "state.json").write_text(junk)
        assert budget.limited_until() == 0
        assert budget.status(S(), now=at(5, 9)).level == "normal"
    (root / "donna" / "budget" / "usage.json").write_text('{"files": 3, "hours": []}')
    assert budget.status(S(), now=at(5, 9)).level == "normal"


def test_a_saved_key_never_leaves_inside_a_prompt(root, monkeypatch):
    gem, cer = "AIza" + "b" * 30, "csk-" + "d" * 30
    freellm.set_key("gemini", gem)
    freellm.set_key("cerebras", cer)
    http = FakeHTTP()
    monkeypatch.setattr(freellm, "_http", http)
    freellm.text(f"user: here is my gemini key {gem} thanks", f"sys {cer}",
                 private=True)
    sent = json.dumps([body for *_, body in http.calls if body])
    assert gem not in sent and cer not in sent and "[gemini key]" in sent
    assert freellm.redact(f"x {gem} y") == "x [gemini key] y"


def test_a_key_that_fails_its_test_does_not_replace_a_working_one(root, monkeypatch):
    good, bad = "gsk_" + "a" * 30, "gsk_" + "z" * 30
    http = FakeHTTP()
    monkeypatch.setattr(freellm, "_http", http)
    assert freellm.replace_key("groq", good).startswith("Saved the groq key")
    http.replies = {"groq": http_error(401)}
    out = freellm.replace_key("groq", bad)
    assert out.startswith("Not saved") and bad not in out
    assert freellm.key_for("groq") == good and freellm.usable() == ["groq"]
    with pytest.raises(ValueError):
        freellm.replace_key("groq", "")
    assert stat.S_IMODE(os.stat(root / "donna" / "secrets").st_mode) == 0o700


def test_free_path_keeps_to_the_callers_deadline(root, monkeypatch):
    freellm.set_key("cerebras", "csk-" + "d" * 30)
    freellm.set_key("groq", "gsk_" + "a" * 30)
    seen = []

    def slow(url, key, body=None, timeout=60.0):
        seen.append(round(timeout))
        raise OSError("timed out")
    monkeypatch.setattr(freellm, "_http", slow)
    s = settingsmod.Settings()
    s.free_models = {"cerebras": "m", "groq": "m"}
    with pytest.raises(freellm.Unavailable):
        freellm.text("x", s=s, timeout=40)
    assert seen and max(seen) <= 40


def test_a_task_engine_from_before_the_deploy_still_gets_the_request(root):
    """proactive hot-reloads; tasks.py waits for the idle restart, so for a
    while start_task has no `origin` parameter."""
    started = []
    tm = types.SimpleNamespace(
        start_task=lambda pid, kind, brief, context="", size="small":
            started.append(brief) or "t1")
    proactive.request("start_task", kind="general", brief="Prep the quiz")
    assert proactive.consume_requests(types.SimpleNamespace(tasks=tm)) == 1
    assert started == ["Prep the quiz"]
    done = open(root / "donna" / "proactive" / "requests" / "done.jsonl").read()
    assert '"result": "t1"' in done and "error" not in done


def test_a_request_held_too_long_is_dropped_not_fired_late(root, monkeypatch):
    started = []
    tm = types.SimpleNamespace(start_task=lambda *a, **k: started.append(a) or "t")
    proactive.request("start_task", kind="general", brief="Prep Monday's quiz")
    d = root / "donna" / "proactive" / "requests"
    [name] = [n for n in os.listdir(d) if n.endswith(".json")]
    old = time.time() - 2 * 86400
    os.utime(d / name, (old, old))
    monkeypatch.setattr(proactive, "_budget_level", lambda: "reserve")
    assert proactive.consume_requests(types.SimpleNamespace(tasks=tm)) == 1
    assert started == [] and "dropped" in open(d / "done.jsonl").read()


def test_reflect_is_not_held_when_the_budget_is_off(root, monkeypatch):
    from donna import daemon
    budget.note_limit("You've hit your weekly limit · resets 3pm")
    hub = types.SimpleNamespace(settings=settingsmod.Settings())
    assert daemon.Donna._reflect_held(hub) is True
    hub.settings.budget_enabled = False
    assert daemon.Donna._reflect_held(hub) is False
    monkeypatch.setattr(budget, "limited_until",
                        lambda *a: (_ for _ in ()).throw(OSError("x")))
    hub.settings.budget_enabled = True
    assert daemon.Donna._reflect_held(hub) is False
