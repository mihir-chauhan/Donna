"""Donna's Claude budget: how much of the weekly plan limit is used, what
today's share is, and what that means for work that could wait or go
elsewhere.

Usage is read from Claude Code's own transcripts (~/.claude/projects, every
session on this Mac: Donna's chat turns, tasks, subagents, `claude -p`
pipelines) and priced at API list rates. The plan isn't billed in dollars;
the dollar figure is the yardstick the weekly cap is calibrated in (the cap
is what the week had used when Claude last said "weekly limit").

    level     when                                   what changes
    normal    under today's budget                   nothing
    save      today's budget is spent                bulk text jobs go to free
                                                     hosted models (freellm),
                                                     tasks Donna started on her
                                                     own run on the cheaper
                                                     model, pipelines hold
    reserve   the week is into its reserve           same, and Donna starts no
                                                     tasks of her own
    limited   Claude said the limit is hit           bulk jobs go free or fail
                                                     at once (no retry storm)

budget_pace = "day" (the default) is the rule above: the cap minus the
reserve, spread over the days left, checked per day. budget_pace = "hour"
burns the week evenly to its reset (pacing.py): each hour may use (cap -
used so far) / hours left, so the whole cap is used by the reset, and
budget_reserve_frac is how far ahead of that even line the week may run
before Donna stops starting tasks of her own. AJAP's tasks follow the
hourly pace either way (pacing.paced_task, tasks.py).

Chat with the person and the tasks they ask for always run on Claude. Policy
lives in settings (budget_*); `python -m donna budget` reports and checks:

    python -m donna budget                 where things stand
    python -m donna budget report          the same, plus who used what today
    python -m donna budget pace            today's hourly slices vs use, per
                                           provider (Claude, Codex): a dry run
    python -m donna budget check --priority background    exit 10 = hold
    python -m donna budget ask < prompt    answer with a free model only
    python -m donna budget set budget_reserve_frac 0.25    change the policy
    python -m donna budget key groq        save a provider key (read on stdin)
    python -m donna budget test            one tiny call to each free provider
"""
from __future__ import annotations

import datetime as dt
import fcntl
import glob
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from . import settings as settingsmod

log = logging.getLogger("donna.budget")

PROJECTS = os.path.expanduser("~/.claude/projects")   # DONNA_CLAUDE_PROJECTS overrides (tests)
# $/Mtok list rates (input, output) and cache multipliers: the same model as
# the claude-usage skill (adapted from the MIT-licensed claude-code-usage-watch).
RATES = {"opus": (5.0, 25.0), "sonnet": (3.0, 15.0), "haiku": (1.0, 5.0),
         "fable": (5.0, 25.0)}
MULT = {"fresh": 1.0, "read": 0.1, "write_1h": 2.0, "write_5m": 1.25}
KEEP_DAYS = 35
HOLD = 10                 # exit code of `budget check` when work should wait
LEVELS = ("normal", "save", "reserve", "limited")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_LIMIT_RE = re.compile(r"\W{0,3}(?:you(?:'|\u2019)ve hit your (?:\S+ ){0,2}limit"
                       r"|(?:claude )?(?:ai )?usage limit reached)", re.I)
_RESET_RE = re.compile(r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d\d))?\s*(am|pm)",
                       re.I)


def root() -> str:
    d = os.path.join(settingsmod.data_root(), "budget")
    os.makedirs(d, exist_ok=True)
    return d


def _read(name: str) -> dict:
    try:
        with open(os.path.join(root(), name)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _write(name: str, data: dict) -> None:
    path = os.path.join(root(), name)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


# ------------------------------------------------------------------ usage
def turn_cost(u: dict, model: str) -> float:
    m = (model or "").lower()
    bi, bo = next((v for k, v in RATES.items() if k in m), RATES["opus"])
    cc = u.get("cache_creation") or {}
    h1 = cc.get("ephemeral_1h_input_tokens", 0)
    m5 = cc.get("ephemeral_5m_input_tokens", 0)
    if not (h1 or m5):
        h1 = u.get("cache_creation_input_tokens", 0)
    return ((u.get("input_tokens", 0) * MULT["fresh"]
             + u.get("cache_read_input_tokens", 0) * MULT["read"]
             + h1 * MULT["write_1h"] + m5 * MULT["write_5m"]) * bi
            + u.get("output_tokens", 0) * bo) / 1_000_000


def _label(path: str, projects: str) -> str:
    name = os.path.relpath(path, projects).split(os.sep)[0]
    home = os.path.expanduser("~").replace(os.sep, "-")
    return name.replace(home + "-", "~/").replace(home, "~")


def scan(projects: str = None, extra: list = None) -> dict:
    """Bring the usage cache up to date and return it: {"hours": {UTC hour:
    {project: [usd, calls]}}}. Only bytes appended since the last scan are
    read (the first scan reads every transcript once). `extra`: globs of
    stream-json logs kept by pipelines that run `claude -p
    --no-session-persistence` (no transcript), default
    settings.budget_extra_logs."""
    projects = projects or os.environ.get("DONNA_CLAUDE_PROJECTS") or PROJECTS
    if extra is None:
        extra = settingsmod.Settings.load().budget_extra_logs or []
    lock = open(os.path.join(root(), "usage.lock"), "w")
    try:
        for _ in range(20):          # someone else is scanning: wait briefly,
            try:                     # then answer from what is cached
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(0.25)
        else:
            cache = _read("usage.json")
            cache.setdefault("hours", {})
            return cache
        cache = _read("usage.json")
        files, hours = cache.setdefault("files", {}), cache.setdefault("hours", {})
        if not isinstance(files, dict) or not isinstance(hours, dict):
            files, hours = {}, {}
            cache = {"files": files, "hours": hours}
        floor = time.time() - KEEP_DAYS * 86400
        seen_paths = set()
        found = [(p, _label(p, projects)) for p in glob.glob(
            os.path.join(projects, "**", "*.jsonl"), recursive=True)]
        for pattern in extra:
            pattern = os.path.expanduser(pattern)
            found += [(p, "pipeline: " + os.path.basename(os.path.dirname(
                os.path.dirname(p)))) for p in glob.glob(pattern)]
        for path, label in found:
            seen_paths.add(path)
            try:
                st = os.stat(path)
            except OSError:
                continue
            off, tail = files.get(path) or (0, [])
            if st.st_size == off or (not off and st.st_mtime < floor):
                continue
            if st.st_size < off:          # rewritten: don't count it twice
                files[path] = [st.st_size, tail]
                continue
            off, tail = _read_new(path, off, tail, hours, label)
            files[path] = [off, tail]
        for path in [p for p in files if p not in seen_paths]:
            del files[path]
        old = time.strftime("%Y-%m-%dT%H", time.gmtime(floor))
        for h in [h for h in hours if h < old]:
            del hours[h]
        _write("usage.json", cache)
        return cache
    finally:
        lock.close()


def _read_new(path: str, off: int, tail: list, hours: dict, label: str):
    seen = set(tail)
    try:
        with open(path, "rb") as fh:
            fh.seek(off)
            data = fh.read()
    except OSError:
        return off, tail
    end = data.rfind(b"\n") + 1           # whole lines only
    for line in data[:end].splitlines():
        if b'"usage"' not in line or b'"assistant"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        msg = rec.get("message") or {}
        u, mid, ts = msg.get("usage"), msg.get("id"), rec.get("timestamp")
        if rec.get("type") != "assistant" or not u or not mid or not ts \
                or mid in seen:
            continue
        seen.add(mid)
        tail.append(mid)
        cell = hours.setdefault(ts[:13], {}).setdefault(label, [0.0, 0])
        cell[0] += turn_cost(u, msg.get("model"))
        cell[1] += 1
    return off + end, tail[-40:]


def _used(hours: dict, start: float, end: float) -> float:
    """USD in [start, end). Hour buckets are counted by their starting hour."""
    a = time.strftime("%Y-%m-%dT%H", time.gmtime(start))
    b = time.strftime("%Y-%m-%dT%H", time.gmtime(end - 1))
    return sum(c[0] for h, cells in hours.items() if a <= h <= b
               for c in cells.values())


def _by_project(hours: dict, start: float, end: float) -> list:
    a = time.strftime("%Y-%m-%dT%H", time.gmtime(start))
    b = time.strftime("%Y-%m-%dT%H", time.gmtime(end - 1))
    out: dict = {}
    for h, cells in hours.items():
        if a <= h <= b:
            for name, (usd, calls) in cells.items():
                cur = out.setdefault(name, [0.0, 0])
                cur[0] += usd
                cur[1] += calls
    return sorted(((n, v[0], v[1]) for n, v in out.items()),
                  key=lambda r: -r[1])


# ----------------------------------------------------------------- status
@dataclass
class Status:
    level: str = "normal"
    enabled: bool = True
    today_usd: float = 0.0
    daily_budget_usd: float = 0.0
    week_usd: float = 0.0
    weekly_cap_usd: float = 0.0
    usable_usd: float = 0.0          # the cap minus the reserve
    week_start: float = 0.0
    week_end: float = 0.0
    limited_until: float = 0.0
    hour_usd: float = 0.0            # used this hour (budget_pace "hour")
    hour_budget_usd: float = 0.0     # this hour's slice
    pace: str = "day"
    utilization: float | None = None     # Claude's own figure, when recent
    top_today: list = field(default_factory=list)
    error: str = ""


def week_window(s, now: float, state: dict = None) -> tuple:
    """(start, end) of the plan's week around `now`: from Claude's own reset
    time when a recent rate-limit event carried one, else from settings."""
    ra = ((state or {}).get("rate") or {}).get("seven_day") or {} \
        if isinstance((state or {}).get("rate"), dict) else {}
    ra = ra if isinstance(ra, dict) else {}
    end = _num(ra.get("resets_at"))
    if end > now and end - now <= 7 * 86400:
        return end - 7 * 86400, end
    tz = ZoneInfo(s.quiet_tz)
    here = dt.datetime.fromtimestamp(now, tz)
    day = DAYS.index(s.budget_week_reset_day) if s.budget_week_reset_day in DAYS else 5
    start = here.replace(hour=int(s.budget_week_reset_hour), minute=0,
                         second=0, microsecond=0)
    start -= dt.timedelta(days=(here.weekday() - day) % 7)
    if start > here:
        start -= dt.timedelta(days=7)
    return start.timestamp(), (start + dt.timedelta(days=7)).timestamp()


def weekly_cap(s, state: dict = None) -> float:
    """The week's cap in API-list dollars: the measured one when calibrating."""
    state = _read("state.json") if state is None else state
    return float(state.get("observed_cap") if s.budget_auto_calibrate
                 and state.get("observed_cap") else s.budget_weekly_cap_usd)


def hourly(s) -> bool:
    return getattr(s, "budget_pace", "day") == "hour"


def status(s=None, now: float = None, hours: dict = None) -> Status:
    s = s or settingsmod.Settings.load()
    now = now or time.time()
    state = _read("state.json")
    out = Status(enabled=bool(s.budget_enabled))
    try:
        if hours is None:
            hours = scan()["hours"]
    except Exception as e:           # a report that can't read still answers
        out.error, hours = f"{type(e).__name__}: {e}", {}
    out.week_start, out.week_end = week_window(s, now, state)
    tz = ZoneInfo(s.quiet_tz)
    midnight = dt.datetime.fromtimestamp(now, tz).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()
    out.today_usd = _used(hours, midnight, now + 3600)
    out.week_usd = _used(hours, out.week_start, now + 3600)
    out.top_today = _by_project(hours, midnight, now + 3600)[:8]
    out.weekly_cap_usd = weekly_cap(s, state)
    out.usable_usd = out.weekly_cap_usd * (1 - float(s.budget_reserve_frac))
    ahead = line = 0.0      # the even line (share of the week gone) and how far use is past it
    if hourly(s):
        from . import pacing
        p = pacing.claude(s, now, hours)
        out.pace, out.usable_usd = "hour", out.weekly_cap_usd
        out.hour_usd, out.hour_budget_usd = p.hour_used, p.hour_slice
        out.daily_budget_usd = float(s.budget_daily_usd) or p.day_slice
        span = out.week_end - out.week_start
        line = (now - out.week_start) / span if span > 0 else 1.0
        ahead = (out.week_usd / out.weekly_cap_usd if out.weekly_cap_usd else 1.0) - line
    elif s.budget_daily_usd:
        out.daily_budget_usd = float(s.budget_daily_usd)
    else:      # what is left of the usable week, spread over the days left
        before = _used(hours, out.week_start, max(out.week_start, midnight))
        days = max(1.0, (out.week_end - max(midnight, out.week_start)) / 86400)
        out.daily_budget_usd = max(0.0, (out.usable_usd - before) / days)
    rate = state.get("rate") if isinstance(state.get("rate"), dict) else {}
    seven = rate.get("seven_day") if isinstance(rate.get("seven_day"), dict) else {}
    if isinstance(seven.get("utilization"), (int, float)) and now - _num(seven.get("at")) < 6 * 3600 \
            and _num(seven.get("at")) >= out.week_start:
        out.utilization = float(seven["utilization"])
    out.limited_until = _num(state.get("limited_until"))
    if not out.enabled:
        out.level = "normal"
    elif out.limited_until > now:
        out.level = "limited"
    elif out.pace == "hour":
        reserve = float(s.budget_reserve_frac)
        if out.week_usd >= out.usable_usd or ahead >= reserve or (
                out.utilization is not None
                and (out.utilization >= 1 or out.utilization - line >= reserve)):
            out.level = "reserve"
        elif out.hour_usd >= out.hour_budget_usd or (
                s.budget_daily_usd and out.today_usd >= out.daily_budget_usd):
            out.level = "save"
    elif out.week_usd >= out.usable_usd or (
            out.utilization is not None
            and out.utilization >= 1 - float(s.budget_reserve_frac)):
        out.level = "reserve"
    elif out.today_usd >= out.daily_budget_usd:
        out.level = "save"
    return out


_cached: tuple = (0.0, None)


def level(s=None, max_age: float = 120.0) -> str:
    """The current level, cached briefly (callers ask on every model call).
    Never raises: when it can't tell, Claude is used as before."""
    global _cached
    if time.time() - _cached[0] < max_age and _cached[1]:
        return _cached[1]
    try:
        lv = status(s).level
    except Exception as e:
        log.warning("budget level unavailable: %s", e)
        lv = "normal"
    _cached = (time.time(), lv)
    return lv


def background_ok(s=None) -> bool:
    """May work nobody is waiting on use Claude right now?"""
    return level(s) == "normal"


def route(job: str, s=None, private: bool = None) -> str:
    """"free" or "claude" for one bulk text job (settings.budget_free_jobs)."""
    s = s or settingsmod.Settings.load()
    if not s.budget_enabled or job not in (s.budget_free_jobs or []):
        return "claude"
    if level(s) == "normal" and job not in (s.budget_free_always or []):
        return "claude"
    from . import freellm
    if private is None:
        private = job in (s.budget_private_jobs or [])
    return "free" if freellm.ready(private=private, s=s) else "claude"


def task_model(default: str, origin: str, s=None) -> str:
    """The model for a background task: the person's own requests keep the
    default; what Donna started herself drops to the cheaper model once
    today's budget is spent."""
    s = s or settingsmod.Settings.load()
    if origin == "self" and s.budget_enabled and level(s) != "normal":
        return s.budget_downgrade_model or default
    return default


# --------------------------------------------------------- limit feedback
def is_limit(text: str) -> bool:
    """Is this Claude Code's own limit notice? Only a short message that
    opens with the wording counts: a reply that talks about limits (the
    budget report, a quoted email) is not one."""
    text = (text or "").strip()
    return bool(text) and len(text) <= 200 and bool(_LIMIT_RE.match(text))


def note_limit(text: str, s=None, now: float = None) -> float:
    """Claude answered with a limit message: remember until when, and what
    the week had used (that is the cap). Returns the time it lifts."""
    global _cached
    s = s or settingsmod.Settings.load()
    now = now or time.time()
    until = now + 30 * 60
    try:                        # the dated weekly/monthly forms ("resets Oct 31 at 3pm")
        from . import claude_auth
        dated = claude_auth.reset_time(text, now)
    except Exception:
        dated = None
    m = None if dated else _RESET_RE.search(text or "")
    if dated:
        until = dated
    elif m:
        hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        here = dt.datetime.fromtimestamp(now, ZoneInfo(s.quiet_tz))
        at = here.replace(hour=hour, minute=int(m.group(2) or 0), second=0,
                          microsecond=0)
        if at <= here:
            at += dt.timedelta(days=1)
        until = at.timestamp()
    state = _read("state.json")
    fresh = _num(state.get("limited_until")) <= now
    state["limited_until"], state["limited_text"] = until, (text or "")[:200]
    if fresh and "weekly" in (text or "").lower():
        try:
            st = status(s, now)
            if st.week_usd > 100:
                state["observed_cap"] = round(st.week_usd, 2)
                state["observed_at"] = now
        except Exception as e:
            log.warning("budget: could not calibrate the cap: %s", e)
    _write("state.json", state)
    _cached = (0.0, None)
    if fresh:
        log.warning("Claude limit hit; bulk jobs hold or go free until %s",
                    time.strftime("%a %-I:%M %p", time.localtime(until)))
    return until


def note_ok(now: float = None) -> None:
    """A Claude call went through: lift a limit that is still on the books."""
    global _cached
    state = _read("state.json")
    if _num(state.get("limited_until")) > (now or time.time()):
        state["limited_until"] = 0
        _write("state.json", state)
        _cached = (0.0, None)


def note_rate_event(info, now: float = None) -> None:
    """Claude Code's own rate-limit event (SDK RateLimitInfo): keep the
    latest per window; it carries the true reset time and, sometimes, the
    fraction used."""
    try:
        kind = getattr(info, "rate_limit_type", None)
        if not kind:
            return
        state = _read("state.json")
        if not isinstance(state.get("rate"), dict):
            state["rate"] = {}
        state["rate"][kind] = {
            "status": getattr(info, "status", None),
            "utilization": getattr(info, "utilization", None),
            "resets_at": getattr(info, "resets_at", None),
            "at": now or time.time()}
        _write("state.json", state)
    except Exception as e:
        log.debug("rate event not recorded: %s", e)


def limited_until(now: float = None) -> float:
    """When the limit Claude reported lifts (0 = not limited)."""
    until = _num(_read("state.json").get("limited_until"))
    return until if until > (now or time.time()) else 0.0


# ----------------------------------------------------------------- report
def _when(ts: float) -> str:
    return time.strftime("%a %b %-d %-I:%M %p", time.localtime(ts))


MEANING = {
    "normal": "under today's budget; everything runs on Claude",
    "save": "today's budget is spent; bulk jobs go to free models, "
            "Donna's own tasks use the cheaper model, pipelines hold",
    "reserve": "the week is into its reserve; Claude is kept for chat and "
               "the tasks you ask for",
    "limited": "Claude reported the limit is hit",
}


MEANING_HOUR = dict(MEANING, **{
    "normal": "under this hour's slice; everything runs on Claude",
    "save": "this hour's slice is spent; bulk jobs go to free models, Donna's "
            "own tasks use the cheaper model, pipelines hold until the next hour",
    "reserve": "the week is too far ahead of the even burn (or used up); Claude "
               "is kept for chat and the tasks you ask for",
})


def report(s=None, detail: bool = False, dollars: bool = True) -> str:
    """Where the budget stands, as text. dollars=False gives shares only
    (what Donna texts: the plan isn't billed, so no dollar figures)."""
    s = s or settingsmod.Settings.load()
    st = status(s)
    from . import freellm
    held = (f"paced to use all of it by the reset, hour by hour"
            if st.pace == "hour" else
            f"the last {float(s.budget_reserve_frac):.0%} is held for you")
    lines = [
        f"Claude budget: {st.level.upper()} "
        f"({(MEANING_HOUR if st.pace == 'hour' else MEANING)[st.level]})"
        + ("" if st.enabled else " [budget is switched off]")]
    if dollars:
        lines += [
            f"Today: ${st.today_usd:,.0f} of ${st.daily_budget_usd:,.0f}"
            f" ({_pct(st.today_usd, st.daily_budget_usd)})",
            f"This week: ${st.week_usd:,.0f} of ${st.weekly_cap_usd:,.0f}"
            f" ({_pct(st.week_usd, st.weekly_cap_usd)}); "
            f"${st.usable_usd:,.0f} usable, {held}"]
    else:
        lines += [
            f"Today: {_pct(st.today_usd, st.daily_budget_usd)} of today's "
            f"share used (a day's share is "
            f"{_pct(st.daily_budget_usd, st.weekly_cap_usd)} of the week)",
            f"This week: {_pct(st.week_usd, st.weekly_cap_usd)} of the "
            f"weekly limit used; {held}"]
    if st.pace == "hour":
        lines.append(f"This hour: {_pct(st.hour_usd, st.hour_budget_usd)} of its slice used"
                     + (f" (${st.hour_usd:,.2f} of ${st.hour_budget_usd:,.2f})" if dollars else
                        f" (an hour's slice is {_pct(st.hour_budget_usd, st.weekly_cap_usd)}"
                        " of the week)"))
    lines.append(f"Week resets {_when(st.week_end)}")
    if st.utilization is not None:
        lines.append(f"Claude's own meter: {st.utilization:.0%} of the weekly limit")
    if st.limited_until > time.time():
        lines.append(f"Limited until {_when(st.limited_until)}")
    lines.append("Free models: " + freellm.summary(s))
    try:                    # the plan -> API key fallback (claude_auth.py)
        from . import claude_auth
        a = claude_auth.status()
        lines.append(("API key fallback: ON, everything runs on the Anthropic API key until "
                      + _when(a["until"]) if a["mode"] == "api" else
                      "API key fallback: standby (" + ("key ready" if a["key_present"] else "NO KEY")
                      + ", takes over when the plan's limit is hit)")
                     + (f"; API spend today ${a['spent_today_usd']:.2f} of ${a['daily_cap_usd']:.0f} cap"
                        if dollars else
                        f"; API spend today {_pct(a['spent_today_usd'], a['daily_cap_usd'])} of the daily cap"))
    except Exception as e:
        log.debug("claude_auth status unavailable: %s", e)
    if st.error:
        lines.append(f"(usage could not be read: {st.error})")
    if detail and st.top_today:
        lines.append("Top today:")
        lines += [f"  {f'${usd:,.0f}' if dollars else _pct(usd, st.today_usd)}"
                  f"  {name[:60]} ({calls} calls)"
                  for name, usd, calls in st.top_today]
    if dollars:
        lines.append("(dollars are API list prices, a yardstick for the plan "
                     "limit, not a bill)")
    return "\n".join(lines)


def _pct(a: float, b: float) -> str:
    return f"{a / b:.0%}" if b else "n/a"


def set_policy(name: str, value: str) -> str:
    """Set one budget_*/free_* setting in config.json (only that key: the
    other settings keep following the code's defaults)."""
    from dataclasses import fields
    kinds = {f.name: f.type for f in fields(settingsmod.Settings)}
    if name not in kinds or not name.startswith(("budget_", "free_")):
        raise ValueError("not a budget setting; one of: " + ", ".join(
            sorted(k for k in kinds if k.startswith(("budget_", "free_")))))
    try:
        val = json.loads(value)
    except ValueError:
        val = value
    want = type(getattr(settingsmod.Settings(), name))
    if want is float and isinstance(val, int) and not isinstance(val, bool):
        val = float(val)
    if type(val) is not want:
        raise ValueError(f"{name} takes a {want.__name__}")
    if name == "budget_reserve_frac" and not 0 <= val < 1:
        raise ValueError("budget_reserve_frac is a fraction from 0 to under 1")
    if name == "budget_week_reset_hour" and not 0 <= val <= 23:
        raise ValueError("budget_week_reset_hour is 0 to 23")
    if name == "budget_pace" and val not in ("hour", "day"):
        raise ValueError("budget_pace is hour or day")
    if name == "budget_week_reset_day" and val not in DAYS:
        raise ValueError("budget_week_reset_day is one of " + ", ".join(DAYS))
    if name in ("budget_weekly_cap_usd", "budget_daily_usd") and val < 0:
        raise ValueError(f"{name} can't be negative")
    if name == "budget_weekly_cap_usd":       # an explicit cap replaces a measured one
        state = _read("state.json")
        if state.pop("observed_cap", None) is not None:
            _write("state.json", state)
    path = os.path.join(settingsmod.data_root(), "config.json")
    try:
        with open(path) as fh:
            raw = json.load(fh) or {}
    except (OSError, ValueError):
        raw = {}
    raw[name] = val
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(raw, fh, indent=2)
    os.replace(tmp, path)
    global _cached
    _cached = (0.0, None)
    return f"{name} = {json.dumps(val)}"


def main(argv: list) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m donna budget")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status")
    sub.add_parser("report")
    sub.add_parser("json")
    pc = sub.add_parser("pace", help="today's hourly slices vs use, per provider (dry run)")
    pc.add_argument("--json", action="store_true")
    pc.add_argument("--brief", action="store_true", help="no hour-by-hour table")
    c = sub.add_parser("check", help="exit 10 when this work should wait")
    c.add_argument("--priority", choices=("background", "priority"),
                   default="background")
    k = sub.add_parser("key", help="save a free-provider API key (stdin)")
    k.add_argument("provider")
    k.add_argument("--delete", action="store_true")
    t = sub.add_parser("test", help="one tiny call to each free provider")
    t.add_argument("provider", nargs="?")
    q = sub.add_parser("ask", help="answer stdin with a free model (never "
                                   "Claude); exit 3 when none can")
    q.add_argument("--system", default="")
    q.add_argument("--private", action="store_true",
                   help="personal content: only providers that don't keep it")
    e = sub.add_parser("set", help="change one budget_*/free_* setting")
    e.add_argument("name")
    e.add_argument("value", help="JSON (a bare word is taken as a string)")
    a = ap.parse_args(argv)
    if a.cmd == "set":
        try:
            print(set_policy(a.name, a.value))
        except ValueError as err:
            print(err)
            return 2
        return 0
    s = settingsmod.Settings.load()
    if a.cmd in (None, "status", "report"):
        print(report(s, detail=a.cmd == "report"))
        return 0
    if a.cmd == "pace":
        from . import pacing
        if a.json:
            print(json.dumps(pacing.as_json(s), indent=1))
        else:
            print(pacing.report(s, hourly=not a.brief))
        return 0
    if a.cmd == "json":
        from dataclasses import asdict
        print(json.dumps(asdict(status(s))))
        return 0
    if a.cmd == "check":
        lv = status(s).level
        hold = lv == "limited" if a.priority == "priority" else lv != "normal"
        print(f"{lv}: {'hold' if hold else 'go'}")
        return HOLD if hold else 0
    from . import freellm
    if a.cmd == "ask":
        try:
            out, who = freellm.text(sys.stdin.read(), a.system, s=s,
                                    private=a.private)
        except freellm.Unavailable as e:
            print(f"no free model: {e}", file=sys.stderr)
            return 3
        print(out)
        print(f"[{who}]", file=sys.stderr)
        return 0
    if a.cmd == "key":
        if a.delete:
            freellm.set_key(a.provider, "")
            print(f"removed the {a.provider} key")
            return 0
        key = sys.stdin.readline().strip()
        if not key:
            print("no key on stdin (use --delete to remove one)")
            return 2
        try:
            print(freellm.replace_key(a.provider, key, s))
        except ValueError as e:
            print(e)
            return 2
        return 0
    if a.cmd == "test":
        for name in ([a.provider] if a.provider else list(freellm.PROVIDERS)):
            print(f"{name}: {freellm.test(name, s)}")
        return 0
    return 1
