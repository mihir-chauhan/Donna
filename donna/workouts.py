"""Workout calls: FaceTime the person before each session on their training calendar.

The training plan lives in its own Outlook calendar (settings.workout_calendar,
e.g. "Training Plan"). Nothing is copied into the reminders file: every
tick looks at today's events on that calendar (cached, refreshed in a
background thread so the calls thread never waits on Graph) and, lead minutes
before a session, hands it to the Escalator as kind "workout". The Escalator
then does what it does for wake checks: text + FaceTime Audio, re-call every
escalate_every_mins until they pick up or text anything, and stop by itself
a little after the session starts. Days with no session (exam weeks) simply
have nothing to call about. "Optional:" sessions are skipped by default.

Morning sessions (before workout_morning_before) get a wake-up call
workout_wake_lead_mins ahead, and these ring through quiet hours (that's the
point of a wake-up call). The rest get workout_call_lead_mins.

Call style (settings.workout_call_style):
  "alternate"  day by day from workout_style_start: drill, calm, drill, ...
  "drill"      tough-love drill sergeant, humor, never insulting
  "calm"       warm, honest: why the session matters, what it is, how long
workout_style_by_day {"YYYY-MM-DD": "drill"|"calm"} overrides single days.
Every day's style is logged (kb "workout_call_styles" and
logs/workout-calls.log), so Donna can ask which one they liked.

Off unless settings.workout_calls is true. The workout_calls tool (tools.py)
turns it on/off and switches the style.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import threading
import time

from . import quiet

log = logging.getLogger("donna.workouts")

FIRED_KEY = "workout_fired"
STYLE_KEY = "workout_call_styles"
STYLES = ("drill", "calm")
REFRESH_SECS = 10 * 60
SHOWER_MINS = 30


# ------------------------------------------------------------ settings
def cfg(settings, name, default):
    v = getattr(settings, name, None)
    return default if v is None or v == "" else v


def style_for(settings, day: dt.date) -> str:
    """Which call style a given day gets."""
    by_day = cfg(settings, "workout_style_by_day", {}) or {}
    if by_day.get(day.isoformat()) in STYLES:
        return by_day[day.isoformat()]
    mode = str(cfg(settings, "workout_call_style", "alternate")).lower()
    if mode in STYLES:
        return mode
    try:
        start = dt.date.fromisoformat(str(cfg(settings, "workout_style_start", "2026-09-30")))
    except ValueError:
        start = day
    return STYLES[(day - start).days % 2]


def save_config(root: str, **updates) -> str:
    """Write only these keys into config.json (keep everything else as is)."""
    path = os.path.join(root, "config.json")
    try:
        with open(path) as fh:
            raw = json.load(fh) or {}
    except (OSError, ValueError):
        raw = {}
    raw.update(updates)
    os.makedirs(root, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(raw, fh, indent=2)
    os.replace(tmp, path)
    return path


# ------------------------------------------------------------ what to say
def _field(notes: str, name: str) -> str:
    m = re.search(rf"^{re.escape(name)}:\s*(.+)$", notes or "", re.M)
    return m.group(1).strip() if m else ""


def spoken_title(title: str) -> str:
    """'Run: 3 mi easy' -> 'run, 3 miles easy'; 'Weights A: back + biceps +
    shoulders, abs (light)' -> 'Weights A, back and biceps, plus shoulders and
    abs, a light session' (reads well out loud)."""
    t = re.sub(r"\bmi\b", "miles", title)
    t = re.sub(r"\b1 miles\b", "1 mile", t)
    kind = re.search(r"\s*\((light|taper|race|pool closed|alt pool)\)\s*$", t)
    if kind:
        t = t[:kind.start()]
    t = t.replace(" + shoulders, abs", ", plus shoulders and abs").replace(" + ", " and ")
    head, _, rest = t.partition(":")
    head = head.strip()
    if " " not in head:
        head = head.lower()
    out = f"{head}, {rest.strip()}" if rest else t.strip()
    if kind and kind.group(1) in ("light", "taper", "race"):
        out += f", a {kind.group(1)} session"
    return out


def _clock(ts: float, settings) -> str:
    return quiet.local(ts, settings).strftime("%-I:%M %p").replace(":00 ", " ")


def _why(goal: str) -> str:
    goal = goal.rstrip(".")
    if ":" in goal[:60]:
        goal = goal.split(":", 1)[1].strip()
    return goal[:1].lower() + goal[1:] if goal else "one more brick in the base"


def _days_to_race(settings, now: float) -> int | None:
    """Days to settings.workout_race_date (None when no race is set)."""
    try:
        race = dt.date.fromisoformat(str(cfg(settings, "workout_race_date", "") or ""))
    except ValueError:
        return None
    return (race - quiet.local(now, settings).date()).days


def messages(ev: dict, style: str, name: str, settings, now: float) -> tuple:
    """(call greeting, text message, call context) for one session."""
    title = spoken_title(ev["title"])
    at = _clock(ev["start"], settings)
    dur = _field(ev.get("notes", ""), "Estimated duration") or \
        f"{int((ev['end'] - ev['start']) / 60) - SHOWER_MINS} min"
    dur = dur.split("(")[0].strip()
    why = _why(_field(ev.get("notes", ""), "Goal"))
    left = _days_to_race(settings, now)
    race = str(cfg(settings, "workout_race_name", "") or "") or "race day"
    to_race = f" {left} days to {race}." if left is not None and left >= 0 else ""
    morning = quiet.local(ev["start"], settings).hour < 12
    if style == "drill":
        greeting = (f"Good morning, recruit {name}! Sergeant Donna here. " if morning else
                    f"Listen up, recruit {name}! Sergeant Donna here. ")
        greeting += (f"On the board at {at}: {title}. That's {dur}, then a 30 minute shower. "
                     f"Mission: {why}.{to_race} Excuses don't finish races. " + ("Feet on the floor, water bottle in hand. " if morning else
                                    "Shoes on, bottle filled, out the door. ")
                     + "Move it! You've got this. Now go prove it.")
        text = (f"SERGEANT DONNA: {ev['title']} at {at} ({dur} + 30 min shower). "
                f"Mission: {why}.{to_race} Move it, recruit! "
                "Text me anything and I'll stop calling.")
        context = ("a workout call in DRILL SERGEANT style (their pick for today): loud, tough-love, "
                   "humor, short commands; never insulting, degrading or body-shaming. ")
    else:
        greeting = (f"Hey {name}, it's Donna. You've got {title} at {at}. It's about {dur}, "
                    f"plus 30 minutes to shower. Today's point: {why}. It's one session, "
                    "but steady weeks like this are what get you to the start line"
                    + (f" in {left} days. " if left is not None and left >= 0 else ". ") +
                    "Are you up for it?")
        text = (f"Heads up: {ev['title']} at {at}, about {dur} + 30 min shower. "
                f"Why it matters: {why}.{to_race} "
                "Text me anything and I'll stop calling.")
        context = ("a workout call in CALM style: warm, honest and matter-of-fact, no guilt or "
                   "hype; say why the session matters and help them get going. ")
    context += (f"Session: {ev['title']} at {at}. If they can't do it (sick, exam, hurt), "
                "that's fine: skipping beats forcing it. Don't pile on.")
    return greeting, text, context


# ------------------------------------------------------------ calendar
def graph_fetch(pid: str, calendar: str, start: dt.datetime, end: dt.datetime) -> list:
    """Events on the named Outlook calendar: [{id,title,start,end,notes,all_day}]."""
    from . import _cap_msgraph as ms
    g = ms.Graph(pid)
    cals = g.req("GET", "/me/calendars", params={"$select": "id,name"}).get("value", [])
    cid = next((c["id"] for c in cals if c.get("name") == calendar), None)
    if not cid:
        raise LookupError(f"no calendar named {calendar!r}")
    r = g.req("GET", f"/me/calendars/{cid}/calendarView", params={
        "startDateTime": start.astimezone().isoformat(),
        "endDateTime": end.astimezone().isoformat(),
        "$orderby": "start/dateTime", "$top": 100,
        "$select": "id,subject,start,end,isAllDay,body,isCancelled"})
    out = []
    for e in r.get("value", []):
        if e.get("isCancelled"):
            continue
        s = dt.datetime.fromisoformat(e["start"]["dateTime"][:19]).astimezone()
        en = dt.datetime.fromisoformat(e["end"]["dateTime"][:19]).astimezone()
        out.append({"id": e["id"], "title": e.get("subject") or "", "start": s.timestamp(),
                    "end": en.timestamp(), "all_day": bool(e.get("isAllDay")),
                    "notes": (e.get("body") or {}).get("content") or ""})
    return out


class WorkoutCalls:
    """One per daemon; tick() from the Escalator's tick (calls thread)."""

    def __init__(self, hub, escalator, clock=None, fetch=None, background=True):
        self.hub = hub
        self.esc = escalator
        self.clock = clock or time.time
        self.fetch = fetch or graph_fetch
        self.background = background
        self.cache = {}                  # pid -> (fetched_at, events)
        self.errors = {}
        self._refreshing = set()
        self.lock = threading.Lock()

    @property
    def settings(self):
        return self.hub.settings

    def enabled(self) -> bool:
        return bool(getattr(self.settings, "workout_calls", False))

    # ---- events (cached)
    def _refresh(self, pid: str) -> None:
        try:
            now = self.clock()
            lt = quiet.local(now, self.settings)
            day0 = lt.replace(hour=0, minute=0, second=0, microsecond=0)
            evs = self.fetch(pid, str(cfg(self.settings, "workout_calendar", "Training Plan")),
                             day0, day0 + dt.timedelta(days=2))
            with self.lock:
                self.cache[pid] = (now, evs)
                self.errors.pop(pid, None)
        except Exception as e:
            log.warning("workout calendar fetch failed: %s", e)
            with self.lock:
                self.errors[pid] = str(e)
                old = self.cache.get(pid, (0, []))[1]
                self.cache[pid] = (self.clock() - REFRESH_SECS + 120, old)   # retry in 2 min
        finally:
            with self.lock:
                self._refreshing.discard(pid)

    def events(self, pid: str) -> list:
        with self.lock:
            at, evs = self.cache.get(pid, (0, None))
            stale = self.clock() - at >= REFRESH_SECS and pid not in self._refreshing
            if stale:
                self._refreshing.add(pid)
        if stale:
            if self.background:
                threading.Thread(target=self._refresh, args=(pid,), daemon=True,
                                 name="donna-workouts").start()
            else:
                self._refresh(pid)
                evs = self.cache[pid][1]
        return evs or []

    # ---- deciding
    def _lead(self, ev) -> tuple:
        """(minutes before start to begin calling, is it a wake-up call)."""
        s = self.settings
        h, m = map(int, str(cfg(s, "workout_morning_before", "09:30")).split(":"))
        lt = quiet.local(ev["start"], s)
        if (lt.hour, lt.minute) < (h, m):
            return float(cfg(s, "workout_wake_lead_mins", 30)), True
        return float(cfg(s, "workout_call_lead_mins", 30)), False

    def due(self, pid: str) -> list:
        """Sessions whose call window is open now and not yet fired."""
        s, now = self.settings, self.clock()
        skip_opt = bool(cfg(s, "workout_skip_optional", True))
        skip = [w.lower() for w in cfg(s, "workout_skip_words", ["shower", "race day", "rest day"])]
        fired = dict(self.hub.kb(pid).get(FIRED_KEY) or {})
        out = []
        for ev in self.events(pid):
            t = ev["title"].lower()
            if ev.get("all_day") or any(w in t for w in skip):
                continue
            if skip_opt and t.startswith("optional"):
                continue
            lead, wake = self._lead(ev)
            if not (ev["start"] - lead * 60 <= now < ev["start"] + 10 * 60):
                continue
            key = f"{ev['id'][-24:]}@{int(ev['start'])}"
            if key in fired:
                continue
            out.append((ev, key, wake))
        return out

    def tick(self) -> list:
        if not self.enabled():
            return []
        pid = str(cfg(self.settings, "workout_call_person", "") or "")
        if not pid:
            from . import persons
            try:
                pid = persons.owner()
            except Exception:
                return []
        if not self.esc.enabled_for(pid):
            return []
        started = []
        for ev, key, wake in self.due(pid):
            started.append(self.start(pid, ev, key, wake))
        return started

    def start(self, pid: str, ev: dict, key: str, wake: bool) -> dict:
        from . import persons
        s, now = self.settings, self.clock()
        k = self.hub.kb(pid)
        fired = dict(k.get(FIRED_KEY) or {})
        # keep the last ~2 weeks of keys
        fired = {kk: v for kk, v in fired.items() if now - float(v) < 14 * 86400}
        fired[key] = now
        k.set(FIRED_KEY, fired)
        day = quiet.local(ev["start"], s).date()
        style = style_for(s, day)
        greeting, text, context = messages(ev, style, persons.get(pid).name, s, now)
        styles = dict(k.get(STYLE_KEY) or {})
        styles.setdefault(day.isoformat(), {"style": style, "sessions": []})
        styles[day.isoformat()]["sessions"].append(ev["title"])
        k.set(STYLE_KEY, styles)
        self._log(pid, f"{day} {style}: {ev['title']} at {_clock(ev['start'], s)}"
                  + (" (wake-up)" if wake else ""))
        until = ev["start"] + float(cfg(s, "workout_call_until_mins", 15)) * 60
        rid = f"workout-{day.isoformat()}-{int(ev['start']) % 100000}"
        self.esc.start(pid, {"id": rid, "text": f"{ev['title']} at {_clock(ev['start'], s)}",
                             "due": key, "kind": "workout", "until": until,
                             "greeting": greeting, "reason": context,
                             "style": style, "quiet_ok": wake or bool(
                                 cfg(s, "workout_calls_in_quiet_hours", False))})
        holding = getattr(self.hub, "holding", None)
        if not (callable(holding) and holding(pid, now)):   # no stale texts in the morning summary
            self.hub.send(pid, text)
        try:
            self.hub.kb(pid).add_message(
                "event", f"Donna did: workout call ({style} style) for {ev['title']} at "
                f"{_clock(ev['start'], s)}: calling until they pick up or text anything.", kind="action")
        except Exception:
            pass
        return {"rid": rid, "style": style, "title": ev["title"], "wake": wake}

    def _log(self, pid: str, msg: str) -> None:
        log.info("%s: %s", pid, msg)
        root = getattr(self.hub, "root", None)
        if not root:
            return
        try:
            path = os.path.join(root, "logs", "workout-calls.log")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S ", time.localtime(self.clock()))
                         + f"[{pid}]{' [dry run]' if self.esc.dialer.dry else ''} {msg}\n")
        except OSError:
            pass

    # ---- status for the tool
    def status(self, pid: str) -> str:
        s = self.settings
        k = self.hub.kb(pid)
        styles = dict(k.get(STYLE_KEY) or {})
        recent = sorted(styles.items())[-10:]
        today = quiet.local(self.clock(), s).date()
        lines = [f"Workout calls: {'ON' if self.enabled() else 'OFF'}"
                 + (" (dry run: no real calls)" if getattr(s, 'escalate_dry_run', False) else ""),
                 f"Calendar: {cfg(s, 'workout_calendar', 'Training Plan')}",
                 f"Style mode: {cfg(s, 'workout_call_style', 'alternate')}; today = {style_for(s, today)}, "
                 f"tomorrow = {style_for(s, today + dt.timedelta(days=1))}",
                 f"Lead: {cfg(s, 'workout_wake_lead_mins', 30)} min before morning sessions (wake-up, rings "
                 f"in quiet hours), {cfg(s, 'workout_call_lead_mins', 30)} min before others; optional "
                 "sessions skipped."]
        if self.errors.get(pid):
            lines.append(f"Last calendar error: {self.errors[pid]}")
        if recent:
            lines.append("Styles used: " + "; ".join(
                f"{d} {v['style']} ({', '.join(v['sessions'])[:80]})" for d, v in recent))
        return "\n".join(lines)
