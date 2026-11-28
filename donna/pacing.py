"""Even burn of each plan's weekly quota, hour by hour, timed to its reset.

The policy: split the whole weekly quota of every model the agents use over
the 7 days, use all of it by the hour, and finish right as it resets.

Each provider has a meter (how much of this window is used, and when the
window resets):

    claude   Claude Code's transcripts priced at API list rates (budget.py),
             against the weekly cap budget.py calibrates; the reset is
             Claude's own (rate-limit event) or budget_week_reset_*.
    codex    Codex CLI's own meter: every `token_count` event in
             ~/.codex/sessions carries the ChatGPT plan's rate_limits (the
             5-hour and the weekly window: used_percent, resets_at). It is
             account-wide, so Codex runs on other machines count too.

The slice for the hour that starts at t is

    slice(t) = (quota - used at t) / max(1, hours from t to the reset)

so an hour that used less leaves more for the hours after it, an hour that
used more takes from them, and the last hour gets whatever is left: the
week ends at 100% right at the reset. A Codex window that has ended starts
again at the next use (it is rolling), so until then the whole next week
is ahead.

Who follows it:
  * AJAP's tasks may start a turn while the window's use is under the even
    line at the end of this hour (quota x share of the window gone by then):
    a turn bigger than an hour's slice is paid back by waiting, unused hours
    can be caught up on, and the week still ends at the quota at the reset.
  * AJAP's tasks (by default AJAP only; settings.budget_pace_tasks
    names them by a word in the title or folder). The slices are the whole
    plan's (every Claude/Codex use on the account counts), so what the owner's
    chat and other work use in an hour leaves AJAP that much less. Each run starts on an
    engine with room this hour (its own one first, so the conversation
    isn't handed over for nothing), and each new turn waits, with its slot
    given back, until the run's engine has room again (tasks.py).
  * budget.status (budget_pace = "hour", opt-in): Claude is at SAVE once this
    hour's slice is spent, so pipelines hold, bulk jobs go free and Donna's
    own tasks drop a model, until the next hour.
  * engine.current() under `python -m donna engine force pace`: each new
    run goes to the provider with more of this hour's slice left; one that
    is used up or refusing is skipped.

`python -m donna budget pace` prints today's slices against actual use per
provider (a dry run: it changes no setting or engine; like every look it
refreshes the meter caches). Every hour the first look writes one line per
provider to <data>/budget/pacing.jsonl, the internal log.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import glob
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from zoneinfo import ZoneInfo

from . import budget
from . import settings as settingsmod

log = logging.getLogger("donna.pacing")

CODEX_SESSIONS = os.path.expanduser("~/.codex/sessions")   # DONNA_CODEX_SESSIONS overrides
CODEX_KEEP_DAYS = 9
WEEK = 7 * 86400
HOUR = 3600
PROVIDERS = ("claude", "codex")


@dataclass
class Pace:
    provider: str
    unit: str = "%"              # "$" (Claude, API list dollars) or "%" (Codex)
    quota: float = 100.0
    used: float = 0.0            # this window so far
    window_start: float = 0.0
    reset_at: float = 0.0
    hour_start: float = 0.0
    hour_slice: float = 0.0      # what this hour may use
    hour_used: float = 0.0
    day_slice: float = 0.0       # today's slices, midnight (or the window start) to midnight (or the reset)
    day_used: float = 0.0
    out: str = ""                # why it can't take work now ("" = it can)
    known: bool = True           # False: no meter reading at all
    paced_hour: float = -1.0     # of hour_used / day_used: the paced (AJAP) tasks' part (-1 = unknown)
    paced_day: float = -1.0
    note: str = ""
    hours: list = field(default_factory=list)   # today: [hour start, slice, used or None (ahead)]

    @property
    def left(self) -> float:
        """What is left of this hour's slice (negative: over it)."""
        return self.hour_slice - self.hour_used

    @property
    def line(self) -> float:
        """The even line at the end of this hour: what the window may have used
        by then if it burns the quota evenly from its start to the reset."""
        span = self.reset_at - self.window_start
        if span <= 0:
            return self.quota
        end = min(self.hour_start + HOUR, self.reset_at)
        return self.quota * max(0.0, min(1.0, (end - self.window_start) / span))

    @property
    def room(self) -> float:
        """The share of this hour's slice still unused; -1 when it can't take work."""
        if self.out or not self.known:
            return -1.0
        if self.hour_slice <= 0:
            return 0.0 if self.used < self.quota else -1.0
        return self.left / self.hour_slice


def hour_floor(t: float) -> float:
    return t - t % HOUR


def slice_at(t: float, used: float, quota: float, reset: float) -> float:
    """The slice of the hour that starts at t, given what was used by t."""
    left = (reset - t) / HOUR
    if left <= 0:
        return 0.0
    return max(0.0, quota - used) / max(1.0, left)


def _today(now: float, tz: ZoneInfo) -> tuple:
    d = dt.datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return d.timestamp(), (d + dt.timedelta(days=1)).timestamp()


def _fill(p: Pace, now: float, tz: ZoneInfo, used_at) -> Pace:
    """Slices for this hour and for today, from `used_at(t)` (window use by t)."""
    p.hour_start = max(hour_floor(now), p.window_start)
    p.used = used_at(now)
    start_used = used_at(p.hour_start)
    p.hour_slice = slice_at(p.hour_start, start_used, p.quota, p.reset_at)
    p.hour_used = max(0.0, p.used - start_used)
    mid, nxt = _today(now, tz)
    t = max(hour_floor(mid), hour_floor(p.window_start))
    end = min(nxt, p.reset_at)
    p.hours, p.day_slice, p.day_used = [], 0.0, 0.0
    day_from = max(mid, p.window_start)
    p.day_used = max(0.0, p.used - used_at(day_from))
    ahead = p.hour_slice           # an hour still ahead gets this hour's slice
    while t < end:
        a = max(t, p.window_start)
        if t <= hour_floor(now):
            u0 = used_at(a)
            sl = slice_at(a, u0, p.quota, p.reset_at)
            got = (used_at(min(t + HOUR, now)) - u0) if t < now else 0.0
            p.hours.append([t, sl, max(0.0, got)])
        else:
            # on pace from here: every full hour gets this hour's slice, a last part-hour its part
            p.hours.append([t, ahead * min(1.0, (p.reset_at - t) / HOUR), None])
        p.day_slice += p.hours[-1][1]
        t += HOUR
    return p


# ------------------------------------------------------------------ claude
def claude(s=None, now: float = None, hours: dict = None) -> Pace:
    s = s or settingsmod.Settings.load()
    now = now or time.time()
    tz = ZoneInfo(s.quiet_tz)
    state = budget._read("state.json")
    p = Pace("claude", unit="$")
    try:
        if hours is None:
            hours = budget.scan()["hours"]
    except Exception as e:
        hours, p.known, p.note = {}, False, f"usage could not be read: {e}"
    p.window_start, p.reset_at = budget.week_window(s, now, state)
    p.quota = budget.weekly_cap(s, state)

    def used_at(t: float) -> float:
        return budget._used(hours, p.window_start, t) if t > p.window_start else 0.0

    _fill(p, now, tz, used_at)
    words = [str(w).lower() for w in (getattr(s, "budget_pace_tasks", None) or []) if str(w).strip()]

    def mine(a: float, b: float) -> float:
        return sum(usd for name, usd, _ in budget._by_project(hours, a, b)
                   if any(w in name.lower() for w in words))
    if words:
        p.paced_hour = mine(p.hour_start, now)
        p.paced_day = mine(max(_today(now, tz)[0], p.window_start), now)
    until = budget.limited_until(now)
    if until:
        p.out = "limit noted until " + budget._when(until)
    else:
        try:
            from . import engine
            p.out = engine.claude_refused(now) or ""
        except Exception as e:
            log.debug("engine state unreadable: %s", e)
    return p


# ------------------------------------------------------------------- codex
def _codex_dir() -> str:
    return os.environ.get("DONNA_CODEX_SESSIONS") or CODEX_SESSIONS


def _sample(line: bytes):
    """[ts, weekly used %, weekly resets_at, weekly window s, 5h used %, 5h resets_at]
    from one rollout line, or None."""
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    rl = (rec.get("payload") or {}).get("rate_limits") or {}
    if not isinstance(rl, dict) or rl.get("limit_id") not in (None, "codex"):
        return None                 # another meter (e.g. "premium" credits), not the plan's week
    sec, pri = rl.get("secondary") or {}, rl.get("primary") or {}
    if not isinstance(sec, dict) or sec.get("used_percent") is None or not sec.get("resets_at"):
        return None
    try:
        ts = dt.datetime.fromisoformat(str(rec.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    pri = pri if isinstance(pri, dict) else {}
    return [ts, float(sec["used_percent"]), float(sec["resets_at"]),
            float(sec.get("window_minutes") or 10080) * 60,
            float(pri.get("used_percent") or 0), float(pri.get("resets_at") or 0)]


def codex_samples(now: float = None) -> list:
    """Every Codex rate-limit reading of the last CODEX_KEEP_DAYS, oldest first.
    Only the bytes appended since the last look are read (cached in
    <data>/budget/codex_meter.json)."""
    now = now or time.time()
    floor = now - CODEX_KEEP_DAYS * 86400
    lock = open(os.path.join(budget.root(), "codex.lock"), "w")
    try:
        for _ in range(20):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(0.25)
        else:
            return sorted(budget._read("codex_meter.json").get("samples") or [])
        cache = budget._read("codex_meter.json")
        files = cache.get("files") if isinstance(cache.get("files"), dict) else {}
        samples = cache.get("samples") if isinstance(cache.get("samples"), list) else []
        seen = set()
        for path in glob.glob(os.path.join(_codex_dir(), "**", "*.jsonl"), recursive=True):
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime < floor:
                continue
            seen.add(path)
            off = int(files.get(path) or 0)
            if st.st_size <= off:
                if st.st_size < off:
                    files[path] = st.st_size
                continue
            try:
                with open(path, "rb") as fh:
                    fh.seek(off)
                    data = fh.read()
            except OSError:
                continue
            end = data.rfind(b"\n") + 1
            for line in data[:end].splitlines():
                if b'"used_percent"' in line and b'"rate_limits"' in line:
                    try:            # one odd line must not take the meter down
                        smp = _sample(line)
                    except (AttributeError, TypeError, ValueError, KeyError):
                        smp = None
                    if smp:
                        samples.append(smp)
            files[path] = off + end
        files = {k: v for k, v in files.items() if k in seen}
        samples = sorted(x for x in samples if x[0] >= floor)
        budget._write("codex_meter.json", {"files": files, "samples": samples})
        return samples
    finally:
        lock.close()


def codex(s=None, now: float = None, samples: list = None) -> Pace:
    s = s or settingsmod.Settings.load()
    now = now or time.time()
    tz = ZoneInfo(s.quiet_tz)
    p = Pace("codex", unit="%", quota=100.0)
    try:
        samples = codex_samples(now) if samples is None else sorted(samples)
    except Exception as e:
        samples, p.note = [], f"Codex meter could not be read: {e}"
    samples = [x for x in samples if x[0] <= now]
    if not samples:
        p.known = False
        p.note = p.note or "no Codex rate-limit reading in the last week"
        p.window_start, p.reset_at = now, now + WEEK
        return _fill(p, now, tz, lambda t: 0.0)
    last = samples[-1]
    if last[2] > now:                       # the current weekly window
        p.reset_at, p.window_start = last[2], last[2] - last[3]
        mine = [x for x in samples if abs(x[2] - last[2]) < 120]
    else:                                   # it ended: the next one starts at the next use
        p.window_start, p.reset_at = now, now + last[3]
        p.note = "weekly window ended " + budget._when(last[2]) + "; the next starts at the next use"
        mine = []

    def used_at(t: float) -> float:
        best = 0.0
        for x in mine:                      # use never goes down inside a window
            if x[0] > t:
                break
            best = max(best, x[1])
        return best

    _fill(p, now, tz, used_at)
    five = max((x for x in mine if x[5] > now), key=lambda x: x[0], default=None)
    if p.used >= 100:
        p.out = "weekly limit used up, resets " + budget._when(p.reset_at)
    elif five and five[4] >= 100:
        p.out = "5-hour limit used up, resets " + budget._when(five[5])
    if not p.out:
        try:
            from . import engine
            st = engine._load()
            fail = budget._num(st.get("last_codex_fail"))
            if fail > budget._num(st.get("last_codex_ok")) and now - fail < 15 * 60 \
                    and "usage limit" in str(st.get("last_codex_error") or "").lower():
                p.out = "Codex refused with its usage limit " + str(int((now - fail) / 60)) + " min ago"
        except Exception as e:
            log.debug("engine state unreadable: %s", e)
    return p


# ------------------------------------------------------------------ choose
def all_paces(s=None, now: float = None) -> dict:
    s = s or settingsmod.Settings.load()
    now = now or time.time()
    out = {}
    for name, fn in (("claude", claude), ("codex", codex)):
        try:
            out[name] = fn(s, now)
        except Exception as e:          # one meter failing must not stop the other
            log.warning("pacing: %s meter failed: %s", name, e)
            out[name] = Pace(name, known=False, note=f"meter failed: {e}")
    _log_hour(out, now)
    return out


# Written from the task runner's worker threads too (asyncio.to_thread): two
# refreshes at once only repeat the work; each assignment is one tuple.
_cached: tuple = (0.0, "")
_paces: tuple = (0.0, None)


def paces(s=None, max_age: float = 60.0) -> dict:
    """all_paces, cached briefly (the task runner asks before every turn)."""
    global _paces
    if time.time() - _paces[0] < max_age and _paces[1]:
        return _paces[1]
    ps = all_paces(s)
    _paces = (time.time(), ps)
    return ps


def paced_task(t: dict, s=None) -> bool:
    """Is this task one whose model use follows the hourly pace (AJAP's)?
    Donna's own small recoveries (origin "self": a service down, a stalled
    queue) never wait; what they use still counts against the hour."""
    if str((t or {}).get("origin") or "person") == "self":
        return False
    s = s or settingsmod.Settings.load()
    words = [str(w).lower() for w in (getattr(s, "budget_pace_tasks", None) or []) if str(w).strip()]
    hay = (str((t or {}).get("title") or "") + " " + os.path.basename(
        str((t or {}).get("folder") or ""))).lower()
    return any(w in hay for w in words)


def has_room(provider: str, s=None) -> bool:
    """May a paced task use `provider` now? True when the meters can't tell."""
    try:
        p = paces(s).get(provider)
    except Exception as e:
        log.warning("pacing unavailable (%s); not holding", e)
        return True
    if p is None or not p.known:
        return True
    # Under the even line, not just under this hour's slice: one AJAP turn can
    # be a large share of Codex's week, so an overshoot is paid back by
    # waiting, and what earlier hours left unused can be caught up on.
    return not p.out and p.used < p.line


def pick_for_task(current: str, s=None) -> str:
    """The engine a paced task's next run starts on: its own one while it has
    room, else the other one if that has room, else "" (wait for the next hour)."""
    other = "codex" if current == "claude" else "claude"
    if has_room(current, s):
        return current
    if has_room(other, s):
        return other
    return ""


def next_hour(now: float = None) -> float:
    return hour_floor(now or time.time()) + HOUR


def choose(s=None, max_age: float = 120.0) -> str:
    """'claude' or 'codex' for the next run: the one with more of this
    hour's slice left. Claude wins a tie, and whenever neither can tell."""
    global _cached
    if time.time() - _cached[0] < max_age and _cached[1]:
        return _cached[1]
    pick = "claude"
    try:
        ps = all_paces(s)
        c, x = ps["claude"], ps["codex"]
        if c.out and not x.out and x.known:
            pick = "codex"
        elif not x.out and x.known and x.room > c.room:
            pick = "codex"
    except Exception as e:
        log.warning("pacing choice unavailable (%s); using Claude", e)
    _cached = (time.time(), pick)
    return pick


def _log_hour(ps: dict, now: float) -> None:
    """One line per provider per hour in pacing.jsonl (the internal log)."""
    h = hour_floor(now)
    if budget._num(budget._read("pacing_state.json").get("logged_hour")) >= h:
        return
    lock = open(os.path.join(budget.root(), "pacing.lock"), "w")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return                      # another process is writing this hour's lines
        state = budget._read("pacing_state.json")
        if budget._num(state.get("logged_hour")) >= h:
            return
        with open(os.path.join(budget.root(), "pacing.jsonl"), "a") as fh:
            for p in ps.values():
                prev = [x for x in p.hours if x[0] == h - HOUR]
                fh.write(json.dumps({
                    "at": round(now), "hour": time.strftime("%Y-%m-%d %H:00", time.localtime(h)),
                    "provider": p.provider, "unit": p.unit, "quota": round(p.quota, 2),
                    "used": round(p.used, 2), "reset_at": round(p.reset_at),
                    "hour_slice": round(p.hour_slice, 3),
                    "prev_hour_slice": round(prev[0][1], 3) if prev else None,
                    "prev_hour_used": round(prev[0][2] or 0, 3) if prev else None,
                    "paced_today": round(p.paced_day, 3) if p.paced_day >= 0 else None,
                    "out": p.out, "known": p.known}) + "\n")
        state["logged_hour"] = h
        budget._write("pacing_state.json", state)
    except OSError as e:
        log.warning("pacing log not written: %s", e)
    finally:
        lock.close()


# ------------------------------------------------------------------ report
def _amt(v: float, unit: str) -> str:
    return f"${v:,.2f}" if unit == "$" else f"{v:.2f}%"


def report(s=None, now: float = None, hourly: bool = True) -> str:
    s = s or settingsmod.Settings.load()
    now = now or time.time()
    ps = all_paces(s, now)
    lines = []
    for p in ps.values():
        share = (p.used / p.quota) if p.quota else 0.0
        lines.append(f"{p.provider.upper()}: {_amt(p.used, p.unit)} of {_amt(p.quota, p.unit)} used"
                     f" ({share:.0%}); window {budget._when(p.window_start)} -> resets "
                     f"{budget._when(p.reset_at)}" + ("" if p.known else " [no reading]"))
        hrs = max(0.0, (p.reset_at - now) / HOUR)
        lines.append(f"  even burn: {_amt(p.hour_slice, p.unit)} per hour"
                     f" ({p.hour_slice / p.quota:.2%} of the week) for {hrs:.0f} more hours"
                     if p.quota else "  even burn: n/a")
        lines.append(f"  this hour: {_amt(p.hour_used, p.unit)} of {_amt(p.hour_slice, p.unit)};"
                     f" today: {_amt(p.day_used, p.unit)} of {_amt(p.day_slice, p.unit)}")
        if p.paced_day >= 0:
            lines.append(f"  AJAP's tasks: {_amt(p.paced_hour, p.unit)} this hour,"
                         f" {_amt(p.paced_day, p.unit)} today")
        if p.out:
            lines.append(f"  can't take work: {p.out}")
        if p.note:
            lines.append(f"  note: {p.note}")
        if hourly:
            for t, sl, got in p.hours:
                mark = "  <- now" if t == hour_floor(now) else ""
                lines.append(f"    {time.strftime('%-I %p', time.localtime(t)):>5}  slice "
                             f"{_amt(sl, p.unit):>9}  used "
                             + (f"{_amt(got, p.unit):>9}" if got is not None else "        -")
                             + mark)
    try:
        lines.append("Next run goes to: " + choose(s, max_age=0))
    except Exception as e:
        lines.append(f"Next run: unknown ({e})")
    return "\n".join(lines)


def as_json(s=None, now: float = None) -> dict:
    return {k: asdict(v) | {"room": v.room} for k, v in all_paces(s, now).items()}
