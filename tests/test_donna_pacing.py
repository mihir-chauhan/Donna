"""Even burn of each plan's week to its reset (pacing.py), the hourly SAVE
level in budget.py and `engine force pace`. Temp data, fake transcripts and
fake Codex rollouts only: no Claude, no Codex, no network."""
import datetime as dt
import json
import os
import time
from zoneinfo import ZoneInfo

import pytest

from donna import budget, engine, pacing, settings as settingsmod

TZ = ZoneInfo("America/Chicago")
H = 3600


def at(day, hour=12, minute=0):
    """Epoch for a local time in the week of Fri Oct 2, 2026 10pm."""
    return dt.datetime(2026, 10, day, hour, minute, tzinfo=TZ).timestamp()


START, RESET = at(2, 22), at(9, 22)       # a Claude week: Fri 10pm -> Fri 10pm


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "donna"))
    monkeypatch.setenv("DONNA_ENGINE_DIR", str(tmp_path / "engine"))
    monkeypatch.setenv("DONNA_CLAUDE_PROJECTS", str(tmp_path / "projects"))
    monkeypatch.setenv("DONNA_CODEX_SESSIONS", str(tmp_path / "codex"))
    monkeypatch.setattr(budget, "_cached", (0.0, None))
    monkeypatch.setattr(pacing, "_cached", (0.0, ""))
    monkeypatch.setattr(budget, "KEEP_DAYS", (time.time() - at(1)) / 86400 + budget.KEEP_DAYS)
    monkeypatch.setattr(pacing, "CODEX_KEEP_DAYS", (time.time() - at(1)) / 86400 + 9)
    os.makedirs(tmp_path / "projects")
    os.makedirs(tmp_path / "codex")
    return tmp_path


def S(**kw):
    s = settingsmod.Settings()
    s.budget_weekly_cap_usd, s.budget_reserve_frac, s.budget_auto_calibrate = 1680.0, 0.2, False
    s.budget_week_reset_day, s.budget_week_reset_hour, s.budget_pace = "fri", 22, "hour"
    s.quiet_tz = TZ.key
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def spend(root, usd, when, n=[0]):
    """One assistant turn worth `usd` (Opus output tokens at $25/M)."""
    n[0] += 1
    d = root / "projects" / "-Users-x-proj"
    os.makedirs(d, exist_ok=True)
    ts = dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    rec = {"type": "assistant", "timestamp": ts, "message": {
        "id": f"m{n[0]}", "model": "claude-opus-5-5",
        "usage": {"output_tokens": int(round(usd / 25 * 1e6))}}}
    with open(d / "s.jsonl", "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def codex_reading(root, when, weekly, reset, five=0.0, five_reset=0.0, name="r.jsonl"):
    """One Codex token_count event as the CLI writes it to its rollout file."""
    ts = dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    rec = {"timestamp": ts, "type": "event_msg", "payload": {
        "type": "token_count", "info": {}, "rate_limits": {
            "limit_id": "codex",
            "primary": {"used_percent": five, "window_minutes": 300, "resets_at": five_reset or reset},
            "secondary": {"used_percent": weekly, "window_minutes": 10080, "resets_at": reset}}}}
    d = root / "codex" / "2026" / "10"
    os.makedirs(d, exist_ok=True)
    with open(d / name, "a") as fh:
        fh.write(json.dumps(rec) + "\n")


# -------------------------------------------------------------- the math
def test_on_pace_week_ends_at_100_percent_right_at_the_reset():
    """Every hour using exactly its slice uses the whole quota, no sooner."""
    reset = 168.53 * H                  # a Codex-style reset at :31, not on the hour
    used, t, slices = 0.0, 0.0, []
    while t < reset:
        sl = pacing.slice_at(t, used, 100.0, reset)
        slices.append(sl)
        used += sl
        t += H
    assert used == pytest.approx(100.0)
    assert slices[0] == pytest.approx(100 / 168.53)
    assert slices[-1] == pytest.approx(100 / 168.53 * 0.53)     # the part-hour gets its part
    assert pacing.slice_at(reset, 50.0, 100.0, reset) == 0.0


def test_a_heavy_hour_takes_from_later_hours_and_a_quiet_one_gives():
    reset = 100 * H
    assert pacing.slice_at(H, 10.0, 100.0, reset) == pytest.approx(90 / 99)
    assert pacing.slice_at(H, 0.0, 100.0, reset) == pytest.approx(100 / 99)
    assert pacing.slice_at(H, 100.0, 100.0, reset) == 0.0
    assert pacing.slice_at(99.5 * H, 40.0, 100.0, reset) == pytest.approx(60.0)   # last half-hour: all


# ------------------------------------------------------------------ claude
def test_claude_slices_follow_the_week_and_todays_table(root):
    s = S()
    p = pacing.claude(s, now=at(2, 22, 30), hours={})
    assert (p.window_start, p.reset_at, p.quota) == (START, RESET, 1680.0)
    assert p.hour_slice == pytest.approx(10.0)          # 1680 / 168 h
    assert [h[0] for h in p.hours] == [at(2, 22), at(2, 23)]    # today, from the window start
    assert p.day_slice == pytest.approx(20.0)
    p = pacing.claude(s, now=at(3, 10, 30), hours={})   # nothing used for 12 h: bigger slices
    assert p.hour_slice == pytest.approx(1680 / 156)
    assert p.hour_start == at(3, 10)
    assert len(p.hours) == 24 and p.hours[10][0] == at(3, 10)
    assert p.hours[10][2] == 0 and p.hours[11][2] is None   # now has a reading, the future none
    assert p.day_slice == pytest.approx(sum(1680 / (156 + 10 - i) for i in range(11)) + 13 * 1680 / 156)
    spend(root, 100, at(3, 11, 5))
    p = pacing.claude(s, now=at(3, 12, 0))
    assert p.used == pytest.approx(100)
    assert p.hour_slice == pytest.approx((1680 - 100) / (RESET - at(3, 12)) * H)
    assert p.hours[11][1:] == [pytest.approx(1680 / 155), pytest.approx(100.0)]
    assert (p.paced_hour, p.paced_day) == (0, 0)     # "-Users-x-proj" is not AJAP's
    p = pacing.claude(S(budget_pace_tasks=["x-proj"]), now=at(3, 12, 0))
    assert p.paced_day == pytest.approx(100)


def test_hourly_level_saves_when_the_hours_slice_is_spent_and_resets_next_hour(root):
    s = S()
    spend(root, 4, at(3, 10, 5))
    st = budget.status(s, now=at(3, 10, 30))
    assert (st.pace, st.level) == ("hour", "normal")
    assert st.hour_budget_usd == pytest.approx(1680 / 156) and st.hour_usd == pytest.approx(4)
    assert st.usable_usd == 1680.0                     # all of it, nothing held to the end
    spend(root, 7, at(3, 10, 40))                       # 11 > the hour's 10.77
    assert budget.status(s, now=at(3, 10, 50)).level == "save"
    st = budget.status(s, now=at(3, 11, 1))             # a new hour, a new slice
    assert st.level == "normal" and st.hour_usd == 0
    assert st.hour_budget_usd == pytest.approx((1680 - 11) / ((RESET - at(3, 11)) / H))


def test_hourly_reserve_is_how_far_ahead_of_the_even_line(root):
    s = S()                                             # reserve 0.2 of 1680 = 336
    spend(root, 300, at(3, 1))
    assert budget.status(s, now=at(3, 2, 30)).level == "normal"   # ahead, under the margin
    spend(root, 100, at(3, 1, 30))                      # 400: 23.8% ahead of ~2.7% gone
    assert budget.status(s, now=at(3, 2, 30)).level == "reserve"
    # late in the week the same 400 is behind the line: no reserve
    assert budget.status(s, now=at(5, 2, 30)).level == "normal"
    spend(root, 1300, at(8, 1))                         # the cap itself
    assert budget.status(s, now=at(9, 2)).level == "reserve"
    # the per-day rule is still there to go back to
    assert budget.status(S(budget_pace="day"), now=at(3, 2, 30)).usable_usd == pytest.approx(1344)


def test_report_and_texted_report_show_the_hour(root):
    s = S()
    spend(root, 5, at(3, 10, 5))
    out = budget.report(s)
    assert "paced to use all of it by the reset" in out and "This hour:" in out
    texted = budget.report(s, dollars=False)
    assert "$" not in texted and "an hour's slice is" in texted


# ------------------------------------------------------------------- codex
def test_codex_meter_reads_rollouts_incrementally_and_keeps_the_high_water(root):
    reset = at(9, 2, 31)
    codex_reading(root, at(3, 9, 10), 20.0, reset)
    codex_reading(root, at(3, 9, 50), 23.0, reset)
    codex_reading(root, at(3, 10, 5), 22.0, reset)      # concurrent sessions: a lower echo
    assert len(pacing.codex_samples(now=at(3, 10, 30))) == 3
    with open(root / "codex" / "2026" / "10" / "r.jsonl", "a") as fh:   # odd lines are skipped
        fh.write('["rate_limits", "used_percent"]\n{"rate_limits": {"secondary": {"used_percent": "x",'
                 ' "resets_at": 5}}, "timestamp": "2026-10-03T10:00:00Z"}\n')
    codex_reading(root, at(3, 10, 20), 25.0, reset)
    assert len(pacing.codex_samples(now=at(3, 10, 30))) == 4    # only the new line read
    p = pacing.codex(S(), now=at(3, 10, 30))
    assert (p.unit, p.quota, p.reset_at) == ("%", 100.0, reset)
    assert p.window_start == reset - 7 * 86400
    assert p.used == 25.0 and p.hour_used == pytest.approx(2.0)     # 23 at 10:00 -> 25
    assert p.hour_slice == pytest.approx(77 / ((reset - at(3, 10)) / H))
    assert not p.out and p.room < 0                     # 2 points is past a 0.56-point hour


def test_codex_used_up_or_its_5_hour_limit_takes_no_work(root):
    reset = at(9, 2, 31)
    codex_reading(root, at(3, 9), 100.0, reset)
    p = pacing.codex(S(), now=at(3, 10))
    assert p.out.startswith("weekly limit used up") and p.room == -1 and p.hour_slice == 0
    codex_reading(root, at(3, 9, 30), 60.0, at(10, 3), five=100.0, five_reset=at(3, 12), name="b.jsonl")
    p = pacing.codex(S(), now=at(3, 10))
    assert p.out.startswith("5-hour limit used up")


def test_codex_window_that_ended_starts_a_full_week_at_the_next_use(root):
    codex_reading(root, at(3, 9), 100.0, at(4, 2))
    p = pacing.codex(S(), now=at(5, 12, 20))
    assert not p.out and p.reset_at == at(5, 12, 20) + 7 * 86400
    assert p.hour_slice == pytest.approx(100 / 168, rel=0.01)
    assert "next use" in p.note
    assert not pacing.codex(S(), now=at(5, 12), samples=[]).known


# ------------------------------------------------------------------ choose
def test_choose_goes_where_the_hour_has_more_room(root, monkeypatch):
    def fake(c_room, x_room, c_out="", x_out=""):
        def paces(s=None, now=None):
            c = pacing.Pace("claude", unit="$", quota=100, hour_slice=10,
                            hour_used=10 * (1 - c_room), out=c_out)
            x = pacing.Pace("codex", quota=100, hour_slice=1, hour_used=1 - x_room, out=x_out)
            return {"claude": c, "codex": x}
        monkeypatch.setattr(pacing, "all_paces", paces)
        return pacing.choose(S(), max_age=0)
    assert fake(0.2, 0.9) == "codex"
    assert fake(0.9, 0.2) == "claude"
    assert fake(0.5, 0.5) == "claude"                   # a tie stays on Claude
    assert fake(0.1, 0.9, x_out="weekly limit used up") == "claude"
    assert fake(0.9, 0.0, c_out="limit noted") == "codex"
    monkeypatch.setattr(pacing, "all_paces", lambda s=None, now=None: 1 / 0)
    assert pacing.choose(S(), max_age=0) == "claude"   # can't tell: Claude


def test_engine_force_pace_follows_the_choice_and_a_refusal_still_flips(root, monkeypatch):
    pick = ["codex"]
    monkeypatch.setattr(pacing, "choose", lambda s=None, max_age=120.0: pick[0])
    monkeypatch.setenv("DONNA_ENGINE_NO_TEXT", "1")
    assert engine.current(S()) == engine.CLAUDE         # unforced: as before
    assert "force: pace" in engine.force("pace")
    assert engine.forced() == engine.PACE
    assert engine.current(S()) == engine.CODEX
    pick[0] = "claude"
    assert engine.current(S()) == engine.CLAUDE
    engine.flip_to_codex("You've hit your weekly limit", source="test")
    assert engine.current(S()) == engine.CODEX          # Claude refused: Codex until it's back
    assert engine.current(S(codex_failover=False)) == engine.CLAUDE
    assert engine.monitor_tick(force_run=True, s=S(), prober=lambda: (False, "x")) != "forced"
    with pytest.raises(ValueError):
        engine.force("gemini")
    engine.force("auto")
    assert engine.forced() == ""


# --------------------------------------------------------------------- log
def test_one_log_line_per_provider_per_hour(root):
    s = S()
    codex_reading(root, at(3, 9), 30.0, at(9, 2, 31))
    pacing.all_paces(s, now=at(3, 10, 5))
    pacing.all_paces(s, now=at(3, 10, 50))
    pacing.all_paces(s, now=at(3, 11, 1))
    rows = [json.loads(x) for x in open(os.path.join(budget.root(), "pacing.jsonl"))]
    assert [(r["provider"], r["hour"][-5:]) for r in rows] == [
        (pr, time.strftime("%H:00", time.localtime(at(3, hr))))      # the log is in the machine's time
        for hr in (10, 11) for pr in ("claude", "codex")]
    assert rows[3]["prev_hour_slice"] == pytest.approx(70 / ((at(9, 2, 31) - at(3, 10)) / H), rel=1e-3)


def test_pace_command_is_a_dry_run_of_both_providers(root, capsys, monkeypatch):
    codex_reading(root, time.time() - 60, 40.0, time.time() + 3 * 86400)
    assert budget.main(["pace"]) == 0
    out = capsys.readouterr().out
    assert "CLAUDE:" in out and "CODEX:" in out and "<- now" in out and "Next run goes to:" in out
    assert budget.main(["pace", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["codex"]["used"] == 40.0 and "room" in data["claude"]
    assert budget.set_policy("budget_pace", "day") == 'budget_pace = "day"'
    with pytest.raises(ValueError):
        budget.set_policy("budget_pace", "minute")


# ------------------------------------------------------------- AJAP tasks
@pytest.fixture
def harness(root, monkeypatch):
    """A task manager with fake clients; every one made is shut down after."""
    from donna import tasks as tmod
    from tests.test_donna_tasks import FakeClient
    made = []
    real = tmod.TaskManager.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        self.pace_poll = 0.02
        made.append(self)
    monkeypatch.setattr(tmod.TaskManager, "__init__", init)
    monkeypatch.setattr(engine, "_notify", lambda text: None)
    room = {"claude": True, "codex": True}
    monkeypatch.setattr(pacing, "has_room", lambda name, s=None: room[name])
    monkeypatch.setattr(pacing, "next_hour", lambda now=None: time.time() - 59.7)   # "next hour" in 0.3 s
    yield room
    for tm in made:
        try:
            tm.shutdown(timeout=5)
        except Exception:
            pass
    FakeClient.instances.clear()


def _events(h, tid):
    return [json.loads(x) for x in open(os.path.join(h.tm.logs_dir, f"{tid}.jsonl"))]


def test_only_ajap_tasks_are_paced():
    s = S()
    assert pacing.paced_task({"title": "AJAP stalled queue recovery"}, s)
    assert pacing.paced_task({"title": "x", "folder": "/w/ajap-queue-fix-task"}, s)
    assert not pacing.paced_task({"title": "DJ project new sets", "folder": "/w/dj-project-x"}, s)
    assert not pacing.paced_task({"title": "AJAP"}, S(budget_pace_tasks=[]))


def test_an_ajap_turn_waits_for_the_hours_room_with_its_slot_given_back(harness, tmp_path):
    from tests.test_donna_tasks import Harness, _result
    prompts, ids = [], []

    async def script(h, c, prompt):
        prompts.append(prompt)
        if len(prompts) == 1:            # the owner watchdog's next message arrives mid-run,
            h.tm.store.update(ids[0], pending_replies=["next queue check"])
            harness["claude"] = False    # and this hour's Claude share is now used
            return [_result("checked once")]
        return [_result("checked twice")]

    h = Harness(tmp_path, script)
    ids.append(h.tm.start_task("alex", "general", "AJAP stalled queue recovery"))
    tid = ids[0]
    assert h.wait_for(lambda: any(e["event"] == "pace_wait" for e in _events(h, tid)), timeout=10)
    assert "Paced: this hour's Claude share is used" in h.tm.store.get(tid)["last_update"]
    assert len(prompts) == 1 and not h.tm._rt[tid].holding_slot      # held, slot free
    harness["claude"] = True                                          # the next hour
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", timeout=10)
    assert len(prompts) == 2 and "next queue check" in prompts[1]
    assert h.tm.store.get(tid)["result"] == "checked twice"


def test_other_tasks_never_wait_on_the_pace(harness, tmp_path):
    from tests.test_donna_tasks import Harness, _result
    harness["claude"] = harness["codex"] = False

    async def script(h, c, prompt):
        return [_result("done")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "general", "Write the ENGL 105 outline")
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", timeout=10)
    assert not any(e["event"].startswith("pace_") for e in _events(h, tid))


def test_an_ajap_run_starts_on_codex_when_claudes_hour_is_full(harness, tmp_path):
    from claude_agent_sdk import SystemMessage
    from tests.test_donna_tasks import FakeClient, Harness, _result
    harness["claude"] = False

    async def script(h, c, prompt):
        return [_result("on claude")]

    class FakeCodex(FakeClient):
        async def _drive(self, prompt):
            await self.queue.put(SystemMessage(subtype="init", data={"session_id": "codex:t-1",
                                                                     "model": "gpt"}))
            await self.queue.put(_result("on codex", sid="codex:t-1"))

    h = Harness(tmp_path, script)
    h.tm._codex_factory = lambda opts: FakeCodex(opts, None)
    tid = h.tm.start_task("alex", "general", "AJAP Lever fix")
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", timeout=10)
    assert h.tm.store.get(tid)["result"] == "on codex"
    assert any(e["event"] == "pace_engine" and e["engine"] == "codex" for e in _events(h, tid))


def test_donnas_own_recoveries_are_not_held():
    s = S()
    assert not pacing.paced_task({"title": "AJAP applier service down", "origin": "self"}, s)
    assert pacing.paced_task({"title": "AJAP stalled queue recovery", "origin": "person"}, s)


def test_a_reply_during_background_work_never_stops_the_stream(harness, tmp_path):
    """Review round 2: with a stream read pending (background work running), a
    paced reply stays queued and the stream keeps being read; it goes out as
    the next turn once the hour has room."""
    import asyncio
    import threading
    from tests.test_donna_tasks import FakeClient, Harness, _notified, _result, _started
    release, seen = threading.Event(), []

    async def script(h, c, prompt):
        seen.append(prompt)
        if len(seen) > 1:
            return [_result("second turn")]

        async def later():
            while not release.is_set():
                await asyncio.sleep(0.02)
            await c.queue.put(_notified("b1"))
            await c.queue.put(_result("renders done"))
        asyncio.get_running_loop().create_task(later())
        return [_started("b1"), _result("waiting on renders")]

    h = Harness(tmp_path, script, reply_poll=0.05)
    tid = h.tm.start_task("alex", "project", "AJAP Lever fix")
    assert h.wait_for(lambda: len(FakeClient.instances) == 1 and len(seen) == 1)
    harness["claude"] = False
    h.tm.reply("alex", tid, "next queue check")
    time.sleep(0.3)
    assert len(seen) == 1                               # held while b1 runs ...
    release.set()                                       # ... and the stream is still read:
    assert h.wait_for(lambda: any(e["event"] == "result" and "renders done" in str(e.get("result"))
                                  for e in _events(h, tid)), timeout=5)
    assert h.wait_for(lambda: any(e["event"] == "pace_wait" for e in _events(h, tid)), timeout=10)
    assert len(seen) == 1
    harness["claude"] = True
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "done", timeout=10)
    assert len(seen) == 2 and "next queue check" in seen[1]


def test_cancelling_a_waiting_ajap_task_leaves_the_slot_free(harness, tmp_path):
    from tests.test_donna_tasks import Harness, _result
    ids = []

    async def script(h, c, prompt):
        if "AJAP" in prompt:
            h.tm.store.update(ids[0], pending_replies=["next"])
            harness["claude"] = False
        return [_result("ok")]

    h = Harness(tmp_path, script, per_person_concurrency=1)
    ids.append(h.tm.start_task("alex", "general", "AJAP stalled queue recovery"))
    assert h.wait_for(lambda: any(e["event"] == "pace_wait" for e in _events(h, ids[0])), timeout=10)
    h.tm.cancel("alex", ids[0])
    assert h.wait_for(lambda: h.tm.store.get(ids[0])["state"] == "cancelled", timeout=10)
    other = h.tm.start_task("alex", "general", "Write the ENGL 105 outline")
    assert h.wait_for(lambda: h.tm.store.get(other)["state"] == "done", timeout=10)
    assert h.tm._slot("alex")._value == 1


def test_a_big_ajap_turn_is_paid_back_by_waiting_not_by_one_hour(root):
    """One AJAP Codex turn can be ~15% of the week.
    It must hold the next turn ~25 hours (15% / (100%/168h)), not one hour."""
    reset = at(9, 2, 31)
    start = reset - 7 * 86400
    codex_reading(root, start + 600, 15.0, reset)       # one turn, ten minutes in
    s = S()

    def room_at(t):
        pacing._paces = (0.0, None)
        p = pacing.codex(s, now=t)
        return not p.out and p.used < p.line
    assert not room_at(start + 2 * H)                   # the next hour: still in debt
    assert not room_at(start + 24 * H)
    assert room_at(start + 25 * H)                      # 15% of 168 h = 25.2 h, its hour's end
    # unused hours are credit: a week idle for 3 days may catch up at once
    p = pacing.codex(s, now=start + 72 * H)
    end = pacing.hour_floor(start + 72 * H) + H         # the end of that wall-clock hour
    assert p.line == pytest.approx(100 * (end - start) / (7 * 86400)) and p.used < p.line


def test_has_room_uses_the_even_line(root, monkeypatch):
    ahead = pacing.Pace("claude", unit="$", quota=168, used=30, window_start=0, reset_at=168 * H,
                        hour_start=10 * H, hour_slice=1, hour_used=0)
    assert ahead.line == pytest.approx(11)
    monkeypatch.setattr(pacing, "paces", lambda s=None, max_age=60.0: {"claude": ahead})
    assert not pacing.has_room("claude")                # a fresh hour, but 30 > 11: wait
    ahead.used = 10.5
    assert pacing.has_room("claude")
