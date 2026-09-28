"""Pure helpers for the GUI: formatting, parsing, and event wording.

Nothing here imports tkinter, so all of it is testable headless — and the parts
most worth testing (what a controller event says to a person, what counts as a
pasted link) are exactly the parts with no widgets in them.
"""
from __future__ import annotations

import copy
import re
import time

from .. import config, people

JOB_TYPES = (("internship", "Internship"), ("new_grad", "New grad"),
             ("coop", "Co-op"))
JOB_TYPE_LABELS = dict(JOB_TYPES)

OUTCOME_LABELS = {"": "No news yet", "interviewing": "Interviewing",
                  "rejected": "Rejected", "offer": "Offer",
                  "withdrawn": "Withdrawn"}

# How often discovery runs, as the schedule picker offers it. 0 = manual only.
SCHEDULES = (("Manual only", 0), ("Every hour", 3600),
             ("Every 5 hours", 5 * 3600), ("Once a day", 24 * 3600))

SOURCE_LABELS = {"simplify": "SimplifyJobs",
                 "simplify_newgrad": "SimplifyJobs",   # Kind says new grad
                 "zshah": "zshah list",
                 "manual": "Added by you", "jobfinder": "JobFinder",
                 "ats:greenhouse": "Greenhouse", "ats:lever": "Lever",
                 "ats:ashby": "Ashby"}


def job_type_label(value) -> str:
    return JOB_TYPE_LABELS.get(value or "", "—")


def source_label(value) -> str:
    value = value or ""
    if value in SOURCE_LABELS:
        return SOURCE_LABELS[value]
    if value.startswith("github:"):
        return "GitHub: " + value.split(":", 1)[1].rsplit("/", 1)[-1]
    if value.startswith("ats:"):             # a job board AJAP has no name for
        return value.split(":", 1)[1].capitalize()
    # Never show an internal identifier ("some_source") as if it were a name.
    return value.replace("_", " ").capitalize() if value else "—"


def schedule_label(auto_poll: bool, interval_secs) -> str:
    """The picker entry for a saved (auto_poll, interval) pair."""
    if not auto_poll:
        return SCHEDULES[0][0]
    best = min(SCHEDULES[1:], key=lambda s: abs(s[1] - int(interval_secs or 0)))
    return best[0]


def schedule_value(label: str) -> tuple:
    """(auto_poll, poll_interval_secs) for a picker entry; interval None = keep."""
    secs = dict(SCHEDULES).get(label, 0)
    return (True, secs) if secs else (False, None)


def fmt_time(epoch, with_time: bool = True) -> str:
    """Epoch seconds -> short local timestamp; '' when unset."""
    if not epoch:
        return ""
    try:
        fmt = "%Y-%m-%d %H:%M" if with_time else "%Y-%m-%d"
        return time.strftime(fmt, time.localtime(float(epoch)))
    except (TypeError, ValueError, OverflowError):
        return ""


def fmt_clock(epoch) -> str:
    """'3:40 PM' for a time later today."""
    try:
        return time.strftime("%I:%M %p",
                             time.localtime(float(epoch))).lstrip("0")
    except (TypeError, ValueError, OverflowError):
        return "later"


def fmt_duration(seconds) -> str:
    """A rough human duration: '5h', '4h 58m', '45s'."""
    try:
        seconds = int(max(0, float(seconds)))
    except (TypeError, ValueError):
        return "?"
    if seconds < 60:
        return "%ds" % seconds
    minutes, hours = (seconds // 60) % 60, seconds // 3600
    if hours and minutes:
        return "%dh %dm" % (hours, minutes)
    if hours:
        return "%dh" % hours
    return "%dm" % minutes


def ago(epoch, now: float = None) -> str:
    if not epoch:
        return "never"
    try:
        delta = (now or time.time()) - float(epoch)
    except (TypeError, ValueError):
        return "?"
    if delta < 60:
        return "just now"
    if delta < 3600:
        return "%dm ago" % (delta // 60)
    if delta < 86400:
        return "%dh ago" % (delta // 3600)
    return "%dd ago" % (delta // 86400)


def pace_text(this_hour: int, per_hour: int, today: int, per_day: int) -> str:
    """'3 of 10 in the last hour · 12 of 40 in the last 24 h'.

    Rolling windows, the way the pace limit counts them; 0 reads 'no limit'.
    """
    def part(n, limit, span):
        return ("%d of %d %s" % (n, limit, span) if limit
                else "%d %s (no limit)" % (n, span))
    return "%s · %s" % (part(this_hour, per_hour, "in the last hour"),
                        part(today, per_day, "in the last 24 h"))


#: A pasted chunk that is a job link rather than a stray word.
_URL_RE = re.compile(r"https?://\S+", re.I)


def parse_links(text: str) -> tuple:
    """(urls, rejected) from pasted text.

    Forgiving about shape (one per line, comma separated, a wall of text) and
    strict about content: anything that is not an http(s) URL is returned as
    rejected so it can be shown rather than silently queued or dropped.
    """
    urls, rejected, seen = [], [], set()
    for chunk in re.split(r"[\s,]+", text or ""):
        chunk = chunk.strip().strip("<>\"'")
        if not chunk:
            continue
        if not _URL_RE.fullmatch(chunk):
            rejected.append(chunk)
            continue
        if chunk not in seen:
            seen.add(chunk)
            urls.append(chunk)
    return urls, rejected


def humanize(key: str) -> str:
    """'phone_country_code' -> 'Phone country code' for fields with no label."""
    text = (key or "").replace("_", " ").strip()
    return text[:1].upper() + text[1:]


# ------------------------------------------------------------ controller events

# Older event names the pipeline used before the contract; mapped so a mixed
# build still reads sensibly rather than logging raw identifiers.
_ALIASES = {"application_start": "applying", "parked": "needs_review",
            "application_error": "error"}


def event_job(event: dict) -> tuple:
    """(listing_id, company, title) from an event, old or new shape."""
    listing = event.get("listing") or {}
    return (event.get("listing_id") or listing.get("id") or "",
            event.get("company") or listing.get("company") or "",
            event.get("title") or listing.get("title") or "")


def event_type(event: dict) -> str:
    etype = event.get("type", "")
    return _ALIASES.get(etype, etype)


def describe_event(event: dict) -> str | None:
    """One plain sentence for the activity log, or None to log nothing."""
    etype = event_type(event)
    _lid, company, title = event_job(event)
    job = " at ".join(p for p in (title, company) if p) or "this job"
    where = company or "this job"
    detail = (event.get("error") or event.get("reason")
              or event.get("message") or "")
    if etype == "started":
        return "Started — working through the queue."
    if etype == "stopped":
        return "Stopped."
    if etype == "paused":
        return "Paused. Press Resume to carry on."
    if etype == "resumed":
        return "Resumed."
    if etype == "applying":
        return "Applying to %s." % job
    if etype == "filled":
        n = event.get("filled")
        count = " (%d fields)" % n if isinstance(n, int) else ""
        return "Filled the %s form%s." % (where, count)
    if etype == "awaiting_approval":
        return "%s is ready for your approval — open Review." % where
    if etype == "submitting":
        return "Submitting %s…" % job
    if etype == "submitted":
        return "Submitted %s." % job
    if etype == "submit_failed":
        return "Could not submit %s%s. It is back in Review." % (
            where, ": " + detail if detail else "")
    if etype == "needs_review":
        return "%s needs you%s — open Review." % (
            where, ": " + detail if detail else "")
    if etype == "pace_wait":
        until = event.get("until")
        return ("Pace limit reached — the next application starts at %s."
                % fmt_clock(until) if until else "Pace limit reached — waiting.")
    if etype == "error":
        return "Problem%s: %s" % (" with " + where if company else "",
                                  detail or "unknown error")
    if etype == "log":
        return event.get("message") or None
    return None


# -------------------------------------------------------------- people

#: Settings each person has their own value for (AppConfig field names).
PERSON_FIELDS = frozenset(people.PERSON_OWNED.values())


def copy_shared_settings(source, target) -> None:
    """Give `target` every shared setting of `source`: all saved fields except
    the ones a person owns and the runtime (per-person path) fields."""
    skip = PERSON_FIELDS | set(config.RUNTIME_FIELDS)
    for key, value in vars(source).items():
        if key not in skip and hasattr(target, key):
            setattr(target, key, copy.deepcopy(value))
