"""Donna's proactive control loop: `python -m donna proactive tick | brief`.

The owner (people.json) runs Donna the way a boss runs an employee: checks
on all the work, expects things done before they ask, and wants a sharp
update every morning. This module is Donna doing that to herself.

launchd (com.donna.proactive, every 20 min) runs `tick`:

  1. CHECK every source cheaply (no LLM): background tasks (state AND their
     logs / files), AJAP, pending approvals, Outlook inbox, Brightspace,
     calendar next 48h (conflicts), reminders, exams (proactive_exams), a
     training plan (training_plan) and watched folders (proactive_watch),
     all optional settings in data/donna/config.json.
  2. ACT on broken work herself: a stalled task gets a status nudge, then a
     cancel + follow-up task; a failed task gets one follow-up task that
     diagnoses and finishes it; stale watcher reminders get cleared. Task
     actions go to the daemon through request files (requests/*.json); the
     daemon owns the task engine.
  3. DECIDE what's urgent: a deadline within 24h, an important email, a
     failure she couldn't fix. Only those are texted (through a reminder due
     now, so quiet hours still hold them); everything else waits for the
     8am briefing. state.json remembers what was said, so nothing repeats.
  4. ANTICIPATE (an agent run, at most every few hours or when important
     mail lands): prep for tomorrow's classes / midterms / calls, draft
     email replies (drafts only; nothing is sent to anyone), save it under
     ~/Donna/<Name>/proactive/prep/<date>/.

`brief` (com.donna.proactive-brief, 7:40am) writes the day's briefing: a
short plain-text message plus a detailed PDF. The daemon's 8am morning
summary sends that prepared briefing (morning.py / daemon.morning); if it's
missing, the old summary runs as before.

Files (Donna reads these): <data>/proactive/proactive.log (what the loop saw
and did), journal/<date>.jsonl (structured events for the briefing),
state.json, snapshot.json (latest facts), briefings/<date>.txt|.md|.json.
"""
from __future__ import annotations

import inspect
import datetime as dt
import fcntl
import glob
import hashlib
import itertools
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback

from . import persons, settings as settingsmod

log = logging.getLogger("donna.proactive")



def _pid() -> str:
    """Whom the loop works for: the owner in people.json."""
    return persons.owner()


STALL_MIN = 45            # running task quiet this long: nudge it
STALL_KILL_MIN = 100      # still quiet: cancel + follow-up task
WAITING_MIN = 120         # waiting on the owner this long: in the briefing
FAILED_LOOKBACK_H = 36    # failed tasks newer than this get a follow-up
MAX_ACTIONS = 3           # task actions per tick
MAX_URGENT_PER_DAY = 3    # urgent texts, all kinds
ANTICIPATE_EVERY_H = 4
BRIEF_HOUR, BRIEF_MIN = 7, 40



def exams() -> list:
    """[(what, "YYYY-MM-DD"), ...] from settings.proactive_exams."""
    out = []
    for row in getattr(_settings(), "proactive_exams", None) or []:
        try:
            what, day = (row["what"], row["date"]) if isinstance(row, dict) \
                else (row[0], row[1])
            dt.date.fromisoformat(str(day))
            out.append((str(what), str(day)))
        except Exception:
            continue
    return out

# Senders whose mail is never "important" on its own.
NOISE = re.compile(r"(no-?reply|noreply|donotreply|d2lsupport|notifications?@|"
                   r"arxiv\.org|newsletter|digest|marketing|linkedin\.com|"
                   r"handshake|news@|info@|updates?@|mailer|substack|medium\.com|"
                   r"github\.com|calendar-notification|microsoft\.com)", re.I)


def hands_off(addr: str) -> bool:
    """Threads Donna must not touch (the owner handles them): addresses or
    regexes in settings.proactive_hands_off."""
    for pat in getattr(_settings(), "proactive_hands_off", None) or []:
        try:
            if re.search(str(pat), addr or "", re.I):
                return True
        except re.error:
            if str(pat).lower() == (addr or "").lower():
                return True
    return False

WATCHER_REMINDER = re.compile(r"^(Task watch:|Mac health:|Donna loop:)", re.I)


# ------------------------------------------------------------------ paths
def data_dir() -> str:
    return settingsmod.data_root()


def pdir() -> str:
    d = os.path.join(data_dir(), "proactive")
    for sub in ("journal", "requests", "briefings", "handled"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    return d


def workspace() -> str:
    return persons.get(_pid()).workspace


def notes_dir() -> str:
    return os.path.join(data_dir(), _pid(), "notes")


def prep_dir(day: str) -> str:
    d = os.path.join(workspace(), "proactive", "prep", day)
    os.makedirs(d, exist_ok=True)
    return d


def _settings():
    return settingsmod.Settings.load()


def local_now(now: float = None) -> dt.datetime:
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(getattr(_settings(), "quiet_tz", "") or
                  "America/New_York")
    return dt.datetime.fromtimestamp(time.time() if now is None else now, tz)


def today(now: float = None) -> str:
    return local_now(now).strftime("%Y-%m-%d")


# ------------------------------------------------------------ state & log
def load_state() -> dict:
    try:
        with open(os.path.join(pdir(), "state.json")) as f:
            st = json.load(f)
    except Exception:
        st = {}
    for k in ("reported", "urgent", "handled", "seen_mail", "seen_bs",
              "anticipated"):
        st.setdefault(k, {})
    return st


def save_state(st: dict) -> None:
    # Forget what's older than two weeks so the file stays small.
    cut = time.time() - 14 * 86400
    for k in ("reported", "urgent", "seen_mail", "seen_bs"):
        st[k] = {a: b for a, b in st[k].items()
                 if not isinstance(b, (int, float)) or b > cut}
    p = os.path.join(pdir(), "state.json")
    with open(p + ".tmp", "w") as f:
        json.dump(st, f, indent=1, default=str)
    os.replace(p + ".tmp", p)


def plog(msg: str) -> None:
    line = f"{local_now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    with open(os.path.join(pdir(), "proactive.log"), "a") as f:
        f.write(line + "\n")
    log.info(msg)


def journal(kind: str, text: str, **extra) -> None:
    """kind: action | found | prepared | urgent | problem"""
    e = {"at": time.time(), "kind": kind, "text": text, **extra}
    with open(os.path.join(pdir(), "journal", today() + ".jsonl"), "a") as f:
        f.write(json.dumps(e, default=str) + "\n")
    plog(f"[{kind}] {text}")


def journal_since(since: float) -> list:
    out = []
    for p in sorted(glob.glob(os.path.join(pdir(), "journal", "*.jsonl")))[-4:]:
        with open(p) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("at", 0) >= since:
                    out.append(e)
    return out


def _key(*parts) -> str:
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:16]


def _cut(text, n=200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


# --------------------------------------------------------------- requests
_SEQ = itertools.count()


def request(action: str, **fields) -> str:
    """Ask the daemon to act on the task engine (it owns it)."""
    rid = f"{time.time_ns():020d}-{next(_SEQ):05d}"   # sorts in order
    p = os.path.join(pdir(), "requests", rid + ".json")
    with open(p + ".tmp", "w") as f:
        json.dump({"id": rid, "action": action, "person": _pid(), **fields}, f)
    os.replace(p + ".tmp", p)
    return rid


NOTIFY_MAX = 900          # characters of one "notify" text


def _notify(hub, pid: str, text, keep_lines: bool = False) -> str:
    """A short plain text to the person through the daemon's own door
    (hub.send: quiet hours hold it for the 8am summary, the runaway guard
    applies). Background jobs on the Mac queue these with
    request("notify", text=...)."""
    if keep_lines:      # the 2-hourly status is a few short lines
        text = "\n".join(" ".join(x.split()) for x in str(text or "").splitlines() if x.strip())[:1500]
    else:
        text = " ".join(str(text or "").split())[:NOTIFY_MAX]
    if not text:
        return "dropped: empty text"
    ok = hub.send(pid, text)
    return "sent" if ok else "send failed"


def _route_notify(hub, pid: str, r: dict) -> str:
    """Background status lines (watchdog stats, hourly job lines, engine
    switches) go to Donna's supervision inbox, not the owner's phone; the
    2-hourly digest (urgent) and anything about money still text
    (supervise.route_notice)."""
    from . import supervise
    text = r.get("text")
    if r.get("source") == "digest":
        try:
            age = time.time() - int(str(r.get("id"))[:20]) / 1e9
        except ValueError:
            age = 0
        if age > 45 * 60:       # the daemon was down; the next one is due soon
            supervise.digest_dropped(r.get("id"))
            return "dropped: stale digest"
    how = supervise.route_notice(text, bool(r.get("urgent")), getattr(hub, "settings", None))
    if how == "text":
        out = _notify(hub, pid, text, keep_lines=r.get("source") in ("digest", "interrupt"))
        if r.get("source") == "digest":     # the next digest is built on the last delivered one
            (supervise.digest_delivered if out == "sent" else supervise.digest_dropped)(r.get("id"))
        return out
    if how == "interrupt":      # money: one text per kind of notice per day, never repeated
        key = "money-" + supervise._today() + "-" + re.sub(r"[\d$.,%]+", "#", str(text))[:60]
        if supervise.interrupt(key, text, request=lambda *a, **k: None):
            return _notify(hub, pid, text)
    kept = supervise.inbox(r.get("source") or supervise.notice_source(text), "notice",
                           " ".join(str(text or "").split()), person=pid)
    return "inbox" if kept else "inbox (repeat dropped)"


def consume_requests(hub) -> int:
    """Daemon side: run queued requests (start_task / reply / cancel /
    notify). Task actions wait while the daemon has no task engine;
    notify needs only hub.send."""
    d = os.path.join(pdir(), "requests")
    done = 0
    tm = getattr(hub, "tasks", None)
    for p in sorted(glob.glob(os.path.join(d, "*.json"))):
        try:
            with open(p) as f:
                r = json.load(f)
        except Exception:
            os.replace(p, p + ".bad")
            continue
        pid, act, out = r.get("person") or _pid(), r.get("action"), ""
        if tm is None and act != "notify":
            continue        # the file stays until the task engine is up
        if act == "start_task" and _budget_level() in ("reserve", "limited"):
            try:
                age = time.time() - os.path.getmtime(p)
            except OSError:
                age = 0
            if age < HELD_REQUEST_MAX_AGE:
                continue    # Donna's own tasks wait for the Claude budget; the file stays
            act, r["dropped"] = "expired", "held for the Claude budget too long"
        try:
            if act == "start_task":
                kw = dict(context=r.get("context") or "", size=r.get("size") or "small")
                if "origin" in inspect.signature(tm.start_task).parameters:
                    # A follow-up of a task the person asked for stays theirs: its result texts them.
                    kw["origin"] = "person" if r.get("origin") == "person" else "self"
                out = tm.start_task(pid, r.get("kind") or "general", r["brief"], **kw)
            elif act == "expired":
                out = "dropped: " + r["dropped"]
            elif act == "reply":
                out = tm.reply(pid, r["task_id"], r["text"])
            elif act == "cancel":
                out = tm.cancel(pid, r["task_id"])
            elif act == "notify":
                out = _route_notify(hub, pid, r)
            else:
                out = f"unknown action {act}"
        except Exception as e:
            out = f"error: {e}"
        r["result"], r["done_at"] = out, time.time()
        with open(os.path.join(d, "done.jsonl"), "a") as f:
            f.write(json.dumps(r, default=str) + "\n")
        os.remove(p)
        plog(f"daemon ran request {act} -> {out}")
        done += 1
    return done


HELD_REQUEST_MAX_AGE = 24 * 3600     # a prep task held longer than this is stale


def _budget_level() -> str:
    try:
        from . import budget
        return budget.level()
    except Exception as e:
        plog(f"budget level unavailable: {e}")
        return "normal"


# ------------------------------------------------------------------ tasks
def _tasks_db():
    p = os.path.join(data_dir(), "tasks.db")
    c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def _log_tail(task_id: str, n: int = 12) -> list:
    p = os.path.join(data_dir(), "task_logs", task_id + ".jsonl")
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 60000))
            lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    except OSError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def _last_activity(t: dict) -> float:
    last = float(t.get("updated") or 0)
    p = os.path.join(data_dir(), "task_logs", t["id"] + ".jsonl")
    try:
        last = max(last, os.path.getmtime(p))
    except OSError:
        pass
    dirs = [t.get("folder")]
    try:
        dirs += [w.get("path") for w in json.loads(t.get("worktrees") or "[]")]
    except Exception:
        pass
    for d in filter(None, dirs):
        if not os.path.isdir(d):
            continue
        try:
            r = subprocess.run(
                ["find", d, "(", "-name", ".git", "-o", "-name", "node_modules",
                 "-o", "-name", ".venv", "-o", "-name", "__pycache__", ")",
                 "-prune", "-o", "-type", "f", "-mmin", f"-{STALL_MIN}",
                 "-print", "-quit"], capture_output=True, text=True, timeout=20)
            if r.stdout.strip():
                last = max(last, time.time() - 60)
        except Exception:
            pass
    return last


def _daemon_up() -> bool:
    try:
        with open(os.path.join(data_dir(), "donna.lock")) as f:
            pid = int(re.sub(r"\D", "", f.readline()) or 0)
        os.kill(pid, 0)
        return pid > 0
    except Exception:
        return False


def _error_of(t: dict) -> str:
    err = t.get("error") or ""
    for e in reversed(_log_tail(t["id"], 30)):
        if e.get("event") in ("error", "failed", "stderr") and not err:
            err = e.get("error") or e.get("line") or e.get("text") or ""
    return _cut(err or t.get("last_update") or "no error recorded", 400)


def check_tasks(st: dict, facts: dict, now: float) -> None:
    try:
        c = _tasks_db()
        rows = [dict(r) for r in c.execute(
            "select * from tasks where person_id=? and (state in "
            "('queued','running','waiting_input','waiting_approval') or "
            "updated > ?)", (_pid(), now - 3 * 86400))]
        c.close()
    except Exception as e:
        facts["tasks"] = {"error": str(e)}
        return
    up = _daemon_up()
    actions = 0
    running, stalled, waiting, failed, finished = [], [], [], [], []
    for t in rows:
        tid, title, state = t["id"], t["title"], t["state"]
        h = st["handled"].setdefault(tid, {}) if state in (
            "running", "failed") else st["handled"].get(tid, {})
        if state in ("running", "queued"):
            quiet_min = (now - _last_activity(t)) / 60
            item = {"id": tid, "title": title, "quiet_min": int(quiet_min),
                    "last": _cut(t.get("last_update"), 160)}
            running.append(item)
            if not up or state == "queued" or quiet_min < STALL_MIN:
                continue
            stalled.append(item)
            if actions >= MAX_ACTIONS:
                continue
            if not h.get("nudged"):
                request("reply", task_id=tid, text=(
                    f"Status check from Donna's control loop: no log line or "
                    f"file change from you in {int(quiet_min)} min. If you're "
                    "blocked, say on what and take the simplest route around "
                    "it; if a command hangs, kill it and move on. Keep going "
                    "and finish the job."))
                h["nudged"] = now
                _mark_handled(tid)
                actions += 1
                journal("action", f"Nudged stalled task \"{title}\" (quiet "
                        f"{int(quiet_min)} min)", task=tid)
            elif not h.get("restarted") and quiet_min >= STALL_KILL_MIN and \
                    now - h["nudged"] >= 30 * 60:
                request("cancel", task_id=tid)
                request("start_task", kind=t.get("kind") or "general", origin=t.get("origin") or "self",
                        size=t.get("size") or "small",
                        brief=f"Continue and finish: {title}",
                        context=_followup_context(t, "stalled (no progress for "
                                                  f"{int(quiet_min)} min)"))
                h["restarted"] = now
                actions += 1
                journal("action", f"Restarted stalled task \"{title}\" as a "
                        f"fresh follow-up task (quiet {int(quiet_min)} min)",
                        task=tid)
        elif state in ("waiting_input", "waiting_approval"):
            mins = (now - float(t["updated"] or now)) / 60
            waiting.append({"id": tid, "title": title, "mins": int(mins),
                            "question": _cut(t.get("pending_question"), 300)})
        elif state == "failed":
            err = _error_of(t)
            item = {"id": tid, "title": title, "error": err,
                    "at": t["updated"]}
            failed.append(item)
            later = _superseded_by(t, rows)
            if later and not h.get("followup"):
                h["followup"] = f"superseded by {later}"
                journal("found", f"Failed task \"{title}\" was already redone "
                        f"by a later task ({later}); nothing to fix", task=tid)
                continue
            if h.get("followup") or now - float(t["updated"] or 0) > \
                    FAILED_LOOKBACK_H * 3600 or actions >= MAX_ACTIONS:
                continue
            if title.startswith("Fix failed task") or \
                    title.startswith("Continue and finish"):
                # A follow-up failed too: that's one I couldn't fix.
                if not h.get("escalated"):
                    h["escalated"] = now
                    urgent(st, f"fail-{tid}", f"Couldn't fix \"{title[:70]}\" "
                           f"after a retry: {err[:140]}")
                continue
            request("start_task", kind=t.get("kind") or "general", origin=t.get("origin") or "self",
                    size=t.get("size") or "small",
                    brief=f"Fix failed task: {title}",
                    context=_followup_context(t, f"failed: {err}"))
            h["followup"] = now
            _mark_handled(tid)
            actions += 1
            journal("action", f"Started a follow-up to fix failed task "
                    f"\"{title}\" (error: {err[:120]})", task=tid)
        elif state == "done":
            tail = _log_tail(tid, 40)
            notified = any(e.get("event") == "notified" for e in tail)
            item = {"id": tid, "title": title, "at": t["updated"],
                    "since_last_brief": float(t["updated"] or 0) >= float(
                        st.get("brief_since") or now - 16 * 3600),
                    "result": _cut(t.get("result") or t.get("last_update"), 400),
                    "unreported": not notified and any(
                        e.get("engine") == 2 for e in tail[:1] + tail)}
            finished.append(item)
    facts["tasks"] = {"daemon_up": up, "running": running, "stalled": stalled,
                      "waiting": waiting, "failed": failed,
                      "finished": finished, "checked": len(rows)}
    plog(f"tasks: {len(rows)} checked, {len(running)} running, "
         f"{len(stalled)} stalled, {len(waiting)} waiting on them, "
         f"{len(failed)} failed, {len(finished)} finished (3d)")


STOP = {"fix", "the", "and", "for", "with", "task", "failed", "a", "to", "of",
        "continue", "finish", "+"}


def _words(title: str) -> set:
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+",
                                              (title or "").lower())
            if w not in STOP and len(w) > 2}


def _superseded_by(t: dict, rows: list) -> str:
    """A later finished task that clearly redid this one (shared key words)."""
    mine = _words(t["title"])
    for o in rows:
        if o["id"] == t["id"] or o["state"] != "done" or \
                float(o["updated"] or 0) <= float(t["updated"] or 0):
            continue
        if len(mine & _words(o["title"])) >= min(2, len(mine)):
            return f"{o['id']} \"{o['title']}\""
    return ""


def _mark_handled(tid: str) -> None:
    """watch.sh skips its own stall ping for tasks the loop is handling."""
    open(os.path.join(pdir(), "handled", tid), "w").close()


def _followup_context(t: dict, why: str) -> str:
    tail = "\n".join(_cut(json.dumps(e), 300) for e in _log_tail(t["id"], 15))
    return (f"Donna's control loop started this because task {t['id']} "
            f"(\"{t['title']}\") {why}.\nIts folder: {t.get('folder')}\n"
            f"Its log: {data_dir()}/task_logs/{t['id']}.jsonl\n"
            f"Original brief:\n{_cut(t.get('brief'), 3000)}\n\n"
            f"Last log lines:\n{tail}\n\n"
            "Read the folder and log first, reuse what's already done, fix the "
            "cause, finish the job and report the result. Don't redo "
            "finished work.")


# ---------------------------------------------------- AJAP and approvals
def check_ajap(facts: dict) -> None:
    out = {}
    try:
        from ajap import people
        from ajap.db import Store
        hh = people.Household.load()
        cfg = hh.require(_pid()).config(hh.shared_config())
        store = Store.for_config(cfg)
        try:
            out["counts"] = store.counts()
            out["submitted_24h"] = store.conn.execute(
                "select count(*) from applications where submitted_at >= ?",
                (time.time() - 86400,)).fetchone()[0]
            try:
                out["review_items"] = store.conn.execute(
                    "select count(*) from review_items where "
                    "coalesce(resolved,0)=0").fetchone()[0]
            except Exception:
                pass
        finally:
            store.close()
    except Exception as e:
        out["error"] = _cut(e, 200)
    try:
        from .kb import KnowledgeBase
        k = KnowledgeBase(_pid(), data_dir())
        out["approvals"] = [_cut(a["summary"], 200) for a in
                            k.approvals("pending")]
        run = k.get("ajap_run") or {}
        out["run"] = run.get("want") or "stopped"
        k.close()
    except Exception as e:
        out["approvals_error"] = _cut(e, 200)
    facts["ajap"] = out
    plog(f"ajap: {json.dumps(out, default=str)[:300]}")


# ------------------------------------------------------------------ email
def _noise(m: dict) -> bool:
    addr = (((m.get("from") or {}).get("emailAddress") or {}).get("address")
            or "")
    return bool(NOISE.search(addr)) or "Announcements Copy" in \
        (m.get("subject") or "")


TRIAGE_SYSTEM = """You triage {name}'s new mail. {about}
For each email return a level:
  "urgent" = they should know within the hour: a professor/advisor/recruiter/
     admissions/interviewer/manager writing to them personally and waiting on
     them, a deadline or time change within 24h, money/security problems.
  "brief" = worth a line in their 8am briefing: real people, course or team
     staff with action items, application status, replies in threads they're in.
  "skip" = newsletters, promos, mass mail, automated notices.
Also say if a reply is expected from them (needs_reply true/false).
Return ONLY JSON: {{"<id>": {{"level": "...", "why": "<=12 words",
"needs_reply": false}}, ...}}"""


def _about(limit: int = 1500) -> str:
    """The owner's profile.md, cut for a system prompt ("" if none)."""
    from . import profile
    t = profile.text(_pid())
    return ("About them (their profile): " + t[:limit]) if t else ""


def triage_system() -> str:
    return TRIAGE_SYSTEM.format(name=persons.get(_pid()).name, about=_about())


def triage(items: list) -> dict:
    if not items:
        return {}
    from . import llm
    body = "\n\n".join(f"id={it['id']}\nfrom: {it['from']} <{it['addr']}>\n"
                       f"subject: {it['subject']}\nreceived: {it['at']}\n"
                       f"preview: {it['preview']}" for it in items)
    try:
        res = llm.run(body, triage_system(), model="claude-sonnet-5-5",
                      max_turns=1, timeout=180,
                      effort=llm.effort_for("triage"), job="triage")
        return _last_json_obj(res.text or "")
    except Exception as e:
        plog(f"mail triage failed: {e}")
        return {}


def check_email(st: dict, facts: dict, now: float) -> None:
    try:
        from . import _cap_msgraph as ms
        msgs = ms.Graph(_pid()).list_messages("inbox", 40)
    except Exception as e:
        facts["email"] = {"error": _cut(e, 200)}
        _source_down(st, "email", e)
        return
    first_run = not st.get("mail_baseline")
    st["mail_baseline"] = True
    fresh = []
    for m in msgs:
        if m.get("isDraft") or m["id"] in st["seen_mail"]:
            continue
        st["seen_mail"][m["id"]] = now
        try:
            age = now - dt.datetime.fromisoformat(
                m["receivedDateTime"].replace("Z", "+00:00")).timestamp()
        except Exception:
            age = 0
        if _noise(m) or age > 36 * 3600:
            continue
        frm = ((m.get("from") or {}).get("emailAddress") or {})
        fresh.append({"id": m["id"], "from": frm.get("name") or
                      frm.get("address"), "addr": frm.get("address"),
                      "subject": m.get("subject"), "at":
                      m.get("receivedDateTime"), "unread": not m.get("isRead"),
                      "preview": _cut(m.get("bodyPreview"), 300),
                      "hands_off": hands_off(frm.get("address") or "")})
    verdicts = triage(fresh)
    kept = st.setdefault("mail_triage", {})
    for it in fresh:
        v = verdicts.get(it["id"]) or {}
        level = v.get("level") or "brief"
        if level == "skip":
            continue
        it.update(level=level, why=v.get("why", ""),
                  needs_reply=bool(v.get("needs_reply")) and
                  not it["hands_off"], seen_at=now)
        kept[it["id"]] = it
        journal("found", f"Email ({level}) from {it['from']}: "
                f"{_cut(it['subject'], 90)} ({it['why']})")
        if level == "urgent" and it["unread"] and not first_run and \
                not it["hands_off"]:
            urgent(st, f"mail-{it['id']}", f"Email from {it['from']}: "
                   f"{_cut(it['subject'], 90)} ({it['why']})", soft=True)
    for k in [k for k, v in kept.items() if now - v.get("seen_at", 0) >
              3 * 86400]:
        kept.pop(k)
    important = sorted(kept.values(), key=lambda v: v.get("at") or "",
                       reverse=True)
    facts["email"] = {"new": len(fresh), "scanned": len(msgs),
                      "important": important[:12]}
    plog(f"email: scanned {len(msgs)}, {len(fresh)} new non-noise, "
         f"{len(important)} kept for the briefing")


# -------------------------------------------------------------- brightspace
def check_brightspace(st: dict, facts: dict, now: float) -> None:
    from . import capabilities as caps
    out, newlines = {}, []
    for name, args in (("brightspace_upcoming", {"days": 7}),
                       ("brightspace_announcements", {"limit": 8}),
                       ("brightspace_grades", {})):
        try:
            text = caps.call(_pid(), name, args)
        except Exception as e:
            text = f"error: {e}"
        if re.search(r"(^error|failed|not connected|signed out|sign in)",
                     text[:160], re.I):
            out[name] = _cut(text, 200)
            continue
        out[name] = text[:4000]
        for line in text.splitlines():
            line = line.strip()
            if len(line) < 8:
                continue
            k = _key(name, line)
            if k not in st["seen_bs"]:
                st["seen_bs"][k] = now
                if st.get("bs_baseline"):
                    newlines.append(f"{name.split('_')[1]}: {line}")
    st["bs_baseline"] = True
    _brightspace_health(st, now)
    for line in newlines[:20]:
        journal("found", "Brightspace new " + _cut(line, 220))
    out["new"] = newlines
    facts["brightspace"] = out
    plog(f"brightspace: {len(newlines)} new lines")


def _brightspace_health(st: dict, now: float) -> None:
    """Signed in but no courses mid-semester = a silent break (every due
    date / grade check would say "nothing"). Start one fix task a day."""
    from . import capabilities as caps
    text = caps.call(_pid(), "brightspace_courses", {})
    if not re.match(r"No (active )?courses", text.strip(), re.I):
        return
    # When it comes back, everything would look new: take a fresh baseline.
    st["bs_baseline"] = False
    k = f"bs-empty-{today(now)}"
    if k in st["reported"]:
        return
    st["reported"][k] = now
    request("start_task", kind="project", size="small",
            brief="Fix Brightspace: signed in but it returns no courses",
            context=(
                "Donna's proactive loop found Brightspace broken silently: "
                f"brightspace_courses returns {text.strip()!r} (announcements "
                "and grades are empty too) although the keepalive pings "
                "(whoami) return 200, mid-semester. Every due-date, grade and "
                "announcement check is blind until it's fixed. Code: "
                "donna/capabilities.py (h_brightspace_*) and "
                "donna/_cap_brightspace_mcp.py (the brightspace-mcp-server "
                "engine, installed under settings.brightspace_mcp_home). "
                "Find the cause (enrollment filter, semester dates, API "
                "change, session scope), fix it, test on the real courses, "
                "and ship it per CONTRIBUTING.md (worktree, ship-gate QA + "
                "review, PR, python -m donna deploy). If it needs a sign-in code from "
                "them, ask once."))
    journal("action", "Brightspace is signed in but returns no courses "
            "(due dates, grades and announcements are blind); started a "
            "fix task")


# ---------------------------------------------------------------- calendar
def check_calendar(st: dict, facts: dict, now: float) -> None:
    from . import capabilities as caps
    start = dt.datetime.combine(local_now(now).date(), dt.time())
    info = {}
    try:
        try:
            evs = caps._events(_pid(), start, start + dt.timedelta(days=3), info)
        except Exception:
            time.sleep(5)
            evs = caps._events(_pid(), start, start + dt.timedelta(days=3), info)
    except Exception as e:
        facts["calendar"] = {"error": _cut(e, 200)}
        _source_down(st, "calendar", e)
        return
    fmt = caps.fmt_events(evs) + caps._missed_note(info)    # a calendar that didn't load is named
    timed = sorted([e for e in evs if not e.get("all_day") and e.get("start")
                    and e.get("end")], key=lambda e: e["start"])
    conflicts = []
    for i, a in enumerate(timed):
        for b in timed[i + 1:]:
            if b["start"] >= a["end"]:
                break
            conflicts.append(f"{a['title']} ({a['start']:%a %-I:%M%p}) overlaps "
                             f"{b['title']} ({b['start']:%-I:%M%p})")
    dues = [f"{e['start']:%a %b %-d}: {e['title']}" for e in evs
            if re.search(r"\bdue\b", e.get("title", ""), re.I)]
    for c in conflicts:
        if f"conf-{_key(c)}" not in st["reported"]:
            journal("found", "Calendar conflict: " + c)
            st["reported"][f"conf-{_key(c)}"] = now
    facts["calendar"] = {"text": fmt, "conflicts": conflicts, "dues": dues}
    plog(f"calendar: {len(evs)} events next 72h, {len(conflicts)} conflicts")


# ---------------------------------------------------------------- reminders
def check_reminders(st: dict, facts: dict, now: float) -> None:
    from . import capabilities as caps
    text = caps.call(_pid(), "list_reminders", {})
    stale, keep = [], []
    for line in text.splitlines():
        m = re.match(r"(r\d+): (.*)", line.strip())
        if not m:
            continue
        ref, body = m.groups()
        if WATCHER_REMINDER.match(body) and "overdue" in body and \
                re.search(r"due (yesterday|\w{3} \d+)", body):
            stale.append((ref, body))
        else:
            keep.append(f"{ref}: {_cut(body, 200)}")
    cleared = 0
    for ref, body in stale:
        try:
            caps.call(_pid(), "complete_reminder", {"ref": ref})
            cleared += 1
        except Exception:
            pass
    if cleared:
        journal("action", f"Cleared {cleared} stale watcher reminders "
                "(old Task watch / Mac health pings already delivered)")
    facts["reminders"] = keep[:25]
    plog(f"reminders: {len(keep)} open, {cleared} stale cleared")


# ------------------------------------------------- local projects & plans
def _read(p, n=4000) -> str:
    try:
        with open(os.path.expanduser(p), errors="replace") as f:
            return f.read(n)
    except OSError:
        return ""


def check_local(st: dict, facts: dict, now: float) -> None:
    ld = local_now(now).date()
    facts["midterms"] = [
        {"what": w, "date": d, "days": (dt.date.fromisoformat(d) - ld).days}
        for w, d in exams() if dt.date.fromisoformat(d) >= ld]
    facts["training"] = training(ld)
    facts["projects"] = projects_status()
    facts["jobs"] = launchd_jobs(st)


TRAINING_PLAN = ""        # tests; else settings.training_plan


def training(ld) -> list:
    """Training-plan sessions today and tomorrow, from a plan.json (a list
    of {"title", "start", "end", "pool"?, "milestone"?}, or {"sessions":
    [...]}) named by settings.training_plan. [] when none is set."""
    path = TRAINING_PLAN or str(getattr(_settings(), "training_plan", "")
                                or "")
    if not path:
        return []
    try:
        with open(os.path.expanduser(path)) as f:
            plan = json.load(f)
    except Exception as e:
        return [f"plan unavailable: {_cut(e, 100)}"]
    if isinstance(plan, dict):
        plan = plan.get("sessions") or []
    days = {ld.isoformat(), (ld + dt.timedelta(days=1)).isoformat()}
    out = []
    for s in plan:
        if s.get("start", "")[:10] in days:
            where = f" @ {s['pool']}" if s.get("pool") else ""
            out.append(f"{s['start'][:10]} {s['start'][11:16]}-"
                       f"{s.get('end', '')[11:16]} {s['title']}{where}"
                       + (f" ({s['milestone']})" if s.get("milestone") else ""))
    return out


def _gh_issue(repo: str, search: str) -> str:
    try:
        r = subprocess.run(["gh", "issue", "list", "-R", repo, "--state", "all",
                            "--search", search, "--json",
                            "number,state,title,updatedAt", "--limit", "3"],
                           capture_output=True, text=True, timeout=30)
        items = json.loads(r.stdout or "[]")
        return "; ".join(f"#{i['number']} {i['state']}: {i['title']}"
                         for i in items) or "no issue filed"
    except Exception as e:
        return f"unknown ({_cut(e, 60)})"


def _task_row(tid: str) -> dict:
    try:
        c = _tasks_db()
        r = c.execute("select id,state,title,updated,last_update,result "
                      "from tasks where id=?", (tid,)).fetchone()
        c.close()
        return dict(r) if r else {}
    except Exception:
        return {}


def _tail(path: str, n: int = 6) -> list:
    try:
        with open(path, errors="replace") as f:
            return [ln.rstrip() for ln in f.readlines()[-n:] if ln.strip()]
    except OSError:
        return []


def projects_status() -> dict:
    """Open items the owner is sitting on, re-read every tick, from
    settings.proactive_watch: [{"name", "path", "note"?, "task"?,
    "github"?: {"repo", "search"}}]. For a folder: its STATUS/REPORT file
    head and the newest log's last lines; for a file: its last lines; a
    task id adds that task's state; github adds matching issues."""
    out = {}
    for w in getattr(_settings(), "proactive_watch", None) or []:
        if not isinstance(w, dict) or not w.get("name"):
            continue
        item = {}
        if w.get("note"):
            item["note"] = _cut(w["note"], 300)
        path = os.path.expanduser(str(w.get("path") or ""))
        if path and os.path.isdir(path):
            for name in ("STATUS.md", "STATUS", "REPORT.md", "PLAN.md"):
                head = _read(os.path.join(path, name), 1500)
                if head:
                    item[name] = head
                    break
            logs = sorted(glob.glob(os.path.join(path, "logs", "*")) +
                          glob.glob(os.path.join(path, "*.log")),
                          key=lambda p: os.path.getmtime(p))
            if logs:
                item["latest_log"] = os.path.basename(logs[-1])
                item["log_tail"] = _tail(logs[-1])
        elif path and os.path.isfile(path):
            item["tail"] = _tail(path, 10)
        elif path:
            item["missing"] = path
        if w.get("task"):
            t = _task_row(str(w["task"]))
            item["task"] = (f"{t.get('state')}: "
                            f"{_cut(t.get('last_update'), 120)}") if t else \
                "unknown task"
        gh = w.get("github") or {}
        if gh.get("repo"):
            item["github"] = _gh_issue(gh["repo"], gh.get("search") or "")
        out[str(w["name"])] = item
    return out


def launchd_jobs(st: dict) -> dict:
    """Donna's own scheduled jobs: last exit status; kick a failed one once."""
    try:
        r = subprocess.run(["launchctl", "list"], capture_output=True,
                           text=True, timeout=10)
    except Exception as e:
        return {"error": str(e)}
    bad = {}
    try:
        from . import launchagents
        pfx = launchagents.prefix() + "."
    except Exception:
        pfx = "com.donna."
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or not parts[2].startswith(pfx):
            continue
        pid, status, label = parts
        if label.startswith(pfx + "proactive"):
            continue
        if pid == "-" and status not in ("0", "-"):
            bad[label] = status
            k = f"kick-{label}-{today()}"
            if k not in st["reported"]:
                st["reported"][k] = time.time()
                subprocess.run(["launchctl", "kickstart",
                                f"gui/{os.getuid()}/{label}"],
                               capture_output=True)
                journal("action", f"Scheduled job {label} last exited with "
                        f"status {status}; restarted it")
    return {"failed": bad}


# ------------------------------------------------------------ urgency gate
def urgent(st: dict, key: str, text: str, soft: bool = False) -> None:
    """Text the owner now (via a reminder due now) unless already said, over
    today's cap, or the briefing is about to go out (then it leads it)."""
    if key in st["urgent"]:
        return
    st["urgent"][key] = time.time()
    # Only Donna's 2-hourly status texts the owner; these go in its "needs
    # you" list (supervise.compose) instead of a text of their own.
    from . import supervise
    if supervise.mode() != "live":
        supervise.inbox("proactive", "needs", text, key=key)
        journal("urgent", text + " (in the next 2-hourly status)", key=key)
        return
    lt = local_now()
    day = lt.strftime("%Y-%m-%d")
    sent_today = [v for k, v in st["urgent"].items()
                  if isinstance(v, (int, float)) and
                  local_now(v).strftime("%Y-%m-%d") == day]
    briefing_soon = st.get("briefed_day") != day and lt.hour < 9
    if briefing_soon or len(sent_today) > MAX_URGENT_PER_DAY or \
            (soft and _quiet(lt)):
        journal("urgent", text + " (held for the briefing)", key=key)
        return
    try:
        from . import capabilities as caps
        due = (dt.datetime.now() + dt.timedelta(minutes=1)).strftime(
            "%Y-%m-%d %H:%M")
        caps.call(_pid(), "add_reminder", {"text": "Donna loop: " + text,
                                        "due": due})
        journal("urgent", text + " (texted)", key=key)
    except Exception as e:
        journal("problem", f"couldn't text urgent item: {e}; {text}")


def _quiet(lt) -> bool:
    return lt.hour < 8 or lt.hour >= 23


def _source_down(st, name, err) -> None:
    k = f"down-{name}-{today()}"
    if k not in st["reported"]:
        st["reported"][k] = time.time()
        journal("problem", f"{name} check failed: {_cut(err, 160)}")


def check_deadlines(st: dict, facts: dict, now: float) -> None:
    """Deadlines within 24h -> urgent (once each)."""
    lt = local_now(now)
    soon = []
    for line in (facts.get("calendar") or {}).get("dues", []):
        try:
            d = dt.datetime.strptime(f"{line[:10].strip()} {lt.year}",
                                     "%a %b %d %Y").date()
        except ValueError:
            continue
        if 0 <= (d - lt.date()).days <= 1:
            soon.append(line)
    bs = (facts.get("brightspace") or {}).get("brightspace_upcoming", "")
    for line in bs.splitlines():
        if re.search(r"\b(today|tomorrow|in \d+ ?h)", line, re.I):
            soon.append("Brightspace: " + line.strip())
    facts["due_24h"] = soon
    for s in soon:
        urgent(st, f"due-{_key(s)}", "Due within 24h: " + _cut(s, 140))


# ---------------------------------------------------------- anticipation
ANTICIPATE_SYSTEM = """You are Donna, {name}'s chief of staff (think Donna Paulsen
from Suits). {about}
You work BEFORE they ask. Your job this run: look at what's coming and
prepare what they'll need, so the 8am briefing can say "already handled".

Hard rules:
- Never send anything to anyone. Emails: email_draft only (creates a draft
  they review). Never call send_email_draft. No LinkedIn messages.
- Never touch hands-off threads (marked hands_off in the facts).
- Don't invent facts: weather, places, hours only from the tools.
- Don't redo prep that already exists (listed below); improve it only if
  something changed.
- Keep each prep file short and useful: markdown, one page or two.
- Save files ONLY in the working directory given.

Finish with ONE line of JSON and nothing after it:
{{"prepared": [{{"what": "...", "path": "...", "why": "..."}}],
 "drafts": [{{"to": "...", "subject": "...", "why": "..."}}],
 "notes": ["anything they must know"]}}"""


def anticipate_system() -> str:
    return ANTICIPATE_SYSTEM.format(name=persons.get(_pid()).name,
                                    about=_about(3000))


def _where() -> str:
    """" (<home place>)" for prompts, or ""."""
    home = getattr(_settings(), "home_location", None) or {}
    name = home.get("name") if isinstance(home, dict) else ""
    return f" ({name})" if name else ""


def _known_context() -> str:
    """Exams and watched projects from the settings, for the prompts."""
    parts = []
    ex = exams()
    if ex:
        parts.append("Exams: " + ", ".join(f"{w} {d}" for w, d in ex) + ".")
    watch = [w for w in getattr(_settings(), "proactive_watch", None) or []
             if isinstance(w, dict) and w.get("name")]
    if watch:
        parts.append("Watched projects (see facts.projects): " + "; ".join(
            f"{w['name']}" + (f" ({_cut(w['note'], 160)})" if w.get("note")
                              else "")
            + (f" at {w['path']}" if w.get("path") else "")
            for w in watch) + ".")
    return " ".join(parts)


def anticipate_due(st: dict, facts: dict, now: float) -> str:
    last = float(st.get("last_anticipate") or 0)
    imp_new = [m for m in (facts.get("email") or {}).get("important", [])
               if m.get("needs_reply") and m.get("seen_at", 0) > last]
    if imp_new and now - last > 45 * 60:
        return "new important email"
    lt = local_now(now)
    if lt.hour == 7 and lt.minute < 40 and \
            st.get("prebrief_day") != lt.strftime("%Y-%m-%d"):
        return "pre-briefing"
    if now - last >= ANTICIPATE_EVERY_H * 3600:
        return "scheduled"
    return ""


def anticipate(st: dict, facts: dict, now: float, reason: str,
               dry: bool = False) -> dict:
    from . import capabilities as caps
    from . import llm
    day = today(now)
    folder = prep_dir(day)
    existing = sorted(glob.glob(os.path.join(workspace(), "proactive", "prep",
                                             "*", "*")))[-30:]
    lt = local_now(now)
    prompt = (
        f"Now: {lt:%A %B %-d %Y, %-I:%M %p}{_where()}. Reason for "
        f"this run: {reason}.\nWorking directory for prep files: {folder}\n\n"
        "Read Donna's memory notes first (facts there beat web results): "
        f"{notes_dir()}/people.md, schedule.md, school.md, projects.md.\n"
        "Known context: " + (_known_context() or "nothing extra.") +
        " Existing study material and project files are in their "
        f"workspace ({workspace()}): build on them, don't redo them.\n\n"
        "Today's briefing (Donna's own words; deliver anything it promised "
        "under MY CALL / HANDLED that isn't done yet, first):\n" +
        (_read(brief_path(day, "txt"), 3000) or "not built yet") + "\n\n" +
        f"Existing prep files (don't duplicate):\n" +
        ("\n".join(existing) or "none") +
        "\n\nFacts from this cycle's checks:\n" +
        json.dumps(_facts_for_prompt(facts), default=str)[:14000] +
        "\n\nDo, in priority order, what's worth doing now (skip what's "
        "already done):\n"
        "1. Important emails needing a reply (not hands-off): read them and "
        "create reply drafts with email_draft (reply_to_id).\n"
        "2. Events in the next 36h needing prep (calls, meetings, intros): a "
        "one-page prep file (who, why, 3 questions, 30s pitch, what to ask "
        "for). Use web_search for people/companies.\n"
        "3. Exams in the next 7 days: a focused 1-2 page review plan per "
        "exam if none is in the prep folders yet: topics likely on the exam "
        "(Brightspace syllabus/announcements), which existing study material "
        "covers each, a day-by-day plan to the exam, 5 practice "
        "questions with answers. Existing cheat sheets don't count as done; "
        "the plan is the deliverable.\n"
        "4. Deadlines in 48h: a checklist of what's left and the submit link.\n"
        "Do up to 3 of these fully this run (write the files / drafts); "
        "don't just list them as not done. Be concise.")
    if dry:
        return {"prompt": prompt[:3000]}
    from claude_agent_sdk import create_sdk_mcp_server
    safe = [n for n in caps.TOOLS if n not in caps.GATED and n not in (
        "delete_event", "update_event", "create_event", "add_reminder",
        "complete_reminder", "snooze_reminder", "ack_reminder", "set_location",
        "set_reminder_important", "package_yourself")]
    server = create_sdk_mcp_server("donna", tools=caps.tools(
        _pid(), approve=lambda *a: False, only=safe))
    res = llm.run(prompt, anticipate_system(), model="claude-sonnet-5-5",
                  mcp_servers={"donna": server},
                  builtin_tools=["Read", "Write", "Edit", "Glob", "Grep"],
                  cwd=folder, max_turns=60, timeout=1200,
                  add_dirs=[workspace(), notes_dir()],
                  effort=llm.effort_for("anticipate"))
    st["last_anticipate"] = now
    st["anticipated_day"] = day
    if reason == "pre-briefing":
        st["prebrief_day"] = day
    out = _last_json(getattr(res, "text", "") or "")
    if getattr(res, "error", None):
        journal("problem", f"anticipation run: {res.error}")
    for p in out.get("prepared", []):
        journal("prepared", f"{p.get('what')} ({p.get('why', '')})",
                path=p.get("path"))
    for d in out.get("drafts", []):
        journal("prepared", f"Draft reply to {d.get('to')}: "
                f"{d.get('subject')} ({d.get('why', '')})")
    for n in out.get("notes", []):
        journal("found", "Note: " + _cut(n, 240))
    plog(f"anticipation ({reason}): {len(out.get('prepared', []))} files, "
         f"{len(out.get('drafts', []))} drafts, "
         f"{getattr(res, 'turns', 0)} turns, "
         f"~${getattr(res, 'cost_usd', 0) or 0:.2f} (plan, not billed)")
    return out


def _last_json(text: str) -> dict:
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip().strip("`")
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                pass
    m = re.search(r"\{.*\}\s*$", text or "", re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except ValueError:
            pass
    return {}


def _facts_for_prompt(facts: dict) -> dict:
    """Most important first (the prompt is cut at a size limit); finished
    tasks trimmed to the new or unreported ones."""
    order = ["due_24h", "calendar", "training", "email", "midterms",
             "projects", "reminders", "brightspace", "tasks", "ajap", "jobs",
             "errors"]
    f = {k: facts[k] for k in order if k in facts}
    f.update({k: v for k, v in facts.items() if k not in f and k != "at"})
    t = dict(f.get("tasks") or {})
    if "finished" in t:
        t["finished"] = [x for x in t["finished"] if x.get("since_last_brief")
                         or x.get("unreported")]
    f["tasks"] = t
    bs = dict(f.get("brightspace") or {})
    for k in list(bs):
        if isinstance(bs[k], str):
            bs[k] = bs[k][:1500]
    f["brightspace"] = bs
    return f


# ------------------------------------------------------------------ tick
def _lock(name: str, wait: float = 0):
    """An exclusive flock; None if still held by another run after `wait`
    seconds. State is read-modify-written, so runs never overlap."""
    fd = open(os.path.join(pdir(), name + ".lock"), "w")
    deadline = time.time() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() >= deadline:
                fd.close()
                return None
            time.sleep(5)
    fd.write(str(os.getpid()))
    fd.flush()
    return fd


def _locked(name: str) -> bool:
    """Another process holds the lock (a tick / brief is running)."""
    fd = _lock(name)
    if fd is None:
        return True
    fd.close()
    return False


# ------------------------------------------------------- applying shares
APPLY_EVERY = 20 * 3600     # one apply sweep a day at most


def _request_result(rid: str) -> str:
    try:
        with open(os.path.join(pdir(), "requests", "done.jsonl")) as f:
            for line in f:
                if rid in line:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("id") == rid:
                        return str(r.get("result") or "")
    except OSError:
        pass
    return ""


def check_apply(st: dict, facts: dict, now: float) -> None:
    """Shares queued by file_instagram_find (insights.queue_apply): once a
    day, hand up to APPLY_BATCH of them to one task that tests and builds
    them. A batch whose request was dropped (budget hold) goes back."""
    from . import insights

    back = []

    def settle(rows):
        """A sent row whose request ran is "started"; one the daemon
        dropped (budget hold) or failed to start goes back to pending."""
        for r in rows:
            if r.get("status") != "sent" or not r.get("request"):
                continue
            res = _request_result(r["request"])
            if not res:
                continue
            if res.startswith(("dropped", "error")):
                r["status"] = "pending"
                r.pop("request", None)
                back.append(r)
            else:
                r.update(status="started", result=res[:200])

    rows = insights.update_apply(settle)
    if back:
        st["last_apply"] = 0       # that batch never ran: no day's wait
    pending = [r for r in rows if r.get("status") == "pending"]
    facts["apply_queue"] = len(pending)
    if not pending or now - float(st.get("last_apply") or 0) < APPLY_EVERY:
        return
    if _budget_level() in ("reserve", "limited"):
        return
    batch = pending[:insights.APPLY_BATCH]
    rid = request("start_task", kind="project", size="large",
                  brief=insights.apply_brief(batch))
    st["last_apply"] = now         # before marking: a crash can't resend daily
    keys = {(r.get("url"), r.get("summary")) for r in batch}

    def sent(rows):
        for r in rows:
            if r.get("status") == "pending" and \
                    (r.get("url"), r.get("summary")) in keys:
                r.update(status="sent", request=rid, sent_at=now)

    insights.update_apply(sent)
    journal("action", f"Started a task to test and apply {len(batch)} "
            "shared Instagram find(s)", request=rid)


CHECKS = (("tasks", check_tasks), ("ajap", lambda st, f, n: check_ajap(f)),
          ("email", check_email), ("brightspace", check_brightspace),
          ("calendar", check_calendar), ("reminders", check_reminders),
          ("local", check_local), ("deadlines", check_deadlines),
          ("apply", check_apply))


def gather(st: dict, now: float) -> dict:
    facts = {"at": now}
    for name, fn in CHECKS:
        try:
            fn(st, facts, now)
        except Exception as e:
            facts.setdefault("errors", {})[name] = _cut(e, 200)
            plog(f"check {name} failed: {e}\n{traceback.format_exc()[-800:]}")
    with open(os.path.join(pdir(), "snapshot.json"), "w") as f:
        json.dump(facts, f, indent=1, default=str)
    return facts


def tick(anticipate_ok: bool = True) -> int:
    lk = _lock("tick")
    if lk is None:
        plog("tick skipped: previous tick still running")
        return 0
    now = time.time()
    st = load_state()
    plog("tick start")
    facts = gather(st, now)
    st.setdefault("started_at", now)
    st["ticks"] = int(st.get("ticks") or 0) + 1
    st.setdefault("ticks_since_brief", 0)
    st["ticks_since_brief"] += 1
    save_state(st)
    reason = anticipate_due(st, facts, now) if anticipate_ok else ""
    if reason:
        try:
            anticipate(st, facts, now, reason)
        except Exception as e:
            journal("problem", f"anticipation failed: {_cut(e, 200)}")
            st["last_anticipate"] = now
        save_state(st)
    lt = local_now(now)
    if (lt.hour, lt.minute) >= (BRIEF_HOUR, BRIEF_MIN) and lt.hour < 12 and \
            not os.path.exists(brief_path(today(now), "txt")):
        brief(holding_tick=True)
    plog("tick done")
    return 0


# ---------------------------------------------------------------- briefing
BRIEF_SYSTEM = """You are Donna ({name}'s Donna Paulsen, from Suits). Write
{name}'s 8:00 AM briefing. You are an employee in a cut-throat firm proving
your worth to a demanding boss: lead with results, concrete numbers, what you
handled before they asked. Confident, sharp, dry wit allowed, zero fluff.
{about}

Output EXACTLY one JSON object: {{"text": "...", "detail_md": "..."}}

"text" = the SMS. Plain text only: no markdown, no bullets symbols like * or #,
no emojis. Short lines. Max ~1100 characters. Structure (skip empty parts):
  a one-line opener that states the overnight headline with numbers
  NEEDS YOU: items ordered by urgency (deadline/time first)
  TODAY: every event on today's calendar with times (facts.calendar), plus
         today's training session if any, plus weather in one line
  DUE: next 72h deadlines and exam countdown
  HANDLED: what you already did/prepared (drafts waiting in their mailbox,
           prep files, tasks fixed/restarted) with numbers. Only claim what
           the journal shows as [action] or [prepared]; never invent work.
  MY CALL: one or two proactive recommendations, specific and actionable.
           For no-risk prep work, don't ask permission: say what you'll do
           and when ("Doing X tonight unless you say stop").
  end with "Full detail in the PDF."
Match {name}'s texting style. Don't mention file paths or localhost. Never
offer to write, draft or send anything in a hands-off thread (they handle
those themselves); reminding them is fine. Never invent facts: only use
what's in the facts given; if a source was down, say so in three words.

"detail_md" = the full briefing in markdown for a PDF: sections Overnight
work (every check, action and result with numbers), Needs you, Today,
Deadlines & exams, Email, Brightspace, Tasks, AJAP, Training, Projects,
Prepared for you (with file names), Recommendations, Loop health (sources
up/down)."""


def brief_system() -> str:
    return BRIEF_SYSTEM.format(name=persons.get(_pid()).name,
                               about=_about(2000))


def _resolved(e: dict, facts: dict) -> bool:
    """A "<source> check failed" problem whose source works now."""
    m = re.match(r"(\w+) check failed", e.get("text", ""))
    return bool(e.get("kind") == "problem" and m and
                isinstance(facts.get(m.group(1)), dict) and
                "error" not in facts[m.group(1)])


def brief_path(day: str, ext: str) -> str:
    return os.path.join(pdir(), "briefings", f"{day}.{ext}")


def brief(dry: bool = False, now: float = None,
          holding_tick: bool = False) -> dict:
    """Build today's briefing (text + PDF). dry: build under a -dry name."""
    lk = _lock("brief")
    if lk is None:
        return {"error": "brief already building"}
    tl = None if holding_tick else _lock("tick", wait=15 * 60)
    now = time.time() if now is None else now
    st = load_state()
    day = today(now)
    facts = gather(st, now)
    save_state(st)
    since = float(st.get("brief_since") or now - 24 * 3600)
    events = [e for e in journal_since(since) if not _resolved(e, facts)]
    weather = ""
    try:
        from . import capabilities as caps
        weather = caps.call(_pid(), "get_weather", {"days": 1})[:1500]
    except Exception as e:
        weather = f"weather unavailable: {e}"
    held = []
    try:
        from . import quiet
        from .kb import KnowledgeBase
        k = KnowledgeBase(_pid(), data_dir())
        held = quiet.describe(quiet.queued(k), _settings()).splitlines()
        k.close()
    except Exception:
        pass
    prepared = sorted(glob.glob(os.path.join(prep_dir(day), "*")))
    stats = {
        "loop_ticks_since_last_brief": st.get("ticks_since_brief", 0),
        "actions": sum(e["kind"] == "action" for e in events),
        "prepared": sum(e["kind"] == "prepared" for e in events),
        "found": sum(e["kind"] == "found" for e in events),
        "urgent": sum(e["kind"] == "urgent" for e in events),
        "problems": sum(e["kind"] == "problem" for e in events),
    }
    lt = local_now(now)
    from . import blocklist     # names the owner never wants mentioned (config)
    rx = blocklist.pattern(PID, _settings())
    events = blocklist.drop(events, rx)
    held = blocklist.drop(held, rx)
    facts = blocklist.drop(facts, rx)
    prompt = (f"Today: {lt:%A %B %-d %Y}. Briefing goes out at 8:00 AM.\n"
              "Fixed items, deadlines and exams: only what facts.calendar, "
              "facts.midterms and facts.due_24h say (nothing else is known).\n\n"
              + (("Known context: " + _known_context() + "\n\n")
                 if _known_context() else "\n") +
              f"The control loop has been running since "
              f"{local_now(float(st.get('started_at') or now)):%a %-I:%M%p}"
              ".\n"
              "Open items in watched projects (facts.projects) that wait "
              "on them go under NEEDS YOU unless already answered.\n"
              "Tasks with since_last_brief=true are overnight results: report "
              "them with their numbers.\n"
              f"Loop stats since last briefing: {json.dumps(stats)}\n\n"
              "Journal (what the loop found/did/prepared overnight):\n" +
              "\n".join(f"- [{e['kind']}] {e['text']}" for e in events[-80:]) +
              f"\n\nPrep files ready today: {[os.path.basename(p) for p in prepared]}"
              f"\n\nHeld overnight texts (fold in if still relevant):\n" +
              ("\n".join(held) or "none") +
              f"\n\nWeather (live):\n{weather}\n\n"
              "Facts from the checks just now:\n" +
              json.dumps(_facts_for_prompt(facts), default=str)[:16000])
    out = _compose(prompt)
    text = clean_sms(out.get("text") or fallback_text(facts, stats, events))
    md = out.get("detail_md") or _fallback_md(facts, events)
    text, md = blocklist.scrub(text, rx), blocklist.scrub(md, rx)
    md = f"# Donna's briefing, {lt:%A %B %-d}\n\n" + re.sub(
        r"^# .*\n", "", md, count=1)
    suffix = "-dry" if dry else ""
    with open(brief_path(day + suffix, "txt"), "w") as f:
        f.write(text)
    with open(brief_path(day + suffix, "md"), "w") as f:
        f.write(md)
    pdf = ""
    try:
        from .tools import write_pdf
        pdf = write_pdf(workspace(), f"Donna briefing {day}{suffix}", md)
    except Exception as e:
        plog(f"briefing PDF failed: {e}")
    meta = {"day": day, "text": text, "pdf": pdf, "stats": stats,
            "built_at": now, "dry": dry, "composed": bool(out.get("text"))}
    with open(brief_path(day + suffix, "json"), "w") as f:
        json.dump(meta, f, indent=1)
    plog(f"briefing built{' (dry run)' if dry else ''}: {len(text)} chars, "
         f"pdf={pdf}")
    return meta


def _compose(prompt: str) -> dict:
    try:
        from . import llm
        import asyncio
        res = asyncio.run(llm.run_async(prompt, brief_system(),
                                        model="claude-opus-5-5", max_turns=2,
                                        timeout=300,
                                        effort=llm.effort_for("briefing")))
        if res.error:
            plog(f"briefing compose error: {res.error}")
        plog(f"briefing composed: ~${res.cost_usd or 0:.2f} (plan, not billed)")
        return _last_json_obj(res.text or "")
    except Exception as e:
        plog(f"briefing compose failed: {e}")
        return {}


def _last_json_obj(text: str) -> dict:
    s, e = text.find("{"), text.rfind("}")
    if s < 0 or e <= s:
        return {}
    try:
        return json.loads(text[s:e + 1])
    except ValueError:
        return {}


EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️]")


def clean_sms(text: str) -> str:
    text = EMOJI.sub("", text)
    text = re.sub(r"^\s*#+\s*", "", text, flags=re.M)
    text = re.sub(r"\*\*?([^*]+)\*\*?", r"\1", text)
    text = re.sub(r"^\s*[*•]\s+", "- ", text, flags=re.M)
    return text.strip()


def fallback_text(facts: dict, stats: dict, events: list) -> str:
    t = facts.get("tasks") or {}
    lines = [f"Morning. Loop ran {stats['loop_ticks_since_last_brief']} checks "
             f"overnight: {stats['actions']} fixes, {stats['prepared']} things "
             "prepped."]
    need = [f"- {w['title']} is waiting on you" for w in t.get("waiting", [])]
    need += [f"- due: {d}" for d in facts.get("due_24h", [])]
    if need:
        lines += ["NEEDS YOU:"] + need[:6]
    cal = (facts.get("calendar") or {}).get("text", "")
    if cal:
        lines += ["TODAY:", cal[:500]]
    lines.append("Full detail in the PDF.")
    return "\n".join(lines)


def _fallback_md(facts: dict, events: list) -> str:
    return ("## Journal\n\n" + "\n".join(f"- [{e['kind']}] {e['text']}"
                                        for e in events) +
            "\n\n## Facts\n\n```\n" + json.dumps(facts, indent=1,
                                                 default=str)[:20000] + "\n```")


def prepared_brief(now: float = None, wait: float = 0) -> dict | None:
    """Daemon side: today's prepared briefing, if built and not sent.
    wait: seconds to wait for a build in progress."""
    day = today(now)
    p = brief_path(day, "json")
    deadline = time.time() + wait
    while not os.path.exists(p) and time.time() < deadline:
        if not _locked("brief"):
            break
        time.sleep(10)
    try:
        with open(p) as f:
            meta = json.load(f)
    except Exception:
        return None
    if meta.get("sent_at") or meta.get("dry"):
        return None
    return meta


def mark_brief_sent(meta: dict) -> None:
    meta["sent_at"] = time.time()
    with open(brief_path(meta["day"], "json"), "w") as f:
        json.dump(meta, f, indent=1)
    st = load_state()
    st["brief_since"] = meta.get("built_at") or time.time()
    st["briefed_day"] = meta["day"]
    st["ticks_since_brief"] = 0
    save_state(st)
    plog(f"briefing {meta['day']} sent")


# -------------------------------------------------------------------- CLI
def install(repo: str = None, load: bool = True) -> list:
    """The two proactive launch agents (tick every 20 min, the 7:40 brief),
    from launchd/*.plist.template (launchagents.py)."""
    from . import launchagents
    return launchagents.install(names=["proactive", "proactive-brief"],
                                load=load)


def main(argv: list) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cmd = argv[0] if argv else "status"
    if cmd == "tick":
        return tick(anticipate_ok="--no-anticipate" not in argv)
    if cmd == "brief":
        meta = brief(dry="--dry-run" in argv)
        print(meta.get("text") or meta)
        print("\nPDF:", meta.get("pdf"))
        return 0
    if cmd == "anticipate":
        if _lock("tick", wait=15 * 60) is None:
            print("a tick is still running; try again later")
            return 1
        st = load_state()
        now = time.time()
        facts = gather(st, now)
        out = anticipate(st, facts, now, "manual", dry="--dry-run" in argv)
        save_state(st)
        print(json.dumps(out, indent=1)[:4000])
        return 0
    if cmd == "install":
        for p in install(load="--no-load" not in argv):
            print("installed", p)
        return 0
    if cmd == "status":
        st = load_state()
        print(f"log: {os.path.join(pdir(), 'proactive.log')}")
        print(f"ticks: {st.get('ticks', 0)}, last anticipation: "
              f"{st.get('last_anticipate')}, briefed: {st.get('briefed_day')}")
        print(_read(os.path.join(pdir(), "proactive.log"), 10 ** 7)
              .splitlines()[-15:] and "\n".join(
                  _read(os.path.join(pdir(), "proactive.log"), 10 ** 7)
                  .splitlines()[-15:]))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
