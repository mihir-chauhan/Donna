"""What Donna's background tasks are actually doing, in her own context.

Tasks (tasks.py) are Claude Code sessions. Each leaves two trails: its task
log (<data>/task_logs/<id>.jsonl: every tool call, what it said, progress,
replies, the result) and Claude Code's own transcript
(~/.claude/projects/<folder slug>/<session>.jsonl, which also has every
tool's output and errors). This module reads both so Donna can talk about
the work itself, on texts and on calls alike:

  context_block()  digests of running + recently active tasks (state, last
                   actions, files written, errors, last words), put into
                   every turn's context by brain.build_context.
  render()         one task's full readable log: the task_log tool.
  sync_history()   every past session in the person's workspace (tasks.db
                   tasks and older Claude Code sessions alike) rendered to
                   <person dir>/task_history/*.md, which the KB indexes, so
                   memory_search finds earlier work.
"""
from __future__ import annotations

import datetime as _dt
import glob
import json
import logging
import os
import re
import threading
import time

from . import settings as settingsmod

log = logging.getLogger("donna.taskctx")

ACTIVE = ("queued", "running", "waiting_approval", "waiting", "asking")
RECENT_SECS = 12 * 3600
MAX_TASKS = 6
TAIL_BYTES = 400_000             # digest reads only the end of each file
HISTORY_CHARS = 150_000          # per rendered history file (KB reads 200k)
SYNC_EVERY = 10 * 60
WRITES = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def projects_dir() -> str:
    return os.environ.get("DONNA_CLAUDE_PROJECTS") or \
        os.path.expanduser("~/.claude/projects")


def slug(folder: str) -> str:
    """Claude Code's project dir name for a working folder."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(folder))


def history_dir(person_id: str) -> str:
    return os.path.join(settingsmod.person_dir(person_id), "task_history")


def _logs_dir(tm) -> str:
    return getattr(tm, "logs_dir", None) or \
        os.path.join(settingsmod.data_root(), "task_logs")


def _clock(ts: float, now: float = None) -> str:
    t = time.localtime(ts)
    now = now or time.time()
    if time.strftime("%Y%m%d", t) == time.strftime("%Y%m%d",
                                                   time.localtime(now)):
        return time.strftime("%-I:%M %p", t)
    return time.strftime("%a %b %-d %-I:%M %p", t)


def _ago(secs: float) -> str:
    secs = max(0, int(secs))
    if secs < 90:
        return f"{secs}s"
    if secs < 5400:
        return f"{secs // 60} min"
    if secs < 172800:
        return f"{secs / 3600:.0f}h"
    return f"{secs // 86400}d"


def _iso(ts) -> float:
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return _dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")
                                          ).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _short(text, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


# ------------------------------------------------------------ reading
def _lines(path: str, tail: int = None):
    """JSON objects from a .jsonl file (only its last `tail` bytes)."""
    try:
        with open(path, "rb") as fh:
            if tail:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - tail))
                if size > tail:
                    fh.readline()           # a cut line
            for raw in fh:
                try:
                    yield json.loads(raw)
                except ValueError:
                    continue
    except OSError:
        return


def tool_brief(name: str, inp) -> str:
    """One line for a tool call: 'Bash: run the tests', 'Edit donna/x.py'."""
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except ValueError:
            inp = _partial(inp)
    inp = inp if isinstance(inp, dict) else {}
    short = name.split("__")[-1]
    if name == "Bash":
        return "Bash: " + _short(inp.get("description") or inp.get("command"),
                                 160)
    if name in WRITES or name == "Read":
        return f"{name} {inp.get('file_path') or inp.get('notebook_path')}"
    if name in ("Grep", "Glob"):
        return f"{name} {_short(inp.get('pattern'), 80)}"
    if name in ("WebSearch",):
        return f"WebSearch: {_short(inp.get('query'), 120)}"
    if name in ("WebFetch",):
        return f"WebFetch {_short(inp.get('url'), 120)}"
    if name in ("Agent", "Task"):
        return f"subagent: {_short(inp.get('description') or inp.get('prompt'), 120)}"
    args = ", ".join(f"{k}={_short(v, 60)}" for k, v in inp.items())
    return f"{short}({_short(args, 140)})"


_FIELD = re.compile(r'"(description|command|file_path|notebook_path|pattern|'
                    r'query|url|path_or_url|prompt)": "((?:[^"\\\\]|\\\\.)*)')


def _partial(text: str) -> dict:
    """Fields from a cut-off JSON string (the task log keeps ~300 chars)."""
    out = {}
    for k, v in _FIELD.findall(text):
        try:
            out.setdefault(k, json.loads(f'"{v}"'))
        except ValueError:
            out.setdefault(k, v)
    return out or {"input": text}


def _written(name: str, inp) -> str | None:
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except ValueError:
            inp = _partial(inp)
    if not isinstance(inp, dict):
        return None
    if name in WRITES:
        return inp.get("file_path") or inp.get("notebook_path")
    if name.endswith("add_artifact"):
        return inp.get("path_or_url")
    return None


def _result_text(content) -> str:
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content
                        if isinstance(b, dict) and b.get("type") == "text")
    return str(content or "")


def transcript_events(path: str, tail: int = None) -> list:
    """(ts, kind, text) from a Claude Code transcript. kinds: said, tool,
    wrote, out, error, prompt."""
    out = []
    for d in _lines(path, tail):
        typ = d.get("type")
        if typ not in ("user", "assistant") or d.get("isMeta"):
            continue
        ts = _iso(d.get("timestamp"))
        content = (d.get("message") or {}).get("content")
        if isinstance(content, str):
            if typ == "user" and content.strip():
                out.append((ts, "prompt", content))
            continue
        for b in content or []:
            if not isinstance(b, dict):
                continue
            k = b.get("type")
            if k == "text" and typ == "assistant" and b.get("text", "").strip():
                out.append((ts, "said", b["text"]))
            elif k == "tool_use":
                out.append((ts, "tool", tool_brief(b.get("name", "?"),
                                                   b.get("input"))))
                w = _written(b.get("name", ""), b.get("input"))
                if w:
                    out.append((ts, "wrote", w))
            elif k == "tool_result":
                text = _result_text(b.get("content"))
                out.append((ts, "error" if b.get("is_error") else "out",
                            text))
            elif k == "text" and typ == "user" and \
                    not b.get("text", "").startswith("<"):
                out.append((ts, "prompt", b["text"]))
    return out


# Task-log events that the transcript doesn't have.
_LOG_ONLY = {"reply": "Donna passed on", "progress": "progress",
             "ask": "asked them", "approval_request": "asked approval",
             "approval_result": "approval", "cancel": "cancel requested",
             "cancelled": "cancelled", "error": "ERROR",
             "resume_lost": "ERROR", "denied_isolation": "blocked",
             "denied_kill": "blocked", "recover": "resumed after restart",
             "worktree_error": "ERROR", "stderr": "stderr"}


def log_events(path: str, tail: int = None, only_extra: bool = False) -> list:
    """(ts, kind, text) from a task log."""
    out = []
    for d in _lines(path, tail):
        ev, ts = d.get("event"), float(d.get("t") or 0)
        if ev in _LOG_ONLY:
            text = d.get("text") or d.get("message") or d.get("question") \
                or d.get("error") or d.get("summary") or d.get("why") \
                or d.get("command") or d.get("line") or d.get("state") or ""
            if ev == "approval_result":
                text = ("yes" if d.get("approved") else "no") + \
                    (f": {d.get('note')}" if d.get("note") else "")
            kind = "error" if _LOG_ONLY[ev] == "ERROR" else "note"
            out.append((ts, kind, f"{_LOG_ONLY[ev]}: {text}"))
        elif only_extra:
            continue
        elif ev == "tool":
            out.append((ts, "tool", tool_brief(d.get("name", "?"),
                                               d.get("input"))))
            w = _written(d.get("name", ""), d.get("input"))
            if w:
                out.append((ts, "wrote", w))
        elif ev == "text":
            out.append((ts, "said", d.get("text", "")))
        elif ev == "result":
            out.append((ts, "error" if d.get("is_error") else "said",
                        "FINAL: " + str(d.get("result") or "")))
    return out


def transcripts_for(task: dict) -> list:
    """Transcript files of a tasks.db task, oldest first; its current
    session last (a task that was restarted has several)."""
    folder = task.get("folder") or ""
    d = os.path.join(projects_dir(), slug(folder)) if folder else ""
    if not d or not os.path.isdir(d):
        return []
    files = sorted(glob.glob(os.path.join(d, "*.jsonl")), key=os.path.getmtime)
    cur = os.path.join(d, f"{task.get('session_id')}.jsonl")
    if cur in files:
        files.remove(cur)
        files.append(cur)
    return files


# ------------------------------------------------------------ digests
_cache: dict = {}
_cache_lock = threading.Lock()


def _cached(key, paths, fn):
    stamp = tuple((p, os.path.getsize(p), os.path.getmtime(p))
                  for p in paths if os.path.exists(p))
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (stamp, val)
    return val


def _task_rows(tm, person_id: str) -> list:
    """Raw tasks.db rows (they have session_id) for this person."""
    store = getattr(tm, "store", None)
    if store is not None and hasattr(store, "for_person"):
        return [dict(r) for r in store.for_person(person_id)]
    return [dict(r) for r in tm.status(person_id)]


def digest(task: dict, logs_dir: str, now: float = None) -> str:
    """A few lines on one task: state, timing, last actions, files written,
    errors, its last words (and result when done)."""
    now = now or time.time()
    tid = task.get("id") or task.get("task_id")
    lpath = os.path.join(logs_dir, f"{tid}.jsonl")
    tpaths = transcripts_for(task)

    def build():
        evs = log_events(lpath, TAIL_BYTES)
        errs = []
        for p in tpaths[-1:]:
            errs = [e for e in transcript_events(p, TAIL_BYTES)
                    if e[1] == "error"]
        return evs, errs
    evs, terrs = _cached(("digest", tid), [lpath, *tpaths[-1:]], build)
    started, updated = _iso(task.get("started")), _iso(task.get("updated"))
    last = max([updated] + [e[0] for e in evs]) if evs or updated else 0
    head = (f"- [{tid}] {task.get('title')!s} — {task.get('state')}"
            + (f", started {_clock(started, now)}" if started else "")
            + (f", last activity {_ago(now - last)} ago" if last else "")
            + f". Folder: {task.get('folder')}")
    lines = [head]
    if task.get("last_update"):
        lines.append(f"  last update to them: {_short(task['last_update'], 200)}")
    if task.get("pending_question") or task.get("question"):
        lines.append("  WAITING ON THEM: " + _short(
            task.get("pending_question") or task.get("question"), 200))
    acts = [e for e in evs if e[1] in ("tool", "note")][-6:]
    if acts:
        lines.append("  latest actions: " + " | ".join(
            f"{_clock(t, now)} {_short(x, 110)}" for t, _k, x in acts))
    wrote = list(dict.fromkeys(e[2] for e in evs if e[1] == "wrote"))[-8:]
    if wrote:
        folder = (task.get("folder") or "").rstrip("/") + "/"
        lines.append("  files written: " + ", ".join(
            w[len(folder):] if w.startswith(folder) else w for w in wrote))
    errors = sorted([e for e in evs if e[1] == "error"] + terrs)[-3:]
    if errors:
        lines.append("  recent errors: " + " | ".join(
            f"{_clock(t, now)} {_short(x, 160)}" for t, _k, x in errors))
    said = [e for e in evs if e[1] == "said"]
    if said and not str(said[-1][2]).startswith("FINAL: "):
        lines.append(f"  its last words: {_short(said[-1][2], 240)}")
    if task.get("result"):
        lines.append(f"  result: {_short(task['result'], 400)}")
    if task.get("error"):
        lines.append(f"  error: {_short(task['error'], 200)}")
    return "\n".join(lines)


def context_block(tm, person_id: str, now: float = None,
                  budget: int = 6000) -> str:
    """Digests of running tasks and tasks active in the last 12 hours."""
    if tm is None:
        return ""
    now = now or time.time()
    try:
        rows = _task_rows(tm, person_id)
    except Exception as e:
        log.info("task rows failed: %s", e)
        return ""
    live = [r for r in rows if r.get("state") in ACTIVE]
    recent = [r for r in rows if r.get("state") not in ACTIVE and
              now - _iso(r.get("updated")) < RECENT_SECS]
    pick = (sorted(live, key=lambda r: -_iso(r.get("updated")))
            + sorted(recent, key=lambda r: -_iso(r.get("updated"))))[:MAX_TASKS]
    out, used = [], 0
    for r in pick:
        try:
            d = digest(r, _logs_dir(tm), now)
        except Exception as e:
            log.info("digest %s failed: %s", r.get("id"), e)
            continue
        if used + len(d) > budget:
            d = d.splitlines()[0]
        out.append(d)
        used += len(d)
    return "\n".join(out)


# ------------------------------------------------------------ full logs
def find(tm, person_id: str, key: str) -> dict | None:
    """A task by id (prefix), or by words in its title / folder; falls back
    to older Claude Code sessions in their workspace ({folder, title})."""
    key = str(key or "").strip()
    if not key:
        return None
    rows = _task_rows(tm, person_id) if tm is not None else []
    for r in rows:
        if str(r.get("id", "")).startswith(key):
            return r
    words = [w for w in re.split(r"[^a-z0-9]+", key.lower()) if w]
    def hit(text):
        text = str(text or "").lower()
        return words and all(w in text for w in words)
    for r in sorted(rows, key=lambda r: -_iso(r.get("updated"))):
        if hit(f"{r.get('title')} {r.get('folder')}"):
            return r
    for s in orphan_sessions(person_id, rows):
        if hit(s["folder"]):
            return s
    return None


def render(task: dict, logs_dir: str, grep: str = "", tail: int = 150,
           outputs: bool = True) -> str:
    """A task's log as readable lines (oldest first): what it said, each
    tool call, outputs (short) and errors, plus the task-log-only events
    (replies passed on, progress texts, approvals)."""
    tid = task.get("id")
    lpath = os.path.join(logs_dir, f"{tid}.jsonl") if tid else ""
    tpaths = task.get("transcripts") or transcripts_for(task)
    evs = []
    for p in tpaths:
        evs += transcript_events(p)
    if evs:
        evs += log_events(lpath, only_extra=True) if lpath else []
    elif lpath:
        evs = log_events(lpath)
    evs.sort(key=lambda e: e[0])
    lines = []
    for ts, kind, text in evs:
        if kind == "out" and not outputs:
            continue
        n = {"out": 300, "error": 600, "tool": 200, "wrote": 200}.get(kind,
                                                                       1500)
        label = {"said": "said", "tool": "ran", "out": "  ->",
                 "error": "  ERROR", "wrote": "wrote", "prompt": "brief",
                 "note": "note"}.get(kind, kind)
        lines.append(f"[{_clock(ts)}] {label}: {_short(text, n)}")
    if grep:
        g = grep.lower()
        lines = [x for x in lines if g in x.lower()]
    head = (f"Task {tid or '(older session)'}: {task.get('title')} — "
            f"{task.get('state', 'finished')}\nFolder: {task.get('folder')}\n"
            f"{len(lines)} log lines" + (f" matching {grep!r}" if grep else ""))
    if tail and len(lines) > tail:
        head += f"; showing the last {tail} (ask with a bigger tail or grep)"
        lines = lines[-tail:]
    return head + "\n\n" + "\n".join(lines)


# ------------------------------------------------------------ history
def orphan_sessions(person_id: str, rows: list = None) -> list:
    """Claude Code session dirs for folders in their workspace that aren't
    tasks.db tasks (work from before the task engine logged everything).
    The workspace itself is excluded: those are chat turns and calls."""
    from . import persons
    try:
        ws = persons.get(person_id).workspace
    except KeyError:
        return []
    base = slug(ws)
    known = {slug(r.get("folder") or "") for r in rows or []}
    out = []
    for d in sorted(glob.glob(os.path.join(projects_dir(), base + "-*"))):
        name = os.path.basename(d)
        if name in known or not os.path.isdir(d):
            continue
        files = sorted(glob.glob(os.path.join(d, "*.jsonl")),
                       key=os.path.getmtime)
        if not files:
            continue
        folder = os.path.join(ws, name[len(base) + 1:])
        if not os.path.isdir(folder):          # slug is lossy: best guess
            folder = name[len(base) + 1:]
        out.append({"id": None, "title": name[len(base) + 1:],
                    "folder": folder, "state": "finished (older session)",
                    "transcripts": files, "key": name[len(base) + 1:]})
    return out


def _history_md(task: dict, logs_dir: str) -> str:
    tid = task.get("id")
    body = render(task, logs_dir, tail=0, outputs=False)
    arts = task.get("artifacts")
    if isinstance(arts, str):
        try:
            arts = json.loads(arts)
        except ValueError:
            arts = [arts]
    started = _iso(task.get("started"))
    first = []
    for p in task.get("transcripts") or transcripts_for(task):
        for ts, _k, _x in transcript_events(p, 20_000)[:1]:
            first.append(ts)
    started = started or (min(first) if first else 0)
    meta = [f"# Past task: {task.get('title')}",
            f"Task id: {tid or '(older session, no id)'}  ",
            f"State: {task.get('state')}  ",
            f"Folder: {task.get('folder')}  ",
            (f"Started: {time.strftime('%a %b %-d %Y %-I:%M %p', time.localtime(started))}  "
             if started else ""),
            f"Brief: {_short(task.get('brief'), 2000)}" if task.get("brief")
            else "",
            f"Result: {task.get('result')}" if task.get("result") else "",
            f"Artifacts: {', '.join(str(a) for a in arts or [])}" if arts
            else "",
            "Full log on demand: task_log with this id or folder name.", ""]
    text = "\n".join(m for m in meta if m is not None) + "\n" + body
    if len(text) > HISTORY_CHARS:
        half = HISTORY_CHARS // 2
        text = text[:half] + "\n\n…(middle cut; task_log has it all)…\n\n" \
            + text[-half:]
    return text


_history_lock = threading.Lock()


def sync_history(tm, person_id: str, force: bool = False) -> int:
    """Render every past and present session of theirs to task_history/
    (only what changed since the last run). Files written."""
    with _history_lock:
        return _sync_history(tm, person_id, force)


def _sync_history(tm, person_id: str, force: bool) -> int:
    out_dir = history_dir(person_id)
    os.makedirs(out_dir, exist_ok=True)
    logs_dir = _logs_dir(tm)
    rows = _task_rows(tm, person_id) if tm is not None else []
    items = [(f"task-{r['id']}", r) for r in rows] + \
        [(f"session-{s['key']}", s) for s in orphan_sessions(person_id, rows)]
    wrote = 0
    for name, task in items:
        target = os.path.join(out_dir, re.sub(r"[^\w.-]", "_", name)[:120]
                              + ".md")
        srcs = [p for p in [os.path.join(logs_dir, f"{task.get('id')}.jsonl")
                            if task.get("id") else None,
                            *(task.get("transcripts") or
                              transcripts_for(task))] if p and os.path.exists(p)]
        newest = max([os.path.getmtime(p) for p in srcs] +
                     [_iso(task.get("updated"))] or [0])
        if not force and os.path.exists(target) and \
                os.path.getmtime(target) >= newest:
            continue
        try:
            text = _history_md(task, logs_dir)
        except Exception as e:
            log.info("history for %s failed: %s", name, e)
            continue
        tmp = f"{target}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, target)
        wrote += 1
    return wrote


_last_sync: dict = {}
_sync_lock = threading.Lock()


def sync_soon(tm, person_id: str, every: float = SYNC_EVERY) -> None:
    """sync_history on a background thread, at most every `every` s."""
    now = time.time()
    with _sync_lock:
        if now - _last_sync.get(person_id, 0) < every:
            return
        _last_sync[person_id] = now

    def run():
        try:
            n = sync_history(tm, person_id)
            if n:
                log.info("task history for %s: %d file(s) updated",
                         person_id, n)
        except Exception as e:
            log.warning("task history sync failed: %s", e)
    threading.Thread(target=run, name="donna-task-history",
                     daemon=True).start()
