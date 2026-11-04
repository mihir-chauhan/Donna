"""Donna supervises her own agents; only Donna texts the owner, once every 2 hours.

Background agents, watchdogs and task engines produce a steady stream of
status lines. Texted one by one they are noise (and sometimes contradict
each other), so they never reach the owner's phone directly: Donna reads
them herself and sends one short combined status every other hour.

Four parts:

  * The INBOX (<data>/supervision/inbox.jsonl): every background message
    lands here instead of the owner's phone: task progress / results /
    failures / questions, background watchdog stats, engine switches,
    task-watch and Mac-health check-ins, Instagram / Brightspace sign-in
    nags. Repeats within 6 hours are kept once. kind "needs" = an item only
    the owner can act on (it goes in the digest's NEEDS <OWNER> list).
    `route()` / `route_notice()` are the policy (settings.task_updates):
      quiet  (default) only the results of tasks the owner asked for still
             text; everything else -> inbox.
      silent those results go to the inbox too.
      live   the old behaviour: everything texts.
    Immediate texts besides that: `interrupt()` (money / security risk, prod
    down, a decision with a deadline), once per key, never repeated.
  * The SUPERVISOR (`python -m donna supervise tick`, launchd
    com.donna.supervisor every 20 min): checks every running Donna task,
    compares with its previous run, clears an engine pin that outlived its
    window and wakes tasks parked on a usage limit past its reset. One
    timestamped entry per run in supervision/supervisor.jsonl.
  * The PROMPT AUDIT (supervision/prompts.jsonl): every prompt Donna gave an
    agent (task briefs, replies, resumes), copied from the task logs.
  * The DIGEST (`python -m donna digest send`, launchd com.donna.status-digest
    at 8, 10, ... 22): one plain-text status, at most 10 lines: Running /
    Finished / Other, each with a state tag (CONFIRMED + evidence and time,
    IN PROGRESS + task id and start, NOT STARTED, BLOCKED + what the owner
    must do), one sentence and the key number; NEEDS <OWNER> numbered;
    CHANGED since the last digest. No LLM (never invents); CONFIRMED only
    with the supervisor's own evidence. Names the owner never wants to hear
    about (settings.never_mention, blocklist.py) are filtered out.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
import time

from . import settings as settingsmod

LABEL = "com.donna.status-digest"
SUP_LABEL = "com.donna.supervisor"
SUP_EVERY = 20 * 60
DIGEST_HOURS = (8, 10, 12, 14, 16, 18, 20, 22)
MAX_LINES = 10
MAX_WORDS = 120

# A Mac-side notice about real money at risk (API spend caps, billing) is an
# interrupt; "$0.00 spent", "spent 40 min" or a plan-limit switch are not.
MONEY_RX = re.compile(r"\bAPI spend (?:hit|is at|reached)|\bspend hit\b|\bbilling (?:error|failed)"
                      r"|\bcharged \$|credit balance|payment (?:failed|declined|required)"
                      r"|\bcard (?:declined|charged)", re.I)
_ZW = re.compile("[​-‏⁠﻿­]")
# Look-alike letters (Cyrillic / Greek) folded to Latin before the name filter.
_FOLD = str.maketrans("аеорсухіјкмнтвАЕОРСУХІЈКМНТВαορτυκνΑΟΡΤΥΚΝ",
                      "aeopcyxijkmhtbAEOPCYXIJKMHTBaoptukvAOPTYKN")
# Reminders that background jobs (not the owner) create "due now" to text
# them: the daemon routes these to the inbox instead (daemon.reminders_tick).
BACKGROUND_REMINDER = re.compile(
    r"^\s*(?:Task watch:|Mac health:|Donna loop:|Claude Code nightly digest:"
    r"|Heads up: (?:the daily|Donna's nightly|my Instagram|I haven't been able))", re.I)
ACTIVE = ("queued", "running", "waiting_input", "waiting_approval")
DEDUPE_SECS = 6 * 3600


# ------------------------------------------------------------------ owner
def _pid() -> str:
    """The owner's person id (people.json)."""
    try:
        from . import persons
        return persons.owner()
    except Exception:
        return "owner"


def owner_name() -> str:
    """The owner's display name, for the digest's NEEDS line."""
    try:
        from . import persons
        return persons.get(persons.owner()).name
    except Exception:
        return "you"


def _norm(text) -> str:
    import unicodedata
    return unicodedata.normalize("NFKC", _ZW.sub("", str(text or ""))).translate(_FOLD)


def block_rx(s=None):
    """The owner's never-mention filter (settings.never_mention via
    blocklist.py), or None when nothing is configured."""
    try:
        from . import blocklist
        return blocklist.pattern(_pid(), s if s is not None else _settings())
    except Exception:
        return None


_UNSET = object()


def blocked(text, rx=_UNSET) -> bool:
    rx = block_rx() if rx is _UNSET else rx
    if rx is None:
        return False
    t = _norm(text)
    return bool(rx.search(t) or rx.search(re.sub(r"[\W_]+", " ", t)))


# ------------------------------------------------------------------ paths
def data_dir() -> str:
    return settingsmod.data_root()


def sdir() -> str:
    d = os.path.join(data_dir(), "supervision")
    os.makedirs(d, exist_ok=True)
    return d


def inbox_path() -> str:
    return os.path.join(sdir(), "inbox.jsonl")


def mode(s=None) -> str:
    s = s if s is not None else _settings()
    m = str(getattr(s, "task_updates", "quiet") or "quiet").lower()
    return m if m in ("quiet", "silent", "live") else "quiet"


def _settings():
    try:
        return settingsmod.Settings.load()
    except Exception:
        return settingsmod.Settings()


def _append(path: str, rec: dict) -> None:
    line = (json.dumps(rec, default=str) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)          # one write per line: concurrent writers don't interleave
    finally:
        os.close(fd)


def _tail_jsonl(path: str, limit_bytes: int = 2_000_000) -> list:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - limit_bytes))
            raw = f.read().decode("utf-8", "replace").splitlines()
            if size > limit_bytes:
                raw = raw[1:]
    except OSError:
        return []
    out = []
    for line in raw:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def _load(name: str) -> dict:
    try:
        with open(os.path.join(sdir(), name)) as f:
            return json.load(f)
    except Exception:
        return {}


def _save(name: str, data: dict) -> None:
    p = os.path.join(sdir(), name)
    tmp = f"{p}.{os.getpid()}.tmp"      # several processes write these files
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, default=str)
    os.replace(tmp, p)


class _Lock:
    """An flock on <supervision>/<name>.lock (daemon, supervisor and the
    proactive tick share interrupts.json)."""

    def __init__(self, name: str):
        self.path = os.path.join(sdir(), name + ".lock")

    def __enter__(self):
        import fcntl
        self.fh = open(self.path, "a")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        self.fh.close()


# ------------------------------------------------------------------ inbox
def inbox(source: str, kind: str, text: str, person: str = None, **extra) -> bool:
    """Append one item to the internal inbox. False if it was a repeat of the
    same text from the same source within DEDUPE_SECS."""
    text = " ".join(str(text or "").split())
    if not text:
        return False
    now = time.time()
    for e in reversed(read_since(now - DEDUPE_SECS)):
        if e.get("text") == text[:3000] and e.get("source") == source:
            return False
    try:
        if os.path.getsize(inbox_path()) > 8_000_000:
            os.replace(inbox_path(), inbox_path() + ".1")
    except OSError:
        pass
    _append(inbox_path(), {"at": round(now, 3), "person": person or _pid(), "source": source,
                           "kind": kind, "text": text[:3000], **extra})
    return True


def read_since(since: float) -> list:
    return [e for e in _tail_jsonl(inbox_path()) if float(e.get("at") or 0) >= since]


def interrupt(key: str, text: str, request=None) -> bool:
    """The one immediate text besides the digest: money / security risk,
    prod down, a decision with a deadline. Once per key, never repeated."""
    with _Lock("interrupts"):
        st = _load("interrupts.json")
        if key in st:
            return False
        st[key] = time.time()
        cut = time.time() - 30 * 86400
        _save("interrupts.json", {k: v for k, v in st.items() if v > cut})
    if request is None:
        from .proactive import request
    request("notify", text=text, urgent=True, source="interrupt")
    inbox("interrupt", "sent", text)
    return True


# ---------------------------------------------------------------- routing
def route(kind: str, origin: str = "person", text: str = "", s=None) -> str:
    """'text' or 'inbox' for one piece of task news.
    kind: progress | done | failed | question | info."""
    m = mode(s)
    if m == "live":
        return "text"
    if kind == "info":          # an untagged caller (a task engine from before this change)
        return "text"
    if kind == "done" and m == "quiet" and origin != "self":
        return "text"           # the result of something the owner asked for
    return "inbox"              # questions and failures go in the digest's NEEDS list


def route_notice(text: str, urgent: bool = False, s=None) -> str:
    """'text' or 'inbox' for a background notify request (proactive.request).
    Only urgent ones (the digest, interrupts) text; a Mac money notice goes
    out as a one-time interrupt (see proactive._route_notify)."""
    if urgent or mode(s) == "live":
        return "text"
    t = str(text or "")
    if MONEY_RX.search(t) and not t.startswith("AJAP"):
        return "interrupt"
    return "inbox"


def notice_source(text: str) -> str:
    t = str(text or "")
    if t.startswith("AJAP"):
        return "ajap"
    return "notify"


def background_reminder(text: str) -> bool:
    return bool(BACKGROUND_REMINDER.search(str(text or "")))


def _today() -> str:
    return dt.date.today().isoformat()


# ------------------------------------------------------------- task facts
def _tasks(since: float) -> list:
    p = os.path.join(data_dir(), "tasks.db")
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
        c.row_factory = sqlite3.Row
        rows = [dict(r) for r in c.execute(
            "select * from tasks where person_id=? and (state in (?,?,?,?) or updated > ?) "
            "order by updated desc", (_pid(), *ACTIVE, since))]
        c.close()
    except Exception:
        return []
    rx = block_rx()
    return [t for t in rows if not blocked(t.get("title"), rx) and not blocked(t.get("pending_question"), rx)]


def _log_path(task_id: str) -> str:
    return os.path.join(data_dir(), "task_logs", task_id + ".jsonl")


def _log_tail(task_id: str, n: int = 8) -> list:
    return _tail_jsonl(_log_path(task_id), 30000)[-n:]


def _quiet_min(t: dict, now: float) -> int:
    last = float(t.get("updated") or 0)
    try:
        last = max(last, os.path.getmtime(_log_path(t["id"])))
    except OSError:
        pass
    return int((now - last) / 60)


# --------------------------------------------------------------- supervise
def _did(sv: dict, key: str, every: float, now: float) -> bool:
    if now - float(sv.get(key) or 0) < every:
        return True
    sv[key] = now
    return False


def gather(now: float) -> dict:
    rows = _tasks(now - 3 * 86400)
    tasks = [{"id": t["id"], "title": t["title"], "state": t["state"], "origin": t.get("origin"),
              "started": float(t["started"] or 0), "updated": float(t["updated"] or 0),
              "quiet_min": _quiet_min(t, now) if t["state"] in ("queued", "running") else None,
              "question": " ".join((t.get("pending_question") or "").split())[:200],
              "last": (t.get("last_update") or "")[:200]}
             for t in rows]
    return {"at": now, "tasks": tasks}


def _changes(prev: dict, cur: dict) -> list:
    if not prev:
        return ["first run"]
    out = []
    before = {t["id"]: t["state"] for t in prev.get("tasks") or []}
    for t in cur.get("tasks") or []:
        if before.get(t["id"]) != t["state"]:
            out.append(f"task {t['id']} \"{t['title'][:40]}\": {before.get(t['id'], 'new')} -> {t['state']}")
    return out


def _harvest_prompts(since: float, now: float) -> int:
    """Copy every prompt Donna gave an agent since `since` into prompts.jsonl."""
    n = 0
    path = os.path.join(sdir(), "prompts.jsonl")
    for p in glob.glob(os.path.join(data_dir(), "task_logs", "*.jsonl")):
        try:
            if os.path.getmtime(p) < since:
                continue
        except OSError:
            continue
        tid = os.path.basename(p)[:-6]
        for e in _tail_jsonl(p, 3_000_000):
            if e.get("event") not in ("prompt", "reply") or not (since <= float(e.get("t") or 0) < now):
                continue
            _append(path, {"at": e["t"], "task": tid, "event": e["event"],
                           "text": str(e.get("text") or "")[:20000]})
            n += 1
    return n


def act(cur: dict, prev: dict, sv: dict, now: float, request=None, interrupt_fn=None) -> list:
    """Fix what's broken without asking. Returns the actions taken."""
    if request is None:
        from .proactive import request
    interrupt_fn = interrupt_fn or (lambda k, t: interrupt(k, t, request=request))
    acts = []
    names = {_act_engine: "engine", _act_tasks: "tasks"}
    for step in names:
        try:                    # one broken step never stops the others
            step(cur, prev, sv, now, request, interrupt_fn, acts)
        except Exception as e:
            acts.append(f"{names[step]} step failed: {type(e).__name__}: {str(e)[:120]}")
    return acts


def _running(cur: dict) -> list:
    return [t for t in cur["tasks"] if t["state"] in ("queued", "running")]


def _act_engine(cur, prev, sv, now, request, interrupt_fn, acts):
    """An engine pin that outlived its window."""
    from . import engine
    es = engine.status()
    if es.get("force") and 0 < float(es.get("force_until") or 0) < now:
        engine.force("auto")
        acts.append(f"cleared an expired engine pin ({es.get('force')})")


def _act_tasks(cur, prev, sv, now, request, interrupt_fn, acts):
    """Running tasks parked on a usage limit past its reset get woken once."""
    for t in _running(cur):
        tail = _log_tail(t["id"])
        last = tail[-1] if tail else {}
        if last.get("event") == "limit_retry" and \
                now - float(last.get("t") or now) > float(last.get("delay") or 0) + 30 * 60 and \
                not _did(sv, f"wake-{t['id']}-{last.get('t')}", 10 ** 9, now):
            request("reply", task_id=t["id"], text=(
                "Donna's supervisor: the limit you parked on should have reset by now. "
                "Resume and finish the job."))
            acts.append(f"woke task {t['id']} (parked on a limit past its reset)")


def tick(now: float = None, request=None, interrupt_fn=None) -> dict:
    """One supervisor run: gather, compare, act, log."""
    now = time.time() if now is None else now
    st = _load("supervisor_state.json")
    prev = st.get("last") or {}
    cursor = float(st.get("cursor") or now - 3600)
    notices = read_since(cursor)
    cur = gather(now)
    sv = {k: v for k, v in (st.get("acted") or {}).items()
          if isinstance(v, (int, float)) and now - v < 14 * 86400}
    st["acted"] = sv
    entry = {"at": now, "time": dt.datetime.fromtimestamp(now).isoformat(timespec="seconds"),
             "run": int(st.get("runs") or 0) + 1}
    try:
        entry["actions"] = act(cur, prev, sv, now, request, interrupt_fn)
    except Exception as e:
        entry["actions"] = [f"act failed: {type(e).__name__}: {str(e)[:160]}"]
    entry["changes"] = _changes(prev, cur)
    entry["inbox_new"] = {}
    for n in notices:
        entry["inbox_new"][n.get("source")] = entry["inbox_new"].get(n.get("source"), 0) + 1
    entry["prompts_logged"] = _harvest_prompts(cursor, now)
    entry["facts"] = {"tasks": [{k: t[k] for k in ("id", "title", "state", "quiet_min")}
                                for t in cur["tasks"] if t["state"] in ACTIVE]}
    _append(os.path.join(sdir(), "supervisor.jsonl"), entry)
    st.update(last=cur, cursor=now, runs=entry["run"], last_at=now)
    _save("supervisor_state.json", st)
    try:
        from . import proactive
        for a in entry["actions"]:
            proactive.journal("action", "Supervisor: " + a)
    except Exception:
        pass
    return entry


# ------------------------------------------------------------------ digest
def _short(title: str, n: int = 4) -> str:
    """A task title in at most n words."""
    t = re.sub(r"[\"“”*`_]", "", str(title or ""))
    w = [x for x in t.split() if re.search(r"[A-Za-z0-9]", x)]
    return " ".join(w[:n])


def _clock(ts: float) -> str:
    """4:07pm today; Nov 3 9:33pm for another day."""
    d = dt.datetime.fromtimestamp(float(ts))
    t = d.strftime("%-I:%M%p").lower().replace(":00", "")
    return t if d.date() == dt.date.today() else d.strftime("%b %-d ") + t


def _ago(mins) -> str:
    m = max(0, int(mins or 0))
    return f"{m} min" if m < 90 else f"{round(m / 60)}h"


def _approvals() -> list:
    try:
        from .kb import KnowledgeBase
        k = KnowledgeBase(_pid(), data_dir())
        out = [a["summary"] for a in k.approvals("pending")]
        k.close()
        return out
    except Exception:
        return []


def _running_line(cur: dict, needs: list) -> str:
    """'Running: TAG (evidence). How many, which.'"""
    tasks = cur["tasks"]
    run = [t for t in tasks if t["state"] in ("queued", "running")]
    wait = [t for t in tasks if t["state"] in ("waiting_input", "waiting_approval")]
    for t in wait:
        needs.append(f"{_short(t['title'], 4)}: {(t['question'] or 'needs an answer')[:80]}")
    if wait:
        tag = f"BLOCKED (task {wait[0]['id']} needs your answer)"
    elif run:
        tag = f"IN PROGRESS (task {run[0]['id']}, since {_clock(run[0]['started'])})"
    else:
        tag = f"NOT STARTED (no task running at {_clock(cur['at'])})"
    names = ", ".join(_short(t["title"], 3) for t in run[:2])
    quiet = [t for t in run if (t.get("quiet_min") or 0) >= 120]
    stuck = f" {len(quiet)} quiet for {_ago(max(t['quiet_min'] for t in quiet))}." if quiet else ""
    return (f"Running: {tag}. {len(run)} running, {len(wait)} waiting"
            + (f" ({names})" if names else "") + "." + stuck)


def _finished_line(cur: dict, since: float) -> str:
    """'Finished: TAG. N done, M failed since X.'"""
    done = [t for t in cur["tasks"] if t["state"] == "done" and t["updated"] >= since]
    fail = [t for t in cur["tasks"] if t["state"] == "failed" and t["updated"] >= since]
    tag = (f"CONFIRMED ({len(done)} done since {_clock(since)})" if done else "NOT STARTED")
    names = ", ".join(_short(t["title"], 3) for t in (done or fail)[:2])
    return (f"Finished: {tag}. {len(done)} done, {len(fail)} failed"
            + (f" ({names})" if names else "") + ".")


def _other_line(since: float) -> str:
    """'Other: N background notices since X (top sources).'"""
    items = [e for e in read_since(since) if e.get("kind") not in ("needs", "sent")]
    if not items:
        return f"Other: nothing new from background jobs since {_clock(since)}."
    by = {}
    for e in items:
        by[e.get("source") or "?"] = by.get(e.get("source") or "?", 0) + 1
    top = ", ".join(f"{k} {v}" for k, v in sorted(by.items(), key=lambda kv: -kv[1])[:3])
    return f"Other: {len(items)} background notices since {_clock(since)} ({top})."


def compose(now: float = None, cur: dict = None, last: dict = None) -> tuple:
    """(text, facts): the digest, plain text, <= MAX_LINES lines."""
    now = time.time() if now is None else now
    cur = cur or gather(now)
    last = last or {}
    rx = block_rx()
    since = float(last.get("at") or now - 2 * 3600)
    needs = ["Approve: " + a[:80] for a in _approvals()]
    lines = [f"Status {_clock(now)}", _running_line(cur, needs), _finished_line(cur, since),
             _other_line(since)]
    # Items from the inbox since the last digest, plus ones it had no room for.
    fresh = [" ".join(e["text"].split())[:90].strip() for e in read_since(since) if e.get("kind") == "needs"]
    inboxed = [" ".join(x.split()) for x in list(last.get("carry") or []) + fresh]
    needs += inboxed
    seen, uniq = set(), []
    for n in [" ".join(x.split()) for x in needs if not blocked(x, rx)]:
        if n.lower() not in seen:
            seen.add(n.lower())
            uniq.append(n)
    changed = "CHANGED: " + _words_cap(_changed_since(last.get("facts") or {}, cur), 18)
    label = f"NEEDS {owner_name().upper()}: "
    head, sections = lines[:1], lines[1:]
    # Every section always shows; when the word cap binds, section lines lose
    # their middle sentence first, then NEEDS shows fewer items (the rest are
    # counted and carried to the next digest, never cut off).
    for compact, n_shown in ((0, 3), (1, 3), (2, 3), (2, 2), (2, 1)):
        shown = uniq[:n_shown]
        if shown:
            more = (f" +{len(uniq) - len(shown)} more in the next status."
                    if len(uniq) > len(shown) else "")
            needs_line = label + " ".join(f"{i}) {_item(n)}" for i, n in enumerate(shown, 1)) + more
        else:
            needs_line = label + "nothing."
        body = [_compact(x, compact) for x in sections]
        text = clean("\n".join((head + body + [needs_line, changed])[:MAX_LINES]), rx)
        if words(text) <= MAX_WORDS:
            break
    cur["carry"] = [n for n in uniq[len(shown):] if n in inboxed][:20]
    return text, cur


def _item(n: str) -> str:
    """One NEEDS item: at most 14 words, a cut one ends in '...'."""
    t = _words_cap(n.rstrip(". "), 14)
    return t if t.endswith("...") else t + "."


def _words_cap(text: str, n: int) -> str:
    w = str(text).split()
    return " ".join(w[:n]) + ("..." if len(w) > n else "")


def _compact(line: str, level: int) -> str:
    """level 1: drop the middle sentence of a 'Name: TAG (...). A. B.' line;
    level 2: also drop the tag's evidence in parentheses (the tag stays)."""
    if level <= 0:
        return line
    parts = re.split(r"(?<=\.) (?=[A-Z0-9])", line)
    if len(parts) >= 3:
        parts = [parts[0], parts[-1]]
    out = " ".join(parts)
    if level >= 2:
        out = re.sub(r"^(\w[\w-]*: [A-Z ]+?) \([^)]*\)", r"\1", out)
    return out


def _changed_since(prev: dict, cur: dict) -> str:
    if not prev:
        return "first digest."
    out = []
    before = {t["id"]: t["state"] for t in prev.get("tasks") or []}
    for t in cur["tasks"]:
        if t["id"] in before and before[t["id"]] != t["state"] and t["state"] in ("done", "failed"):
            out.append(f"{_short(t['title'], 3)} {t['state']}")
        elif t["id"] not in before and t["state"] in ACTIVE:
            out.append(f"{_short(t['title'], 3)} started")
    return (", ".join(out[:4]) + ".") if out else "nothing new."


def words(text: str) -> int:
    return len(str(text).split())


def clip(text: str, n: int) -> str:
    out, count = [], 0
    for line in text.splitlines():
        w = line.split()
        if count + len(w) > n:
            if n - count > 2:
                out.append(" ".join(w[:n - count]))
            break
        out.append(line)
        count += len(w)
    return "\n".join(out)


def clean(text: str, rx=_UNSET) -> str:
    """Plain text: no markdown marks, no paths, no blocked names (a line that
    names one is dropped whole)."""
    rx = block_rx() if rx is _UNSET else rx
    t = _ZW.sub("", str(text))
    t = re.sub(r"[*`>|]|^\s*#+\s*|^\s*[-•]\s+", "", t, flags=re.M)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"(?:/Users|/home|~)/\S+|https?://(?:localhost|127\.0\.0\.1)\S*", "", t)
    t = "\n".join(line for line in t.splitlines() if not blocked(line, rx))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{2,}", "\n", t)).strip()


# --------------------------------------------------------------- sending
def in_window(now: float = None) -> bool:
    """8:00am to 10:59pm local (a 10pm run that launchd fires late on wake
    still counts; a missed one at 3am doesn't)."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(getattr(_settings(), "quiet_tz", "") or "America/New_York")
    h = dt.datetime.fromtimestamp(time.time() if now is None else now, tz).hour
    return DIGEST_HOURS[0] <= h <= DIGEST_HOURS[-1]


def send(now: float = None, dry: bool = False, request=None, cur: dict = None) -> dict:
    """Queue one digest for the daemon. Each digest is built against the last
    one the daemon confirmed it DELIVERED (digest_delivered): one that was
    dropped, failed or is still waiting never moves that baseline, so its
    NEEDS items and CHANGED window can't be lost (at worst they repeat)."""
    now = time.time() if now is None else now
    st = _load("digest.json")
    base = st.get("delivered") or {}
    last = {"at": float(base.get("at") or 0), "facts": base.get("facts") or {},
            "carry": base.get("carry") or []}
    text, facts = compose(now, cur=cur, last=last)
    out = {"text": text, "words": words(text), "lines": len(text.splitlines())}
    if dry:
        out["sent"] = "dry run (not sent)"
        return out
    if not in_window(now):
        out["sent"] = "skipped: outside 8am-10pm"
        return out
    if now - _last_queued(st) < 90 * 60:
        out["sent"] = "skipped: one went out under 90 min ago"
        return out
    if request is None:
        from .proactive import request
    rid = request("notify", text=text, urgent=True, source="digest")
    out["request"] = rid
    with _Lock("digest"):
        st = _load("digest.json")
        pend = {k: v for k, v in (st.get("pending") or {}).items() if now - float(v.get("at") or 0) < 86400}
        pend[str(rid)] = {"at": now, "facts": facts, "carry": facts.get("carry") or [], "text": text}
        st["pending"] = pend
        _save("digest.json", st)
    out["sent"] = "queued for the daemon"
    _append(os.path.join(sdir(), "digest.log"), {"at": now, **out})
    return out


def _last_queued(st: dict) -> float:
    times = [float(v.get("at") or 0) for v in (st.get("pending") or {}).values()]
    times.append(float((st.get("delivered") or {}).get("at") or 0))
    return max(times)


def digest_delivered(request_id) -> bool:
    """The daemon texted this digest: it becomes the baseline for the next."""
    with _Lock("digest"):
        st = _load("digest.json")
        p = (st.get("pending") or {}).pop(str(request_id), None)
        if p is None:
            return False
        if float(p["at"]) >= float((st.get("delivered") or {}).get("at") or 0):
            st["delivered"] = p
            # Older digests still waiting are superseded by this one.
            st["pending"] = {k: v for k, v in st["pending"].items() if float(v.get("at") or 0) > p["at"]}
        _save("digest.json", st)
    return True


def digest_dropped(request_id) -> bool:
    """The daemon didn't deliver this digest (stale or the send failed): it
    simply isn't a baseline; the next digest covers its window again."""
    with _Lock("digest"):
        st = _load("digest.json")
        if (st.get("pending") or {}).pop(str(request_id), None) is None:
            return False
        _save("digest.json", st)
    inbox("digest", "notice", f"digest {request_id} not delivered; the next one covers its window")
    return True


# ----------------------------------------------------------------- launchd
def _plist(label: str, args: list, repo: str = None, **sched) -> dict:
    repo = repo or settingsmod.REPO
    logs = os.path.join(repo, "data", "donna", "supervision")
    return {"Label": label,
            "ProgramArguments": [os.path.join(repo, ".venv/bin/python"), "-m", "donna", *args],
            "WorkingDirectory": repo,
            "EnvironmentVariables": {
                "PATH": os.path.expanduser("~/.local/bin") +
                ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "PYTHONUNBUFFERED": "1"},
            "StandardOutPath": os.path.join(logs, "launchd.log"),
            "StandardErrorPath": os.path.join(logs, "launchd.log"),
            "ProcessType": "Background", "LowPriorityIO": True, "Nice": 5, **sched}


def plists(repo: str = None) -> dict:
    return {
        LABEL: _plist(LABEL, ["digest", "send"], repo,
                      StartCalendarInterval=[{"Hour": h, "Minute": 0} for h in DIGEST_HOURS]),
        SUP_LABEL: _plist(SUP_LABEL, ["supervise", "tick"], repo, StartInterval=SUP_EVERY, RunAtLoad=True),
    }


def plist(repo: str = None) -> dict:
    return plists(repo)[LABEL]


def install(repo: str = None, load: bool = True, path: str = None, label: str = LABEL) -> str:
    pl = plists(repo)[label]
    os.makedirs(os.path.dirname(pl["StandardOutPath"]), exist_ok=True)
    path = path or os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
    with open(path, "wb") as f:
        plistlib.dump(pl, f)
    if load:
        dom = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{dom}/{label}"], capture_output=True)
        subprocess.run(["launchctl", "bootstrap", dom, path], capture_output=True, check=True)
    return path


def uninstall(label: str = LABEL) -> bool:
    path = os.path.expanduser(f"~/Library/LaunchAgents/{label}.plist")
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"], capture_output=True)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def _status(label: str) -> str:
    r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True)
    return "loaded" if r.returncode == 0 else "not loaded"


def main(argv: list) -> int:
    """python -m donna digest <preview|send|install|uninstall|status>
    python -m donna supervise <tick|install|uninstall|status|log>"""
    cmd = argv[0] if argv else "preview"
    if cmd in ("preview", "dry-run", "--dry-run"):
        r = send(dry=True)
        print(r["text"])
        print(f"\n({r['lines']} lines, {r['words']} words, {r['sent']})")
        return 0
    if cmd == "send":
        print(json.dumps(send(), indent=1, default=str))
        return 0
    if cmd in ("install", "uninstall", "status"):
        # One implementation for every launch agent (labels follow
        # agent_prefix / DONNA_AGENT_PREFIX): `donna agents ... --only ...`.
        from . import launchagents
        extra = ["--no-load"] if cmd == "install" and "--no-load" in argv else []
        only = [] if cmd == "status" else ["--only", "supervisor,status-digest"]
        rc = launchagents.main([cmd, *only, *extra])
        if cmd != "status":
            return rc
        print("mode:", mode())
        st = _load("digest.json")
        if (st.get("delivered") or {}).get("at"):
            print("last digest delivered",
                  dt.datetime.fromtimestamp(st["delivered"]["at"]).isoformat(timespec="minutes"))
        print("digests waiting for the daemon:", len(st.get("pending") or {}))
        sv = _load("supervisor_state.json")
        print(f"supervisor runs: {sv.get('runs', 0)}, last",
              dt.datetime.fromtimestamp(sv["last_at"]).isoformat(timespec="minutes") if sv.get("last_at") else "-")
        print(f"inbox: {inbox_path()} ({len(read_since(time.time() - 86400))} items in 24h)")
        return 0
    print(main.__doc__)
    return 2


def supervise_main(argv: list) -> int:
    cmd = argv[0] if argv else "tick"
    if cmd == "tick":
        e = tick()
        print(json.dumps({k: e[k] for k in ("time", "run", "actions", "changes",
                                             "inbox_new", "prompts_logged")}, indent=1, default=str))
        return 0
    if cmd == "log":
        for e in _tail_jsonl(os.path.join(sdir(), "supervisor.jsonl"))[-int(argv[1] if len(argv) > 1 else 3):]:
            print(json.dumps(e, default=str)[:3000])
        return 0
    if cmd in ("install", "uninstall", "status"):
        return main([cmd] + argv[1:])
    print(main.__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
