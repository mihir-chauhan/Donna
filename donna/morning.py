"""The 8am morning summary, one per person (quiet hours end then).

`gather` collects what Donna knows without a tool call: what she held
overnight (quiet.py), background tasks finished / still going / asking,
AJAP submissions and what waits on them, pending approvals and sign-ins.
`prompt` turns that into the brief's event turn, where the brain adds what
needs a tool: important new emails, today's calendar, due dates.

Per person only: every source here is read for `pid` alone (their donna.db,
their tasks, their AJAP store, their mail and calendar through their own
capability tools). The other person is never looked at.
"""
from __future__ import annotations

import logging
import time

from . import persons, quiet

log = logging.getLogger("donna.morning")

LINES = 12          # per section


def _cut(text, n: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def tasks_section(hub, pid: str, since: float) -> list:
    store = getattr(getattr(hub, "tasks", None), "store", None)
    if store is None:
        return []
    done, going, asking = [], [], []
    for t in store.for_person(pid):
        if t.get("person_id") != pid:
            continue
        state, updated = t.get("state"), float(t.get("updated") or 0)
        if state in ("done", "failed", "cancelled"):
            if updated < since:
                continue
            what = {"done": "finished", "failed": "FAILED",
                    "cancelled": "cancelled"}[state]
            detail = t.get("result") or t.get("error") or t.get("last_update")
            files = [a for a in t.get("artifacts") or [] if a]
            done.append(f"- {what}: {t['title']} — {_cut(detail, 300)}"
                        + (f" [files: {', '.join(map(str, files[:4]))}]"
                           if files else ""))
        elif state in ("waiting_input", "waiting_approval"):
            asking.append(f"- waiting on them: {t['title']} — "
                          f"{_cut(t.get('pending_question') or t.get('last_update'))}")
        else:
            going.append(f"- still working: {t['title']} — "
                         f"{_cut(t.get('last_update'), 120)}")
    return (done + going + asking)[:LINES * 2]


def ajap_section(hub, pid: str, since: float) -> list:
    if not getattr(hub, "use_ajap", False):
        return []
    got = hub.ajap(pid)
    if not got:
        return []
    cfg, store = got
    out = []
    try:
        rows = store.conn.execute(
            "SELECT l.company, l.title FROM applications a JOIN listings l "
            "ON l.id = a.listing_id WHERE a.submitted_at >= ? "
            "ORDER BY a.submitted_at", (since,)).fetchall()
        subs = [f"{r['company'] or '?'} · {r['title'] or '?'}" for r in rows]
        out.append(f"- submitted overnight: {len(subs)}"
                   + (": " + "; ".join(subs[:LINES]) if subs else ""))
        counts = store.counts()
        out.append(f"- totals: {counts.get('applied', 0)} submitted in all, "
                   f"{counts.get('queued', 0)} jobs queued")
    except Exception as e:
        log.info("AJAP counts for %s unavailable: %s", pid, e)
    finally:
        try:
            store.close()
        except Exception:
            pass
    host = getattr(hub, "ajap_host", None)
    if host is not None:
        try:
            if host.is_running(pid):
                out.append("- AJAP run: "
                           + ("paused" if host.is_paused(pid) else "running"))
            pending = host.ops.pending(pid, remember=False)
            out.append("- waiting on them in AJAP:\n"
                       + "\n".join("  " + l for l in
                                   pending.splitlines()[:LINES]))
        except Exception as e:
            log.info("AJAP pending for %s unavailable: %s", pid, e)
    return out


def waiting_section(hub, pid: str) -> list:
    out = []
    for a in hub.kb(pid).approvals("pending"):
        out.append(f"- approval {pid}-{a['id']} ({a['kind']}): "
                   f"{_cut(a['summary'], 300)}")
    signin = getattr(hub, "signin", None)
    if signin is not None:
        try:
            for f in signin.pending(pid):
                out.append(f"- sign-in to {f['label'] or f['service']} "
                           f"waiting for {f['waiting_for'] or 'them'}")
        except Exception as e:
            log.info("sign-ins for %s unknown: %s", pid, e)
    return out


def gather(hub, pid: str, since: float, held: list) -> dict:
    """Everything known for `pid`'s summary, section -> lines."""
    facts = {}
    for name, fn in (("Background tasks", lambda: tasks_section(hub, pid, since)),
                     ("AJAP", lambda: ajap_section(hub, pid, since)),
                     ("Waiting on them", lambda: waiting_section(hub, pid))):
        try:
            facts[name] = fn()
        except Exception as e:
            log.warning("morning %s for %s failed: %s", name, pid, e)
            facts[name] = [f"- (couldn't read this: {type(e).__name__})"]
    lines = quiet.describe(held, hub.settings)
    facts["Held overnight (not texted yet)"] = lines.splitlines() if lines \
        else []
    files = [it["path"] for it in held
             if it.get("kind") == "file" and it.get("source") != "ajap"]
    if files:
        facts["Files held overnight (sent right after your summary)"] = \
            [f"- {p}" for p in files]
    return facts


def prompt(hub, pid: str, since: float, facts: dict, now: float = None) -> str:
    now = time.time() if now is None else now
    s = hub.settings
    name = persons.get(pid).name
    since_s = quiet.local(since, s).strftime("%a %-I:%M%p").lower()
    today = quiet.local(now, s).strftime("%A %B %-d")
    body = "\n\n".join(f"{k}:\n" + ("\n".join(v) if v else "- nothing")
                       for k, v in facts.items())
    return (
        f"It's morning ({today}); quiet hours just ended. Send {name} their "
        "MORNING SUMMARY now. Only their own data: never mention the other "
        "person or anything of theirs.\n\n"
        "First check with your tools (only theirs):\n"
        f"1. Email: important new emails since {since_s} (email_list / "
        "email_search). Keep the ones that matter: real people, school, "
        "jobs/recruiters, deadlines, money, replies they're waiting on. Skip "
        "newsletters, promos, automated noise. Sender + one-line gist.\n"
        "2. Calendar: today's events with times (calendar_events).\n"
        "3. Due dates: anything due today or in the next 2 days (calendar, "
        "their reminders, notes; Brightspace if it's already connected).\n"
        "If a source is signed out or fails, say so in a few words; don't "
        "start a sign-in now.\n\n"
        "Then add from the facts below: what was worked on overnight "
        "(tasks finished with their result in a line, still in progress, "
        "AJAP submissions / pending) and everything waiting on them "
        "(approvals, questions, sign-ins). Held overnight items are things "
        "you'd have texted during quiet hours: fold them in, don't repeat "
        "them one by one if they're stale.\n\n"
        "Format: ONE short text first — the 3-6 lines that matter most "
        "(headline emails, first event, what's due, what needs them). If the "
        "full summary is longer than that, also write it with "
        "send_document (title 'Morning summary') with a section each for "
        "Email, Today, Due soon, Overnight work, Waiting on you. Skip empty "
        "sections. A finished task's file they haven't seen goes with "
        "send_file.\n\n"
        f"Facts gathered for {name}:\n{body}")


def fallback(facts: dict) -> str:
    """The plain summary when the brain turn fails."""
    lines = ["Good morning. I couldn't pull your email and calendar just "
             "now; here's the overnight part:"]
    for k, v in facts.items():
        if v and not k.startswith("Files"):
            lines.append(f"{k}:\n" + "\n".join(v[:5]))
    return "\n\n".join(lines) if len(lines) > 1 else \
        "Good morning. Nothing came up overnight."


def ajap_texts(held: list) -> tuple:
    """AJAP's held texts, verbatim (they carry reply codes like "approve
    2"), and its held files."""
    texts = [it["text"] for it in held
             if it.get("source") == "ajap" and it.get("kind") == "text"
             and it.get("text")]
    files = [it["path"] for it in held
             if it.get("source") == "ajap" and it.get("kind") == "file"
             and it.get("path")]
    return texts, files
