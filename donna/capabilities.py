"""Quick-action tools Donna's chat brain calls inline (in-process MCP tools).

    from donna import capabilities
    caps = capabilities.tools(person_id)            # list[SdkMcpTool]
    server = capabilities.server(person_id)         # create_sdk_mcp_server(...) config
    names = capabilities.tool_names("donna")        # ["mcp__donna__web_search", ...]
    capabilities.call(person_id, "add_reminder", {"text": ..., "due": ...})  # plain sync call
    capabilities.due_reminders(person_id, now)      # for the core's reminder timer

Every tool returns compact plain text meant to be read by the model and
paraphrased into a text message.

Per-person routing (data/donna/people.json, "calendar" per person):
    calendar:  "google" -> Google Calendar, "outlook" -> Outlook (Microsoft
               Graph), "none" -> no calendar tools answer
    email:     Outlook / Microsoft 365 (Microsoft Graph; read-only OWA fallback)
    school:    settings.brightspace_url (headless signed-in profile)
    reminders / notes: ~/Donna/<Name>/reminders.txt, notes.txt

Gating: `send_email_draft`, invites to other people (create_event with
attendees) and changes to shared events (delete_event / update_event with
notify_attendees) are the only tools that reach anyone else. In the chat path the core
gates them by name (settings.gated_tools); in background tasks the PreToolUse
hook gates them. If an `approve(person_id, kind, summary) -> bool` callable is
passed to tools(), it is consulted too.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import logging
import os
import re
from typing import Any, Callable

from . import _cap_notes as notes
from . import _cap_web as web
from ._cap_browser import NeedsLogin, data_root, has_profile

log = logging.getLogger("donna.capabilities")
LOGIN = "python -m donna login"


# ------------------------------------------------------------------ prefs
def _prefs_path(person_id):
    d = os.path.join(data_root(), person_id)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "prefs.json")


def get_pref(person_id, key, default=None):
    try:
        with open(_prefs_path(person_id)) as f:
            return json.load(f).get(key, default)
    except (OSError, ValueError):
        return default


def set_pref(person_id, key, value):
    p = _prefs_path(person_id)
    try:
        with open(p) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d[key] = value
    with open(p, "w") as f:
        json.dump(d, f, indent=1)


# -------------------------------------------------------- short id mapping
def _ids_path(person_id):
    return os.path.join(data_root(), person_id, "mail_ids.json")


def _remember_ids(person_id, ids):
    try:
        with open(_ids_path(person_id)) as f:
            m = json.load(f)
    except (OSError, ValueError):
        m = {}
    for full in ids:
        m[full[-12:]] = full
    m = dict(list(m.items())[-300:])
    os.makedirs(os.path.dirname(_ids_path(person_id)), exist_ok=True)
    with open(_ids_path(person_id), "w") as f:
        json.dump(m, f)


def _full_id(person_id, short):
    short = short.strip()
    if len(short) > 40:
        return short
    try:
        with open(_ids_path(person_id)) as f:
            return json.load(f).get(short[-12:], short)
    except (OSError, ValueError):
        return short


# --------------------------------------------------------------- handlers
def _when(s, now=None):
    d = notes.parse_when(s, now)
    if d is None:
        raise ValueError(f"Couldn't understand the time '{s}'. Use e.g. '2026-09-29 14:00' or 'tomorrow 3pm'.")
    return d


def _day_range(day: str | None, days: int, now=None):
    now = now or dt.datetime.now()
    if not day or day.strip().lower() in ("today", "now"):
        d0 = now.date()
    elif day.strip().lower() in ("week", "this week"):
        d0, days = now.date(), max(days, 7)
    else:
        d = notes.parse_when(day if any(c.isdigit() for c in day) or " " in day else day + " 00:00", now) \
            or notes.parse_when(day, now)
        if d is None:
            raise ValueError(f"Couldn't understand the day '{day}'.")
        d0 = d.date()
    start = dt.datetime.combine(d0, dt.time())
    return start, start + dt.timedelta(days=max(1, int(days or 1)))


def fmt_events(evs: list[dict], now=None) -> str:
    if not evs:
        return "No events."
    out, last_day = [], None
    for e in evs:
        s = e["start"]
        day = s.strftime("%a %b %-d") if s else ""
        if day != last_day:
            out.append(day + ":")
            last_day = day
        if e.get("all_day"):
            t = "all day"
        else:
            f = lambda d: d.strftime("%-I:%M%p").lower().replace(":00", "") if d else "?"
            t = f"{f(s)}-{f(e.get('end'))}"
        loc = f" @ {e['location']}" if e.get("location") else ""
        cal = f" [{e['calendar']}]" if e.get("calendar") else ""
        out.append(f"- {t} {e['title']}{loc}{cal}")
    return "\n".join(out)


def calendar_backend(person_id) -> str:
    """"google" | "outlook" | "none", from people.json."""
    from . import persons
    try:
        return persons.calendar_route(person_id)
    except Exception:
        return "none"


def _events(person_id, start, end, info: dict | None = None) -> list[dict]:
    """Events from all of the person's calendars, merged by time. Outlook: `info` (if given)
    gets "read" / "missed": the calendar names that answered / couldn't be read."""
    route = calendar_backend(person_id)
    if route == "none":
        raise RuntimeError(f"No calendar is set up for {person_id} (people.json "
                           "\"calendar\": \"none\"; run `python -m donna onboard` to pick one).")
    if route == "google":
        from . import _cap_google as g
        if g.has_token(person_id):
            return g.norm_events(g.GoogleCalendar(person_id).events(start, end))
        return g.ics_events(person_id, start, end)
    from . import _cap_msgraph as ms
    if ms.has_token(person_id):
        graph = ms.Graph(person_id)
        evs = ms.fmt_events(graph.events(start, end))
        if info is not None:
            info["read"] = list(getattr(graph, "calendars_read", None) or [])
            info["missed"] = list(getattr(graph, "calendars_missed", None) or [])
        return evs
    raise ms.GraphAuthError(f"Outlook calendar isn't connected for {person_id}. Run once: "
                            f"{LOGIN} outlook --person {person_id}")


def _missed_note(info: dict) -> str:
    if not info.get("missed"):
        return ""
    return (f"\nNOT READ (Outlook error; try again): {', '.join(info['missed'])}. Events on those "
            "calendars are missing above, so say this isn't the full schedule.")


def h_calendar_events(person_id, day: str = "today", days: int = 1, **_):
    start, end = _day_range(day, days)
    info = {}
    evs = _events(person_id, start, end, info)
    if calendar_backend(person_id) == "google":
        src = "Google Calendar"
    elif info.get("read"):
        src = f"Outlook calendar{'s' if len(info['read']) > 1 else ''} ({', '.join(info['read'])})"
    else:
        src = "Outlook calendar"
    return (f"{src}, {start:%a %b %-d}" + (f" +{int(days) - 1}d" if int(days or 1) > 1 else "") + ":\n"
            + fmt_events(evs) + _missed_note(info))


def h_create_event(person_id, title: str, start: str, end: str = "", duration_minutes: int = 60,
                   location: str = "", notes_text: str = "", attendees: list | None = None,
                   all_day: bool = False, **kw):
    if calendar_backend(person_id) == "none":
        return "No calendar is connected for them (people.json calendar: none)."
    notes_text = notes_text or kw.get("notes") or kw.get("description") or ""
    s = _when(start)
    e = _when(end) if end else s + dt.timedelta(minutes=int(duration_minutes or 60))
    if e <= s:
        e = s + dt.timedelta(minutes=int(duration_minutes or 60))
    attendees = [a.strip() for a in (attendees or []) if a and a.strip()]
    if calendar_backend(person_id) == "google":
        from . import _cap_google as g
        ev = g.GoogleCalendar(person_id).create_event(title, s, e, location, notes_text, attendees, all_day)
        link = ev.get("htmlLink", "")
    else:
        from . import _cap_msgraph as ms
        ev = ms.Graph(person_id).create_event(title, s, e, location, notes_text, attendees, all_day)
        link = ev.get("webLink", "")
    inv = f", invites sent to {', '.join(attendees)}" if attendees else ""
    t = lambda d: d.strftime("%-I:%M%p").lower().replace(":00", "")
    when = f"{s:%a %b %-d}" + ("" if all_day else f" {t(s)}-{t(e)}")
    return (f"Added '{title}' {when}" + (f" @ {location}" if location else "") + f"{inv}. {link}").strip()


def _find_event(person_id, title: str, day: str = "", start_time: str = "", now=None):
    """The one event whose title contains `title` (on `day`, else the next 60 days).
    Returns (event, None) or (None, text explaining what to ask/try)."""
    now = now or dt.datetime.now()
    if day:
        start, end = _day_range(day, 1, now)
    else:
        start = dt.datetime.combine(now.date(), dt.time())
        end = start + dt.timedelta(days=60)
    info = {}
    evs = _events(person_id, start, end, info)
    want = (title or "").strip().lower()
    hits = [e for e in evs if want and want in e["title"].lower()]
    exact = [e for e in hits if e["title"].strip().lower() == want]
    hits = exact or hits
    if start_time and len(hits) > 1:
        t = _when(start_time, now).time()
        hits = [e for e in hits if e["start"] and e["start"].time() == t] or hits
    if len(hits) == 1:
        return hits[0], None
    where = f"on {start:%a %b %-d}" if day else "in the next 60 days"
    if not hits:
        return None, (f"No event matching '{title}' {where}. Events there:\n{fmt_events(evs[:20])}"
                      + _missed_note(info))
    return None, (f"{len(hits)} events match '{title}' {where}; say which (pass day/start_time):\n"
                  + fmt_events(hits))


def _ev_desc(e):
    t = lambda d: d.strftime("%-I:%M%p").lower().replace(":00", "") if d else "?"
    when = f"{e['start']:%a %b %-d}" if e.get("start") else ""
    return f"'{e['title']}' {when}" + ("" if e.get("all_day") else f" {t(e['start'])}-{t(e.get('end'))}")


def _others_warning(e, notify_attendees, verb):
    if e.get("read_only"):
        return (f"Not {verb}: {_ev_desc(e)} is on the read-only '{e.get('calendar')}' calendar, "
                "which Outlook doesn't let Donna edit.")
    if e.get("attendees") and not notify_attendees:
        return (f"Not {verb}: {_ev_desc(e)} has other attendees ({', '.join(e['attendees'][:5])}), who would "
                f"be notified. Ask the person first; if they say yes, call again with notify_attendees=true.")
    return None


def h_delete_event(person_id, title: str, day: str = "", start_time: str = "",
                   notify_attendees: bool = False, **_):
    if calendar_backend(person_id) == "none":
        return "No calendar is connected for them (people.json calendar: none)."
    e, err = _find_event(person_id, title, day, start_time)
    if err:
        return err
    warn = _others_warning(e, notify_attendees, "deleted")
    if warn:
        return warn
    if calendar_backend(person_id) == "google":
        from . import _cap_google as g
        g.GoogleCalendar(person_id).delete_event(e["id"], notify=bool(e.get("attendees")))
    else:
        from . import _cap_msgraph as ms
        ms.Graph(person_id).delete_event(e["id"])
    return f"Deleted {_ev_desc(e)}" + (f" (cancellation sent to {', '.join(e['attendees'])})"
                                      if e.get("attendees") else "") + "."


def h_update_event(person_id, title: str, day: str = "", start_time: str = "", new_title: str = "",
                   new_start: str = "", new_end: str = "", duration_minutes: int = 0,
                   location: str | None = None, notes_text: str | None = None,
                   notify_attendees: bool = False, **_):
    if calendar_backend(person_id) == "none":
        return "No calendar is connected for them (people.json calendar: none)."
    e, err = _find_event(person_id, title, day, start_time)
    if err:
        return err
    warn = _others_warning(e, notify_attendees, "changed")
    if warn:
        return warn
    s = e2 = None
    if new_start or new_end or duration_minutes:
        old_len = (e["end"] - e["start"]) if e.get("start") and e.get("end") else dt.timedelta(hours=1)
        s = _when(new_start) if new_start else e["start"]
        if new_start and e.get("start") and not re.search(r"\d:\d\d|\d\s*[ap]\.?m\b|noon|midnight",
                                                          new_start, re.I):
            s = dt.datetime.combine(s.date(), e["start"].time())      # "move it to Saturday" keeps the time
        e2 = _when(new_end) if new_end else s + (dt.timedelta(minutes=int(duration_minutes)) if duration_minutes
                                                 else old_len)
        if e2 <= s:
            e2 = s + old_len
    if not any([new_title, s, location is not None, notes_text is not None]):
        return "Nothing to change: pass new_title, new_start/new_end/duration_minutes, location or notes_text."
    if calendar_backend(person_id) == "google":
        from . import _cap_google as g
        g.GoogleCalendar(person_id).update_event(e["id"], new_title or None, s, e2, location, notes_text,
                                                 notify=bool(e.get("attendees")))
    else:
        from . import _cap_msgraph as ms
        ms.Graph(person_id).update_event(e["id"], new_title or None, s, e2, location, notes_text)
    after = dict(e, title=new_title or e["title"], start=s or e["start"], end=e2 or e.get("end"))
    return f"Updated {_ev_desc(e)} -> {_ev_desc(after)}" + (f" @ {location}" if location else "") + "."


def h_add_reminder(person_id, text: str, due: str = "", important: bool = False, lead: str = "", **_):
    r = notes.add_reminder(person_id, text, due or None, important=bool(important), lead=lead or None)
    return "Saved reminder " + notes.fmt_reminder(r) + (
        ". Important: when it's due Donna texts and FaceTime Audio calls them every few minutes until they "
        "pick up or text an ack." if r["important"] else "")


def h_list_reminders(person_id, include_done: bool = False, **_):
    rs = notes.list_reminders(person_id, include_done)
    return "\n".join(notes.fmt_reminder(r) for r in rs) if rs else "No open reminders."


def h_complete_reminder(person_id, ref: str, **_):
    r = notes.complete_reminder(person_id, ref)
    return f"Done: {r['text']}" if r else f"No open reminder matching '{ref}'."


def h_ack_reminder(person_id, ref: str = "", **_):
    """Stop the call escalation for one (or every) live important reminder."""
    if ref.strip():
        r = notes.ack_reminder(person_id, ref)
        return f"Acked, calls stopped: {r['text']}" if r else f"No open reminder matching '{ref}'."
    live = [r for r in notes.list_reminders(person_id) if r["important"] and not r["acked"] and r["surfaced"]]
    for r in live:
        notes.ack_reminder(person_id, r["id"])
    return ("Acked, calls stopped: " + "; ".join(r["text"] for r in live)) if live else \
        "No important reminder is calling them right now."


def h_set_reminder_important(person_id, ref: str, important: bool = True, **_):
    r = notes.set_important(person_id, ref, important)
    return (notes.fmt_reminder(r) + (" (Donna will FaceTime until acked)" if r["important"] else "")) if r \
        else f"No open reminder matching '{ref}'."


def h_snooze_reminder(person_id, ref: str, until: str, **_):
    r = notes.snooze_reminder(person_id, ref, until)
    return ("Moved to " + notes.fmt_reminder(r)) if r else f"Couldn't find '{ref}' or understand '{until}'."


def h_add_note(person_id, text: str, tags: list | None = None, **_):
    n = notes.add_note(person_id, text, tags or [])
    return f"Saved note {n['id']}" + (f" ({' '.join('#' + t for t in n['tags'])})" if n["tags"] else "")


def h_search_notes(person_id, query: str, **_):
    hits = notes.search(person_id, query)
    if not hits:
        return f"Nothing in notes or reminders matches '{query}'."
    return "\n".join(notes.fmt_note(h) if h["type"] == "note" else "reminder " + notes.fmt_reminder(h)
                     for h in hits)


def h_list_notes(person_id, limit: int = 10, **_):
    ns = notes.list_notes(person_id)[-int(limit or 10):]
    return "\n".join(notes.fmt_note(n) for n in reversed(ns)) if ns else "No notes yet."


def h_set_location(person_id, location: str, **_):
    set_pref(person_id, "location", location.strip())
    return f"Saved default location: {location.strip()}"


def h_web_search(person_id, query: str, near: str = "", **_):
    loc = near.strip()
    if not loc and any(w in query.lower() for w in (" near me", "nearby", "around here", "close by")):
        loc, _ = _where_note(person_id, "")
        if not loc:
            return ("No saved location. Ask the person where they are (or call set_location), "
                    "then search again with near=<place>.")
        query = query.lower().replace("near me", "").replace("nearby", "").replace("around here", "").strip()
    q = f"{query} near {loc}" if loc else query
    return f"Results for: {q}\n" + web.search(q)


def h_web_fetch(person_id, url: str, **_):
    return web.fetch(url)


def h_lookup_trading_signal(person_id, query: str = "", data: str = "", include_placebos: bool = False,
                            limit: int = 8, **_):
    from . import _cap_signals as signals
    return signals.lookup(query or "", data or "", bool(include_placebos), limit)


# local info (live sources only: NWS/Open-Meteo, Google Maps) ------------
def _local(person_id, fn, *a):
    from . import _cap_local as local
    try:
        return fn(local, *a)
    except Exception as e:
        return (f"COULDN'T VERIFY — live lookup failed ({str(e).splitlines()[0][:200] if str(e) else type(e).__name__}). "
                "Tell them you couldn't check it right now; do not guess or use remembered info.")


# "near me" words: these mean "where the person is now" (Find My), not the saved default.
_HERE_WORDS = {"", "here", "me", "near me", "nearby", "around here", "around me", "close by",
               "my location", "current location", "where i am", "where i'm at", "my place"}


def _findmy(person_id):
    """(Fix | None, error | None) for people with Find My set up; (None, None) otherwise."""
    from . import _cap_findmy as fm
    name = fm.name_for(person_id, get_pref(person_id, "findmy_name"))
    if not name or get_pref(person_id, "findmy_off"):
        return None, None
    try:
        return fm.lookup(name), None
    except Exception as e:
        return None, (str(e).splitlines()[0][:200] if str(e) else type(e).__name__)


def _where_note(person_id, place: str) -> tuple[str, str]:
    """Where a local lookup should run, plus a line saying which location was used.

    An explicit place wins. For empty / "near me": the person's live Find My location
    when it's recent, else the saved default (settings.home_location). The note tells the brain which."""
    p = (place or "").strip()
    if p.lower() not in _HERE_WORDS:
        return p, ""
    saved = get_pref(person_id, "location") or ""
    fix, err = _findmy(person_id)
    if fix is None and err is None:
        return saved, ""
    from . import _cap_findmy as fm
    if fix is not None and fix.usable:
        if fm.is_city_only(fix.place) and fix.near_mac:
            return fix.mac_place, (f"[Location: live from Find My: {fix.status}, {fix.distance} from "
                                   f"Donna's Mac, which is at {fix.mac_place}.]\n")
        if fm.is_city_only(fix.place) and saved and fix.place.lower() in saved.lower():
            return saved, (f"[Location: Find My puts them in {fix.place} ({fix.status}); "
                           f"used the saved spot {saved} for precision.]\n")
        return fix.place, f"[Location: live from Find My: {fix.place} ({fix.status}).]\n"
    why = err or (f"Find My shows {fix.status or 'no status'}" if fix and fix.age_min is None
                  else f"Find My's last update was {fix.status}, too old")
    return saved, (f"[Location: couldn't get their live location ({why}); used the saved default "
                   f"{saved or '(none)'}. If where they are matters, say so.]\n")


def _where(person_id, place: str) -> str:
    return _where_note(person_id, place)[0]


def h_my_location(person_id, **_):
    from . import _cap_findmy as fm
    fix, err = _findmy(person_id)
    if fix is None and err is None:
        return ("Live location isn't set up for this person (only Apple Find My sharing with "
                "Donna's Mac is supported). Saved default: " + (get_pref(person_id, "location") or "none"))
    if fix is None:
        return (f"COULDN'T CHECK their live location: {err}. Tell them you couldn't check it; "
                "do not guess where they are.")
    return fm.describe(fix)


def h_get_weather(person_id, location: str = "", days: int = 7, day: str = "", **_):
    where, note = _where_note(person_id, location)
    return note + _local(person_id, lambda L: L.weather(where, int(days or 7), day or ""))


def h_places_search(person_id, query: str, near: str = "", open_at: str = "", limit: int = 8, **_):
    where, note = _where_note(person_id, near)
    return note + _local(person_id, lambda L: L.places_search(query, where, open_at or "", int(limit or 8)))


def h_place_details(person_id, name: str, near: str = "", open_at: str = "", **_):
    return _local(person_id, lambda L: L.place_details(name, (near or "").strip(), open_at or ""))


def h_directions(person_id, destination: str, origin: str = "", mode: str = "walking", **_):
    where, note = _where_note(person_id, origin)
    return note + _local(person_id, lambda L: L.directions(where, destination, mode or "walking"))


# email -----------------------------------------------------------------
def _graph(person_id):
    from . import _cap_msgraph as ms
    if not ms.has_token(person_id):
        raise ms.GraphAuthError(f"Outlook isn't connected for {person_id}. Run once on the Mac: "
                                f"{LOGIN} outlook --person {person_id}")
    return ms.Graph(person_id)


def h_email_list(person_id, folder: str = "inbox", unread_only: bool = False, limit: int = 10, **_):
    from . import _cap_msgraph as ms
    if not ms.has_token(person_id) and has_profile(person_id, "outlook"):
        from . import _cap_outlook_web as owa
        rows = owa.inbox(person_id, int(limit or 10))
        return "Inbox (web view, read-only):\n" + ("\n".join("- " + r for r in rows) or "empty")
    ms_ = _graph(person_id).list_messages(folder or "inbox", int(limit or 10), bool(unread_only))
    _remember_ids(person_id, [m["id"] for m in ms_])
    return ms.fmt_messages(ms_)


def h_email_search(person_id, query: str, limit: int = 10, **_):
    from . import _cap_msgraph as ms
    if not ms.has_token(person_id) and has_profile(person_id, "outlook"):
        from . import _cap_outlook_web as owa
        rows = owa.inbox(person_id, int(limit or 10), search=query)
        return "Search (web view, read-only):\n" + ("\n".join("- " + r for r in rows) or "no matches")
    ms_ = _graph(person_id).search(query, int(limit or 10))
    _remember_ids(person_id, [m["id"] for m in ms_])
    return ms.fmt_messages(ms_)


def h_email_read(person_id, id: str, **_):
    from . import _cap_msgraph as ms
    return ms.fmt_message(_graph(person_id).read(_full_id(person_id, id)))


def _addr_list(x):
    if not x:
        return []
    if isinstance(x, str):
        x = x.replace(";", ",").split(",")
    return [a.strip() for a in x if a and a.strip()]


def h_email_draft(person_id, to=None, subject: str = "", body: str = "", cc=None, reply_to_id: str = "", **_):
    g = _graph(person_id)
    d = g.create_draft(_addr_list(to), subject, body, _addr_list(cc),
                       _full_id(person_id, reply_to_id) if reply_to_id else None)
    _remember_ids(person_id, [d["id"]])
    return (f"Draft saved in Outlook Drafts (not sent). draft_id={d['id'][-12:]}"
            f" to={', '.join(_addr_list(to)) or '(reply)'} subject={d.get('subject', subject)!r}")


def h_send_email_draft(person_id, draft_id: str, **_):
    full = _full_id(person_id, draft_id)
    _graph(person_id).send_draft(full)
    try:                # an AJAP outreach note: record that it went out
        from ajap import outreach
        outreach.mark_sent(full)
    except Exception as e:
        log.warning("outreach sent-mark failed for %s: %s", draft_id, e)
    return "Sent."


# brightspace -----------------------------------------------------------
def _bs_engine() -> str:
    """'mcp' (brightspace-mcp-server) when opted in, else the built-in engine."""
    try:
        from ._cap_brightspace_mcp import engine
        return engine()
    except Exception:
        return ""


def _bs(person_id):
    if _bs_engine() == "mcp":
        from ._cap_brightspace_mcp import McpBrightspace
        return McpBrightspace(person_id)
    from ._cap_brightspace import Brightspace
    return Brightspace(person_id)


def h_brightspace_upcoming(person_id, days: int = 7, **_):
    if _bs_engine() == "mcp":
        from ._cap_brightspace_mcp import fmt_upcoming
    else:
        from ._cap_brightspace import fmt_upcoming
    return fmt_upcoming(_bs(person_id).upcoming(int(days or 7)))


def h_brightspace_announcements(person_id, course: str = "", limit: int = 6, **_):
    from ._cap_brightspace import fmt_announcements
    return fmt_announcements(_bs(person_id).announcements(course, int(limit or 6)))


def h_brightspace_grades(person_id, course: str = "", **_):
    from ._cap_brightspace import fmt_grades
    return fmt_grades(_bs(person_id).grades(course))


def h_brightspace_courses(person_id, **_):
    from ._cap_brightspace import short_course
    cs = _bs(person_id).courses()
    return "\n".join(f"- {short_course(c['name'], c['code'])}: {c['name']}" for c in cs) or "No active courses."


def h_brightspace_syllabus(person_id, course: str = "", **_):
    """Syllabus for a course (MCP engine only)."""
    if _bs_engine() != "mcp":
        return "Syllabus needs the MCP engine (not switched on)."
    from ._cap_brightspace_mcp import fmt_syllabus
    return fmt_syllabus(_bs(person_id).syllabus(course))


def h_brightspace_assignments(person_id, course: str = "", **_):
    """Assignments with direct submit links (MCP engine only)."""
    if _bs_engine() != "mcp":
        return "Assignment links need the MCP engine (not switched on)."
    from ._cap_brightspace_mcp import fmt_assignments
    return fmt_assignments(_bs(person_id).assignments(course))


def h_brightspace_download(person_id, course: str = "", file: str = "", **_):
    """Download course files matching a name into ~/Donna/<Name>/Brightspace/<course>/ (MCP engine only)."""
    if _bs_engine() != "mcp":
        return "File downloads need the MCP engine (not switched on)."
    from ._cap_brightspace_mcp import fmt_downloads
    return fmt_downloads(_bs(person_id).download_matching(course, file))


def h_connections(person_id, **_):
    from . import _cap_google as g
    from . import _cap_msgraph as ms
    lines = []
    lines.append("Outlook mail: " + ("connected (Graph)" if ms.has_token(person_id) else
                                     "web profile only (read-only)" if has_profile(person_id, "outlook") else
                                     f"not connected -> {LOGIN} outlook --person {person_id}"))
    if calendar_backend(person_id) == "google":
        lines.append("Calendar (Google): " + ("connected" if g.has_token(person_id) else
                                              "read-only via ICS" if g.ics_url(person_id) else
                                              f"not connected -> {LOGIN} google --person {person_id}"))
    else:
        lines.append("Calendar (Outlook): " + ("connected" if ms.has_token(person_id) else
                                               f"not connected -> {LOGIN} outlook --person {person_id}"))
    if _bs_engine() == "mcp":
        from ._cap_brightspace_mcp import is_connected
        lines.append("Brightspace: " + ("connected (brightspace-mcp-server; SMS-code sign-in by text)" if is_connected(person_id)
                                        else "not connected yet -> signs in by text on the first school question"))
    else:
        lines.append("Brightspace: " + ("profile saved" if has_profile(person_id, "brightspace") else
                                        f"not connected -> {LOGIN} brightspace --person {person_id}"))
    lines.append(f"Reminders/notes: {notes.person_root(person_id)}")
    return "\n".join(lines)


def _owner() -> str:
    from . import persons
    return persons.owner()


def h_package_yourself(person_id, workspace: str = "light", dest: str = "", **_):
    """Start `donna export` in the background: one encrypted .donna file."""
    if person_id != _owner():
        return "Only Donna's owner can package her (it holds everyone's data)."
    from . import migrate
    if workspace not in ("light", "full", "none"):
        workspace = "light"
    r = migrate.start_background(person_id, workspace=workspace, dest=dest)
    if r.get("error"):
        return f"Couldn't start packaging: {r['error']}"
    pw = (f"passphrase {r['passphrase']} (made just now; text it to them. It is "
          "not saved in any file, only in this chat, and without it the file "
          "can't be opened)")
    return (f"Packaging started in the background: {r['out']}, {pw}. Workspace: "
            f"{workspace} (light skips media, model weights, build output, files over 50 MB, venvs, "
            "caches, logs and browser profiles; 'full' keeps them). A text goes out automatically when the file is "
            "ready. On the new Mac: set Donna up (docs/MIGRATION.md), then "
            "`python -m donna import <file>`.")


# ---------------------------------------------------------------- registry
S = lambda **props: {"type": "object", "properties": props,
                     "required": [k for k, v in props.items() if v.pop("_req", False)]}
STR = lambda d, req=False: {"type": "string", "description": d, "_req": req}
INT = lambda d: {"type": "integer", "description": d}
BOOL = lambda d: {"type": "boolean", "description": d}
LST = lambda d: {"type": "array", "items": {"type": "string"}, "description": d}

TOOLS: dict[str, tuple[Callable, str, dict]] = {
    "web_search": (h_web_search, "Search the web (DuckDuckGo). Not for weather, hours, open-now or "
                   "travel times: use get_weather / places_search / place_details / directions. "
                   "'near me' uses the person's saved location.",
                   S(query=STR("what to search", True), near=STR("optional place, e.g. 'Science Hall, State University'"))),
    "web_fetch": (h_web_fetch, "Fetch a web page and return its readable text and links.",
                  S(url=STR("URL", True))),
    "lookup_trading_signal": (h_lookup_trading_signal, "Look up published stock-return signals (momentum, "
                              "reversal, value, accruals...) in the Open Source Asset Pricing library: ~330 "
                              "signals from research papers with definition, years tested, original t-stat and "
                              "whether it is a real predictor or a placebo. Use for strategy/backtest ideas "
                              "instead of recalling signals from memory. No arguments = overview.",
                              S(query=STR("words ('momentum', '52 week high', an author) or an acronym "
                                          "('Mom12m') for the full definition"),
                                data=STR("only signals needing this data: Price, Trading, Accounting, Analyst, "
                                         "Options, 13F, Event, Other (Price/Trading = free price+volume data)"),
                                include_placebos=BOOL("also list signals the papers did NOT show to predict returns"),
                                limit=INT("default 8, max 25"))),
    "get_weather": (h_get_weather, "LIVE weather (National Weather Service + Open-Meteo, fetched now). "
                    "REQUIRED for any weather/temperature/rain/forecast question — never answer weather "
                    "from memory or web snippets. Empty location = where they are now (Find My), else the saved default.",
                    S(location=STR("place or 'lat,lon' (default: where they are now, else saved location)"),
                      day=STR("'today', 'tomorrow', 'weekend', 'saturday', '2026-10-03' (default: all days)"),
                      days=INT("how many days ahead (default 7, max 16)"))),
    "places_search": (h_places_search, "LIVE Google Maps search for places near a location: names, ratings, "
                      "addresses, open-now status; with open_at it checks each place's real weekly hours "
                      "(e.g. 'what's open at 2am'). REQUIRED for restaurants/stores/open-now/hours "
                      "questions. For 'what's open at 2am'-type questions call it twice with different queries "
                      "(e.g. 'late night food' and 'fast food') and combine. Takes ~10-30s.",
                      S(query=STR("what, e.g. 'late night food', 'coffee', 'pharmacy'", True),
                        near=STR("area or building (default: where they are now, else saved location)"),
                        open_at=STR("optional time to check: 'now', '2am', 'saturday 11pm', '2026-10-03 02:00'"),
                        limit=INT("default 8"))),
    "place_details": (h_place_details, "LIVE Google Maps details for ONE named place: weekly hours, "
                      "open-now status, address, phone, website, rating. Use for 'when does X close', "
                      "'is X open'.",
                      S(name=STR("place name, e.g. 'Corner Cafe'", True),
                        near=STR("optional city/area"), open_at=STR("optional time to check, e.g. 'friday 1am'"))),
    "directions": (h_directions, "LIVE Google Maps travel time/route: walking, driving, bicycling, or "
                   "transit (city bus times, live). REQUIRED for distance / how long to walk / bus questions.",
                   S(destination=STR("where to", True), origin=STR("from where (default: where they are now, else saved location)"),
                     mode=STR("walking (default), driving, bicycling, transit"))),
    "my_location": (h_my_location, "LIVE: where the person is right now, read from Apple Find My "
                    "(they share their location with Donna's Mac). Returns place/address, when Find My "
                    "last updated it and how fresh it is. Use for 'where am I', 'how far am I from X', "
                    "or before answering anything that depends on where they are. The weather / places / "
                    "directions tools already use it automatically for 'near me'.", S()),
    "set_location": (h_set_location, "Save the person's default location for 'near me' searches "
                     "(used when their live Find My location isn't available).",
                     S(location=STR("e.g. 'State University, Springfield, IL'", True))),
    "calendar_events": (h_calendar_events, "List the person's calendar events (Google Calendar or "
                        "Outlook, per person). Outlook reads ALL of their calendars (main, classes, workout/"
                        "training plan, holidays, ...), merged by time, each event tagged [calendar name]; "
                        "this is the full schedule, so use it for any 'what's on / what's my workout' "
                        "question. day: 'today', 'tomorrow', 'friday', '2026-10-02' or 'week'.",
                        S(day=STR("which day (default today)"), days=INT("how many days (default 1)"))),
    "create_event": (h_create_event, "Add an event to the person's own calendar. Only include attendees if "
                     "they asked to invite people (that sends invites and needs their OK).",
                     S(title=STR("event title", True), start=STR("start, e.g. '2026-10-02 14:00' or 'friday 3pm'", True),
                       end=STR("end time (optional)"), duration_minutes=INT("default 60"),
                       location=STR("where"), notes_text=STR("description"),
                       attendees=LST("emails to invite (sends invites!)"), all_day=BOOL("all-day event"))),
    "delete_event": (h_delete_event, "Delete (cancel) an event from the person's own calendar, found by "
                     "title words and day. If several match it lists them so you can ask which. If the event has "
                     "other attendees it refuses unless notify_attendees=true (they get a cancellation; ask first).",
                     S(title=STR("words from the event title, e.g. 'Date night'", True),
                       day=STR("day of the event: '2026-10-02', 'friday' (default: next 60 days)"),
                       start_time=STR("start time to tell apart same-named events, e.g. '7pm'"),
                       notify_attendees=BOOL("only after the person OKs notifying the other attendees"))),
    "update_event": (h_update_event, "Change an event on the person's own calendar (reschedule, rename, move "
                     "location, edit notes), found by title words and day. new_start alone keeps the length. "
                     "Events with other attendees need notify_attendees=true (they get an update; ask first).",
                     S(title=STR("words from the current event title", True),
                       day=STR("current day of the event (default: next 60 days)"),
                       start_time=STR("current start time, to tell apart same-named events"),
                       new_title=STR("new title"), new_start=STR("new start, e.g. 'saturday 8pm'"),
                       new_end=STR("new end time"), duration_minutes=INT("new length in minutes"),
                       location=STR("new location"), notes_text=STR("new description"),
                       notify_attendees=BOOL("only after the person OKs notifying the other attendees"))),
    "add_reminder": (h_add_reminder, "Save a reminder in the person's reminders file. With a due time Donna "
                     "texts them when it's due. important=true (they say it's important, or it's an assignment/"
                     "deadline they want escalated): Donna also FaceTime Audio calls them when it's due and keeps "
                     "re-calling every few minutes until they pick up or text an ack. For a deadline pass the "
                     "deadline as due and lead='3 hours' (or what they asked) to fire that long before it.",
                     S(text=STR("what to remember", True), due=STR("optional: '2026-09-29 14:00', 'tomorrow 9am', 'in 2 hours'"),
                       important=BOOL("call until acked (see above)"),
                       lead=STR("optional: remind this long before due, e.g. '3 hours', '30 min'"))),
    "ack_reminder": (h_ack_reminder, "They acknowledged an important reminder (\"got it\", \"stop calling\", "
                     "\"I'm on it\"): stop the FaceTime calls about it. Without ref: every one calling now. Use "
                     "complete_reminder instead if they say it's done.",
                     S(ref=STR("optional id or words"))),
    "set_reminder_important": (h_set_reminder_important, "Flag an existing reminder important (FaceTime them until "
                               "acked when due) or unflag it.",
                               S(ref=STR("id or words", True), important=BOOL("default true"))),
    "list_reminders": (h_list_reminders, "List open reminders (soonest first).",
                       S(include_done=BOOL("also show completed"))),
    "complete_reminder": (h_complete_reminder, "Mark a reminder done by id (r3) or by words from it.",
                          S(ref=STR("id or words", True))),
    "snooze_reminder": (h_snooze_reminder, "Move a reminder's due time.",
                        S(ref=STR("id or words", True), until=STR("new time", True))),
    "add_note": (h_add_note, "Save a note (facts, ideas, lists) to the person's notes file.",
                 S(text=STR("note text", True), tags=LST("optional tags"))),
    "search_notes": (h_search_notes, "Search the person's notes and reminders.",
                     S(query=STR("words to look for", True))),
    "list_notes": (h_list_notes, "Show the most recent notes.", S(limit=INT("default 10"))),
    "email_list": (h_email_list, "List recent emails in the person's Outlook / Microsoft 365 mailbox (newest first).",
                   S(folder=STR("inbox (default), sentitems, drafts, archive"), unread_only=BOOL("only unread"),
                     limit=INT("default 10"))),
    "email_search": (h_email_search, "Search the person's Outlook mail.",
                     S(query=STR("search text (sender, subject, words)", True), limit=INT("default 10"))),
    "email_read": (h_email_read, "Read one email by the id shown in a list/search.",
                   S(id=STR("message id", True))),
    "email_draft": (h_email_draft, "Create an email DRAFT in Outlook (not sent). For replies pass reply_to_id.",
                    S(to=LST("recipient emails"), subject=STR("subject"), body=STR("plain-text body", True),
                      cc=LST("cc emails"), reply_to_id=STR("message id to reply to"))),
    "send_email_draft": (h_send_email_draft, "SEND an existing Outlook draft. Only after the person explicitly "
                         "confirmed sending this exact draft.", S(draft_id=STR("draft id", True))),
    "brightspace_upcoming": (h_brightspace_upcoming, "Upcoming Brightspace assignments/quizzes/due dates.",
                             S(days=INT("look-ahead days (default 7)"))),
    "brightspace_announcements": (h_brightspace_announcements, "Recent Brightspace course announcements.",
                                  S(course=STR("optional course filter, e.g. 'CHEM 101'"), limit=INT("default 6"))),
    "brightspace_grades": (h_brightspace_grades, "Brightspace grades (final + recent items) per course.",
                           S(course=STR("optional course filter"))),
    "brightspace_courses": (h_brightspace_courses, "List the person's active Brightspace courses.", S()),
    "brightspace_syllabus": (h_brightspace_syllabus, "Get a course's syllabus (link/text) from Brightspace.",
                             S(course=STR("course filter, e.g. 'CHEM 101'", True))),
    "brightspace_assignments": (h_brightspace_assignments, "Assignments/quizzes with direct submit links.",
                                S(course=STR("optional course filter"))),
    "brightspace_download": (h_brightspace_download, "Download Brightspace course files (lecture notes, handouts, "
                             "syllabus) whose name matches, into the person's Brightspace folder. Returns saved paths "
                             "and links.", S(course=STR("course, e.g. 'CS 350'", True), file=STR("words from the file name", True))),
    "package_yourself": (h_package_yourself, "Package everything Donna knows and works on (memory, notes, "
                         "reminders, conversations, task history, workspace projects, AJAP data, settings, "
                         "credentials) into ONE encrypted .donna file for moving to a new computer. Use when "
                         "the owner says 'package yourself', 'export yourself', 'back yourself up to move'. "
                         "Runs in the background (minutes to hours) and texts when done. Give the owner the "
                         "passphrase it returns (always freshly generated).",
                         S(workspace=STR("light (default: skips media, model weights, build output and files "
                                         "over 50 MB), full (everything), or "
                                         "none (no workspace projects)"),
                           dest=STR("optional folder on this Mac to put the file in (e.g. a USB drive "
                                    "/Volumes/X or iCloud Drive); default ~/Donna/<Name>/exports"))),
    "connections": (h_connections, "Show which accounts (Outlook, calendar, Brightspace) are connected and how "
                    "to connect the rest.", S()),
}

# Tools that reach other people -> must be confirmed first.
GATED = {"send_email_draft"}


def needs_approval(name: str, args: dict) -> bool:
    return name in GATED or (name == "create_event" and bool(args.get("attendees"))) or \
        (name in ("delete_event", "update_event") and bool(args.get("notify_attendees")))


# Signed out? The core registers a handler (signin.SignInManager.needed) that
# re-authenticates by text and queues the request; without one the error text
# (with the one-time login command) is returned as before.
AUTH_HANDLER: Callable | None = None


def set_auth_handler(fn: Callable | None) -> None:
    """fn(person_id, service, detail) -> text for the model."""
    global AUTH_HANDLER
    AUTH_HANDLER = fn


def call(person_id: str, name: str, args: dict | None = None) -> str:
    """Run a capability synchronously and return compact text (errors as text too)."""
    fn = TOOLS[name][0]
    try:
        return fn(person_id, **(args or {}))
    except Exception as e:
        from .signin import service_for
        svc = service_for(e)
        if svc and AUTH_HANDLER is not None:
            try:
                return AUTH_HANDLER(person_id, svc, str(e))
            except Exception as he:
                return f"{name} failed: signed out of {svc}, and re-signing in failed ({he})"
        if isinstance(e, NeedsLogin) or type(e).__name__ in ("GraphAuthError", "GoogleAuthError"):
            return str(e)
        return f"{name} failed: {e}"


def tools(person_id: str, approve: Callable | None = None, only: list[str] | None = None) -> list:
    """SdkMcpTool objects bound to person_id (use with create_sdk_mcp_server)."""
    from claude_agent_sdk import tool

    out = []
    for name, (_fn, desc, schema) in TOOLS.items():
        if only and name not in only:
            continue

        def make(name=name, desc=desc, schema=schema):
            @tool(name, desc, schema)
            async def handler(args: dict[str, Any]):
                if approve is not None and needs_approval(name, args):
                    ok = approve(person_id, "send", f"{name}: {json.dumps(args)[:300]}")
                    if inspect.isawaitable(ok):
                        ok = await ok
                    if not ok:
                        return {"content": [{"type": "text", "text": "Not approved by the person; not done."}]}
                text = await asyncio.to_thread(call, person_id, name, args)
                return {"content": [{"type": "text", "text": text}]}
            return handler
        out.append(make())
    return out


def server(person_id: str, name: str = "donna", approve: Callable | None = None):
    from claude_agent_sdk import create_sdk_mcp_server
    return create_sdk_mcp_server(name, tools=tools(person_id, approve))


def tool_names(server_name: str = "donna") -> list[str]:
    return [f"mcp__{server_name}__{n}" for n in TOOLS]


# ------------------------------------------------ proactive reminder hooks
def due_reminders(person_id: str, now: dt.datetime | None = None, mark: bool = True) -> list[dict]:
    """Open reminders now due that haven't been texted yet; marks them surfaced.
    Each: {id, text, due (datetime), line}. The core texts them and may offer snooze."""
    return notes.due_reminders(person_id, now, mark=mark)


def reminder_files(person_id: str) -> list[str]:
    """Paths for the core's knowledge-base index."""
    return [notes.reminders_path(person_id), notes.notes_path(person_id)]
