"""Quiet hours: no texts to anyone from midnight to 8am (their local time).

Background work keeps running overnight (tasks, AJAP, research); only the
texting stops. Whatever Donna would have sent in the window is queued per
person (in their own donna.db, never shared) and goes into their 8am
morning summary (morning.py).

The one exception: they text first. For QUIET_AWAKE_SECS after their last
message Donna may answer them (replies, a quick task's result, an approval
she needs for what they just asked). AJAP's unprompted questions still wait.

Everything that reaches Messages goes through one of two doors, and both
ask `holding()`:
  - Donna.send / Donna.send_file / Donna.event (daemon.py), and
  - AJAP's own texts (ajap.imessage.send_text / send_file), through the
    hold hook the daemon installs (`ajap_hook`).
"""
from __future__ import annotations

import datetime
import logging
import time

log = logging.getLogger("donna.quiet")

QUEUE_KEY = "quiet_queue"
LAST_IN_KEY = "last_in_at"
QUEUE_MAX = 200


def _zone(settings):
    from zoneinfo import ZoneInfo
    return ZoneInfo(str(getattr(settings, "quiet_tz", "")
                        or "America/New_York"))


def local(now: float, settings) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(now, _zone(settings))


def in_window(settings, now: float = None) -> bool:
    """Inside quiet hours (start <= hour < end, wrapping midnight)."""
    if not getattr(settings, "quiet_hours", False):
        return False
    now = time.time() if now is None else now
    h = local(now, settings).hour
    start = int(settings.quiet_start_hour) % 24
    end = int(settings.quiet_end_hour) % 24
    if start == end:
        return False
    return start <= h < end if start < end else (h >= start or h < end)


def awake(k, settings, now: float = None) -> bool:
    """They texted recently: answering them is fine."""
    now = time.time() if now is None else now
    last = float(k.get(LAST_IN_KEY) or 0)
    return now - last <= float(getattr(settings, "quiet_awake_secs", 1800))


def holding(k, settings, now: float = None) -> bool:
    """True when a text to this person must be queued, not sent."""
    now = time.time() if now is None else now
    return in_window(settings, now) and not awake(k, settings, now)


def saw_them(k, now: float = None) -> None:
    k.set(LAST_IN_KEY, time.time() if now is None else now)


# ------------------------------------------------------------ the queue

def hold(k, kind: str, *, text: str = "", path: str = "", source: str =
         "donna", now: float = None) -> None:
    """Queue one would-be message. kind: text | file | event."""
    item = {"at": time.time() if now is None else now, "kind": kind,
            "source": source}
    if text:
        item["text"] = str(text)[:4000]
    if path:
        item["path"] = str(path)
    q = list(k.get(QUEUE_KEY) or [])
    q.append(item)
    k.set(QUEUE_KEY, q[-QUEUE_MAX:])
    log.info("quiet hours: held a %s (%s) for %s", kind, source,
             getattr(k, "person_id", "?"))


def queued(k) -> list:
    return list(k.get(QUEUE_KEY) or [])


def take(k) -> list:
    q = queued(k)
    k.set(QUEUE_KEY, [])
    return q


def describe(items: list, tz_settings=None) -> str:
    """The held Donna items as lines for a brain prompt."""
    lines = []
    for it in items:
        if it.get("source") == "ajap" or it.get("kind") == "file":
            continue
        when = ""
        if tz_settings is not None:
            when = local(float(it.get("at") or 0), tz_settings) \
                .strftime("%-I:%M%p").lower() + " "
        lines.append(f"- {when}{' '.join(str(it.get('text') or '').split())[:700]}")
    return "\n".join(lines)


# ------------------------------------------------------------ AJAP's door

def ajap_hook(hub):
    """ajap.imessage hold hook: AJAP's texts/files to a person in quiet
    hours are queued in that person's Donna queue (source "ajap")."""
    from . import persons

    def hook(cfg, text: str = "", path: str = "") -> bool:
        pid = str(getattr(cfg, "person_id", "") or "")
        if pid not in persons.IDS:
            return False
        try:
            k = hub.kb(pid)
            if not holding(k, hub.settings):
                return False
            hold(k, "file" if path else "text", text=text, path=path,
                 source="ajap")
            return True
        except Exception as e:           # never lose a text to a bug here
            log.warning("quiet hook failed (%s); sending", e)
            return False
    return hook
