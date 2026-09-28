"""Donna's background work engine.

Each task is a Claude Agent SDK session (Claude Code harness, logged-in Max
plan) running in its own folder under the person's workspace
(~/Donna/<Name>/<slug>, one folder per person). Tasks run on a private asyncio
loop in a daemon thread, so every public method here is plain, thread-safe
and non-blocking.

Contract used by the Donna core:

    tm = TaskManager(data_dir, notify, request_approval)
    tid = tm.start_task(person_id, kind, brief, workspace=None, context="")
    tm.status(person_id, task_id=None) -> list[dict]
    tm.reply(person_id, task_id, text)
    tm.resolve_approval(approval_id, approved, note="")
    tm.cancel(person_id, task_id)
    tm.shutdown()

`notify(person_id, text)` and `request_approval(person_id, task_id, kind,
summary) -> approval_id` may be plain functions or coroutine functions; they
are called from the task thread.

Isolation (donna._task_isolation, ideas from Firstmate): project tasks ship,
every other kind is a read-only scout; a new project task that names a git
repo gets its own worktree. State lives in SQLite and survives restarts and
reboots (see _recover); donna/watch/watch.sh watches it from outside.

Approvals: a PreToolUse hook runs every tool call (including subagents')
through donna._task_classifier. Only spending money and sending emails /
messages to other people are gated; the hook blocks until the core calls
resolve_approval() (timeout -> deny).
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import inspect
import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any, Callable

from . import _task_isolation as isolation
from . import _task_prompts as prompts
from . import budget
from . import claude_auth
from . import engine
from . import pacing
from ._task_classifier import Gate, classify
from ._task_store import TaskStore
from .llm import MAX_BUFFER


def _image_hook():
    from .brain import make_image_hook      # big images: a downscaled copy
    return make_image_hook()

log = logging.getLogger("donna.tasks")

KINDS = ("project", "research", "deck", "general")
STATES = ("queued", "running", "waiting_input", "waiting_approval", "done", "failed", "cancelled")
ACTIVE = ("queued", "running", "waiting_input", "waiting_approval")
FINAL = ("done", "failed", "cancelled")

class _PersonDirs:
    """person id -> workspace folder name (their name in people.json)."""

    def get(self, person_id, default=None):
        try:
            from . import persons
            return persons.get(person_id).name
        except Exception:
            return default

    def __getitem__(self, person_id):
        got = self.get(person_id)
        if got is None:
            raise KeyError(person_id)
        return got


PERSON_DIRS = _PersonDirs()
DEFAULT_ROOT = os.path.expanduser("~/Donna")
DEFAULT_MODEL = os.environ.get("DONNA_TASK_MODEL", "claude-opus-5-5")

_URL_RE = re.compile(r"https?://[^\s)>\]\"'`]+")

SIZES = ("small", "large")
# Per kind and size: effort, settings sources (user skills), subagents, and a
# hard spend cap (API-equivalent USD; None = none). Small research is the
# expensive trap: one agent, medium effort, no skills.
PROFILES = {
    ("research", "small"): dict(effort="medium", settings=[], subagents=False, budget=3.0),
    ("research", "large"): dict(effort="high", settings=[], subagents=True, budget=None),
    ("general", "small"): dict(effort="medium", settings=["user", "project"], subagents=False, budget=None),
}
DEFAULT_PROFILE = dict(effort=None, settings=["user", "project"], subagents=False, budget=None)

# Killing by pattern takes out programs this task didn't start (other apps run
# on this Mac): denied outright, with the way to do it right.
_BROAD_KILL = re.compile(r"(^\s*|[;&|(\n]\s*|\bsudo\s+|\bxargs\s+)(pkill|killall)\b|\bkill\s+-\d+\s+-1\b|\bkill\s+(-\S+\s+)?\$\(\s*(pgrep|lsof)")


def boot_time() -> float:
    """When this Mac last booted (0 if unknown): a task whose last run was
    on an earlier boot lost every background process it had started."""
    try:
        import subprocess
        out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True,
                             timeout=5).stdout
        m = re.search(r"sec = (\d+)", out)
        return float(m.group(1)) if m else 0.0
    except Exception:
        return 0.0


def profile(kind: str, size: str) -> dict:
    return dict(PROFILES.get((kind, size), DEFAULT_PROFILE))


def default_workspace(person_id: str, root: str = DEFAULT_ROOT) -> str:
    return os.path.join(root, PERSON_DIRS.get(person_id, person_id))


def slugify(text: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    words = [w for w in s.split("-") if w not in {"a", "an", "the", "and", "for", "of", "to", "me", "please",
                                                     "can", "you", "make", "build", "create", "i", "my"}]
    s = "-".join(words)[:n].strip("-")
    return s or "task"


def make_title(brief: str, n: int = 60) -> str:
    t = " ".join(brief.strip().split())
    t = re.split(r"(?<=[.!?])\s", t, maxsplit=1)[0]
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


async def _maybe_await(fn, *a, **kw):
    r = fn(*a, **kw)
    if inspect.isawaitable(r):
        r = await r
    return r


def _takes_kind(fn) -> bool:
    """The notify callable routes by kind (daemon.task_notify); test fakes
    and older ones take just (person, text)."""
    try:
        ps = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "kind" in ps or any(p.kind == p.VAR_KEYWORD for p in ps.values())


class _Runtime:
    """In-memory, per-task live state (never persisted)."""

    def __init__(self):
        self.atask: asyncio.Task | None = None
        self.client = None
        self.answer: asyncio.Future | None = None
        self.approvals: dict[str, asyncio.Future] = {}
        self.last_notified = 0.0
        self.cancelled = False
        self.holding_slot = False
        self.stderr: list = []      # last stderr lines of the CLI
        self.tools: dict = {}
        self.bg: set = set()        # running subagent/background task ids
        self.bg_owner: dict = {}    # background task id -> tool_use id of the subagent that started it
        self.bg_tool: dict = {}     # background task id -> tool_use id that started it
        self.tool_parent: dict = {}  # tool_use id -> parent (subagent) tool_use id, None = main agent
        self.auth = claude_auth.PLAN    # the credential of the current CLI run (claude_auth.py)
        self.priority = claude_auth.PERSON
        self.api_cost_seen = 0.0    # the run's cumulative total_cost_usd already counted
        self.live_usd = 0.0         # estimated API dollars of the turn in progress
        self.msg_ids: set = set()
        self.capped = False         # stopped at the API spend cap
        self.limit_waits = 0        # resumes after the plan's limit cut it off
        self.codex = False          # this run is on Codex (engine.py, codex_engine.py)
        self.handoff = ""           # set when a run moves between Claude and Codex
        self.paced = False          # a task named in settings.budget_pace_tasks: its turns follow the hourly pace (pacing.py)


class TaskManager:
    def __init__(self, data_dir: str, notify: Callable, request_approval: Callable, *,
                 model: str = DEFAULT_MODEL,
                 effort: str | None = "high",
                 workspace_root: str = DEFAULT_ROOT,
                 per_person_concurrency: int = 5,
                 ask_timeout: float = 12 * 3600,
                 approval_timeout: float = 3600,
                 notify_interval: float = 600,
                 self_handles: dict[str, list[str]] | None = None,
                 capability_tools: Callable[[str], list] | None = None,
                 client_factory: Callable | None = None,
                 extra_gate: Callable[[str, dict], Gate | None] | None = None,
                 cli_path: str | None = None,
                 bg_timeout: float = 3 * 3600,
                 bg_resume_wait: float = 120,
                 reply_poll: float = 15,
                 init_retry_waits: tuple = (30, 90),
                 recover: bool = True):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.logs_dir = os.path.join(data_dir, "task_logs")
        os.makedirs(self.logs_dir, exist_ok=True)
        self.store = TaskStore(os.path.join(data_dir, "tasks.db"))
        self._notify = notify
        self._request_approval = request_approval
        self.model = model
        self.effort = effort
        self.workspace_root = workspace_root
        self.per_person = per_person_concurrency
        self.ask_timeout = ask_timeout
        self.approval_timeout = approval_timeout
        self.notify_interval = notify_interval
        self.self_handles = {k: tuple(v) for k, v in (self_handles or {}).items()}
        self._capability_tools = capability_tools
        self._codex_factory = None      # tests: a fake CodexClient
        self._held: dict[str, float] = {}   # task id -> when it parked to wait for a limit reset
        self._limit_counts: dict[str, int] = {}  # limit retries per task (survives relaunches)
        self._no_codex_until: dict[str, float] = {}  # task id -> Codex refused it (its limit) until then
        self._client_factory = client_factory
        self._extra_gate = extra_gate
        self.cli_path = cli_path
        self.bg_timeout = bg_timeout
        self.bg_resume_wait = bg_resume_wait
        self.reply_poll = reply_poll
        self.pace_poll = 30.0           # how often a paced wait looks at the clock
        self.init_retry_waits = tuple(init_retry_waits)

        self._rt: dict[str, _Runtime] = {}
        self._early: dict[str, tuple[bool, str]] = {}   # approvals resolved before we waited
        self._approval_task: dict[str, str] = {}        # approval_id -> task_id
        self._slots: dict[str, asyncio.Semaphore] = {}
        self._lock = threading.RLock()
        self._closed = False

        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="donna-tasks", daemon=True)
        self._thread.start()
        if recover:
            self._recover()

    # ------------------------------------------------------------------ loop
    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _call_soon(self, fn, *a):
        self.loop.call_soon_threadsafe(fn, *a)

    def _submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def _slot(self, person_id: str) -> asyncio.Semaphore:
        s = self._slots.get(person_id)
        if s is None:
            s = self._slots[person_id] = asyncio.Semaphore(self.per_person)
        return s

    # ------------------------------------------------------------ public API
    def start_task(self, person_id: str, kind: str, brief: str, workspace: str | None = None,
                   context: str = "", size: str = "small", origin: str = "person") -> str:
        """origin: "person" (they asked for it) or "self" (Donna's own initiative; runs on the
        cheaper model once the day's Claude budget is spent, budget.task_model)."""
        if kind not in KINDS:
            kind = "general"
        if size not in SIZES:
            size = "small"
        workspace = os.path.expanduser(workspace or default_workspace(person_id, self.workspace_root))
        os.makedirs(workspace, exist_ok=True)
        tid = uuid.uuid4().hex[:8]
        slug = slugify(brief)
        folder = os.path.join(workspace, slug)
        if os.path.exists(folder):
            folder = f"{folder}-{tid[:4]}"
        os.makedirs(folder, exist_ok=True)
        now = time.time()
        self.store.insert(id=tid, person_id=person_id, kind=kind, title=make_title(brief), brief=brief,
                          context=context or "", workspace=workspace, folder=folder, state="queued",
                          session_id=None, started=now, updated=now, last_update="Queued",
                          artifacts=[], pending_replies=[], size=size,
                          origin="self" if origin == "self" else "person")
        self._log(tid, "start", kind=kind, size=size, brief=brief, folder=folder)
        self._launch(tid, prompts.first_prompt(brief, context), resume=False)
        return tid

    def status(self, person_id: str, task_id: str | None = None) -> list[dict]:
        rows = self.store.for_person(person_id)
        if task_id:
            rows = [r for r in rows if r["id"] == task_id]
        return [self._public(r) for r in rows]

    def reply(self, person_id: str, task_id: str, text: str) -> bool:
        t = self.store.get(task_id)
        if not t or t["person_id"] != person_id:
            return False
        self._log(task_id, "reply", text=text)
        rt = self._rt.get(task_id)
        if rt and rt.answer is not None and not rt.answer.done():
            fut = rt.answer
            self._call_soon(lambda: fut.done() or fut.set_result(text))
            return True
        if t["state"] in ("queued", "running", "waiting_approval"):
            pend = list(t["pending_replies"]) + [text]
            self.store.update(task_id, pending_replies=pend)
            return True
        # Finished (or waiting_input without a live waiter after a restart): follow-up turn.
        self.store.update(task_id, state="queued", pending_question=None,
                          last_update="Follow-up received", error="")
        self._launch(task_id, f"Message from the person about this task:\n{text}",
                     resume=bool(t["session_id"]))
        return True

    def resolve_approval(self, approval_id: str, approved: bool, note: str = "") -> bool:
        self.store.resolve_approval(approval_id, approved, note)
        tid = self._approval_task.get(approval_id)
        rt = self._rt.get(tid) if tid else None
        fut = rt.approvals.get(approval_id) if rt else None
        if fut is None:
            self._early[approval_id] = (bool(approved), note or "")
            return tid is not None
        self._call_soon(lambda: fut.done() or fut.set_result((bool(approved), note or "")))
        return True

    def cancel(self, person_id: str, task_id: str) -> bool:
        t = self.store.get(task_id)
        if not t or t["person_id"] != person_id:
            return False
        if t["state"] in FINAL:
            return False
        self.store.update(task_id, state="cancelled", last_update="Cancelled")
        self._forget_limits(task_id)
        self._log(task_id, "cancel")
        rt = self._rt.get(task_id)
        if rt:
            rt.cancelled = True
            if rt.atask and not rt.atask.done():
                self._call_soon(rt.atask.cancel)
        return True

    def shutdown(self, timeout: float = 20):
        """Stop the engine. Running tasks stay 'running' in the DB and are resumed on next start."""
        if self._closed:
            return
        self._closed = True

        async def _stop():
            tasks = [rt.atask for rt in self._rt.values() if rt.atask and not rt.atask.done()]
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.wait(tasks, timeout=timeout)
        try:
            self._submit(_stop()).result(timeout + 5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        self.store.close()

    def wait(self, task_id: str, timeout: float | None = None, states=FINAL) -> dict | None:
        """Block until the task reaches one of `states` (testing / scripts)."""
        end = time.time() + (timeout or 1e9)
        while time.time() < end:
            t = self.store.get(task_id)
            if t and t["state"] in states:
                return self._public(t)
            time.sleep(0.2)
        return self._public(self.store.get(task_id)) if self.store.get(task_id) else None

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _public(t: dict) -> dict:
        iso = lambda x: _dt.datetime.fromtimestamp(x).isoformat(timespec="seconds") if x else None
        return {
            "id": t["id"], "person_id": t["person_id"], "kind": t["kind"],
            "size": t.get("size") or "small", "title": t["title"],
            "state": t["state"], "started": iso(t["started"]), "updated": iso(t["updated"]),
            "last_update": t["last_update"], "artifacts": t["artifacts"], "folder": t["folder"],
            "question": t["pending_question"], "result": t["result"], "error": t["error"],
            "cost_usd": round(t["cost_usd"] or 0, 4),
            "mode": isolation.mode(t["kind"]), "worktrees": t.get("worktrees") or [],
        }

    def _log(self, task_id: str, event: str, **data):
        try:
            with open(os.path.join(self.logs_dir, f"{task_id}.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(time.time(), 2), "event": event, **data}, default=str) + "\n")
        except OSError:
            pass

    def _recover(self):
        boot = boot_time()
        for t in self.store.in_states(ACTIVE):
            rebooted = bool(boot and t.get("boot") and abs(boot - t["boot"]) > 5)
            self._log(t["id"], "recover", state=t["state"], rebooted=rebooted)
            if t["session_id"]:
                self.store.update(t["id"], state="queued", last_update="Resuming after restart")
                self._launch(t["id"], prompts.REBOOT_RESUME_PROMPT if rebooted else prompts.RESUME_PROMPT,
                             resume=True)
            else:
                self.store.update(t["id"], state="queued", last_update="Restarting after restart")
                self._launch(t["id"], prompts.first_prompt(t["brief"], t["context"]), resume=False)

    def _launch(self, task_id: str, prompt: str, resume: bool):
        rt = self._rt.get(task_id)
        if rt and rt.atask and not rt.atask.done():
            # Already running: the text is picked up after the current turn.
            t = self.store.get(task_id)
            self.store.update(task_id, pending_replies=list(t["pending_replies"]) + [prompt])
            return
        rt = self._rt[task_id] = _Runtime()

        def _go():
            rt.atask = self.loop.create_task(self._run(task_id, prompt, resume))
        self._call_soon(_go)

    async def _notify_person(self, person_id: str, text: str, kind: str = "info",
                             task_id: str = "") -> bool:
        """kind: progress | done | failed | question. A notify that takes
        kind/task_id/origin (daemon.task_notify) decides who hears it: Donna's
        supervision inbox or the person (supervise.route)."""
        if "claude.ai/settings" in str(text) or \
                engine.looks_like_notice(str(text).split(": ", 1)[-1].strip('" ')):
            # A model's raw refusal never goes out as is.
            text = re.split(r":\s", str(text), 1)[0] + ": stopped on a model usage limit " \
                "(details in its log)."
        try:
            if _takes_kind(self._notify):
                t = self.store.get(task_id) if task_id else None
                r = await _maybe_await(self._notify, person_id, text, kind=kind, task_id=task_id,
                                       origin=(t or {}).get("origin") or "person")
                return r if r == "inbox" else True   # "inbox": Donna keeps it, nobody is texted
            await _maybe_await(self._notify, person_id, text)
            return True
        except Exception as e:  # never let a notification failure kill a task
            log.warning("notify failed: %s", e)
            return False

    def _set(self, task_id, **fields):
        self.store.update(task_id, **fields)
        if fields.get("state") in FINAL:
            self._forget_limits(task_id)

    def _forget_limits(self, task_id: str) -> None:
        """A finished task drops its limit bookkeeping (a follow-up starts afresh)."""
        self._no_codex_until.pop(task_id, None)
        self._limit_counts.pop(task_id, None)

    def _add_artifact(self, task_id: str, item: str):
        t = self.store.get(task_id)
        arts = list(t["artifacts"])
        if item and item not in arts:
            arts.append(item)
            self._set(task_id, artifacts=arts)

    # ------------------------------------------------------ slot management
    async def _release_slot(self, task_id, person_id):
        rt = self._rt.get(task_id)
        if rt and rt.holding_slot:
            rt.holding_slot = False
            self._slot(person_id).release()

    async def _reacquire_slot(self, task_id, person_id):
        rt = self._rt.get(task_id)
        if rt and not rt.holding_slot:
            await self._slot(person_id).acquire()
            rt.holding_slot = True

    # -------------------------------------------------------- tool handlers
    async def _ask_person(self, task_id: str, question: str) -> str:
        t = self.store.get(task_id)
        rt = self._rt[task_id]
        rt.answer = self.loop.create_future()
        self._set(task_id, state="waiting_input", pending_question=question,
                  last_update=f"Waiting for answer: {question[:120]}")
        self._log(task_id, "ask", question=question)
        await self._notify_person(t["person_id"], f"Question about \"{t['title']}\": {question}",
                                  "question", task_id)
        await self._release_slot(task_id, t["person_id"])
        try:
            answer = await asyncio.wait_for(rt.answer, self.ask_timeout)
        except asyncio.TimeoutError:
            answer = None
        finally:
            rt.answer = None
            await self._reacquire_slot(task_id, t["person_id"])
        if self.store.get(task_id)["state"] != "cancelled":
            self._set(task_id, state="running", pending_question=None,
                      last_update="Got an answer" if answer else "No answer; continuing")
        if answer is None:
            return ("The person didn't answer in time. Proceed with your best judgment, "
                    "and state the assumption in your final summary.")
        return f"The person answered: {answer}"

    async def _progress(self, task_id: str, message: str, force: bool = False) -> str:
        t = self.store.get(task_id)
        rt = self._rt[task_id]
        self._set(task_id, last_update=message[:300])
        self._log(task_id, "progress", message=message)
        now = time.time()
        if force or now - rt.last_notified >= self.notify_interval:
            rt.last_notified = now
            if await self._notify_person(t["person_id"], f"{t['title']}: {message}", "progress",
                                         task_id) == "inbox":
                return ("Noted for Donna (she sends the person one combined status every 2 hours; "
                        "keep working).")
            return "Sent to the person."
        return "Noted (not texted - updates are rate-limited; keep working)."

    def _task_tools(self, task_id: str):
        from claude_agent_sdk import create_sdk_mcp_server, tool

        def ok(text):
            return {"content": [{"type": "text", "text": text}]}

        @tool("ask_person", "Ask the person ONE short question by text and wait for their reply. Use only when "
              "you truly cannot proceed without their input.", {"question": str})
        async def ask_person(args):
            return ok(await self._ask_person(task_id, args["question"]))

        @tool("report_progress", "Send a one-sentence milestone update (rate-limited). Donna supervises it "
              "and folds it into the person's combined status texts.",
              {"message": str})
        async def report_progress(args):
            return ok(await self._progress(task_id, args["message"]))

        @tool("add_artifact", "Register a deliverable (absolute file path or URL) for this task.",
              {"path_or_url": str, "label": str})
        async def add_artifact(args):
            item = args["path_or_url"].strip()
            t = self.store.get(task_id)
            if not item.startswith("http"):
                item = os.path.abspath(os.path.join(t["folder"], item))
            self._add_artifact(task_id, item)
            return ok(f"Registered {item}")

        @tool("set_title", "Set a short human title for this task (max ~60 chars).", {"title": str})
        async def set_title(args):
            self._set(task_id, title=args["title"][:80])
            return ok("ok")

        @tool("make_pdf", "Render a Markdown file (path) to PDF next to it with headless Chrome. Returns the PDF path.",
              {"markdown_path": str})
        async def make_pdf(args):
            from ._task_pdf import markdown_file_to_pdf
            p = args["markdown_path"]
            folder = self.store.get(task_id)["folder"]
            if not os.path.isabs(p):
                p = os.path.join(folder, p)
            try:
                pdf = await asyncio.to_thread(markdown_file_to_pdf, p)
            except Exception as e:
                return {"content": [{"type": "text", "text": f"PDF failed: {e}"}], "is_error": True}
            return ok(pdf)

        tl = [ask_person, report_progress, add_artifact, set_title, make_pdf]
        self._rt[task_id].tools = {t.name: t for t in tl}
        return create_sdk_mcp_server("donna_task", tools=tl)

    # ------------------------------------------------------------ approvals
    def _make_gate_hook(self, task_id: str, person_id: str, folder: str, kind: str = "general"):
        async def gate_hook(hook_input, tool_use_id, context):
            name = hook_input.get("tool_name", "")
            tin = hook_input.get("tool_input") or {}
            why = isolation.check_tool(kind, name, tin, folder, hook_input.get("cwd") or folder,
                                 (self.store.get(task_id) or {}).get("worktrees"))
            if why:
                self._log(task_id, "denied_isolation", tool=name, why=why[:200])
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": why}}
            if name == "Bash" and _BROAD_KILL.search(str(tin.get("command") or "")):
                self._log(task_id, "denied_kill", command=str(tin.get("command"))[:300])
                return {"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        "Broad process kills (pkill/killall/kill by pgrep) are not allowed: other "
                        "programs run on this Mac. Kill only processes you started, by the PID you "
                        "saved (e.g. `python -m http.server & SRV=$!; ...; kill $SRV`).")}}
            try:
                g = classify(name, tin, cwd=hook_input.get("cwd") or folder,
                             self_handles=self.self_handles.get(person_id, ()))
                if g is None and self._extra_gate:
                    g = self._extra_gate(name, tin)
            except Exception as e:  # classifier bug must not block work
                log.warning("classifier error: %s", e)
                g = None
            if g is None:
                return {}
            approved, note = await self._await_approval(task_id, person_id, g)
            decision = "allow" if approved else "deny"
            reason = (f"Approved by the person. {note}" if approved else
                      f"The person did not approve this ({g.kind}): {note or 'denied'}. "
                      f"Do not retry it another way; use a free or draft-only alternative, or skip it.")
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "permissionDecision": decision,
                                           "permissionDecisionReason": reason.strip()}}
        return gate_hook

    async def _await_approval(self, task_id: str, person_id: str, g: Gate) -> tuple[bool, str]:
        rt = self._rt[task_id]
        self._log(task_id, "approval_request", kind=g.kind, summary=g.summary)
        try:
            approval_id = await _maybe_await(self._request_approval, person_id, task_id, g.kind, g.summary)
        except Exception as e:
            self._log(task_id, "approval_error", error=str(e))
            return False, f"could not ask for approval ({e})"
        approval_id = str(approval_id)
        self._approval_task[approval_id] = task_id
        self.store.add_approval(approval_id, task_id, person_id, g.kind, g.summary)
        prev_state = self.store.get(task_id)["state"]
        self._set(task_id, state="waiting_approval", last_update=f"Waiting for OK: {g.summary[:140]}")
        if approval_id in self._early:
            res = self._early.pop(approval_id)
        else:
            fut = rt.approvals[approval_id] = self.loop.create_future()
            await self._release_slot(task_id, person_id)
            try:
                res = await asyncio.wait_for(fut, self.approval_timeout)
            except asyncio.TimeoutError:
                res = (False, "no answer in time")
                self.store.resolve_approval(approval_id, False, "timeout")
            finally:
                rt.approvals.pop(approval_id, None)
                await self._reacquire_slot(task_id, person_id)
        self._log(task_id, "approval_result", approval_id=approval_id, approved=res[0], note=res[1])
        if self.store.get(task_id)["state"] == "waiting_approval":
            self._set(task_id, state="running" if prev_state != "waiting_input" else prev_state,
                      last_update=("Approved: " if res[0] else "Not approved: ") + g.summary[:120])
        return res

    # ---------------------------------------------------------------- runner
    def _options(self, t: dict, resume: bool):
        from claude_agent_sdk import AgentDefinition, ClaudeAgentOptions, HookMatcher

        task_server = self._task_tools(t["id"])
        servers: dict[str, Any] = {"donna_task": task_server}
        if self._capability_tools is not None:
            try:
                caps = self._capability_tools(t["person_id"])
                if caps:
                    servers["donna"] = caps
            except Exception as e:
                log.warning("capability tools unavailable: %s", e)
        prof = profile(t["kind"], t.get("size") or "small")
        agents = None
        if prof["subagents"] and t["kind"] == "research":
            agents = {"researcher": AgentDefinition(**prompts.RESEARCHER_AGENT)}
        rt = self._rt.get(t["id"])
        # The plan by default; the Anthropic API key while the plan's limit is hit (claude_auth.py).
        priority = claude_auth.BACKGROUND if t.get("origin") == "self" else claude_auth.PERSON
        auth = claude_auth.env(priority)
        env = {
            **auth,
            "MCP_TOOL_TIMEOUT": str(int((self.ask_timeout + 300) * 1000)),
            "DONNA_TASK_ID": t["id"],
            "DONNA_PERSON": t["person_id"],
        }
        if rt is not None:
            rt.auth, rt.priority = auth["DONNA_CLAUDE_MODE"], priority
            rt.api_cost_seen, rt.live_usd, rt.msg_ids, rt.capped = 0.0, 0.0, set(), False
        if auth["DONNA_CLAUDE_MODE"] == claude_auth.API:
            self._log(t["id"], "auth", mode="api", headroom=round(claude_auth.headroom(priority), 2))

        def _stderr(line: str):
            self._log(t["id"], "stderr", line=line[:500])
            if rt is not None:
                rt.stderr = (rt.stderr + [line[:500]])[-20:]

        model = budget.task_model(self.model, t.get("origin") or "person")
        if model != self.model:
            self._log(t["id"], "budget", model=model, note="over the day's Claude budget")
        elif auth["DONNA_CLAUDE_MODE"] == claude_auth.API and t.get("origin") == "self":
            # paying per token: what Donna started herself runs on the cheaper model
            model = budget.settingsmod.Settings.load().budget_downgrade_model or self.model
            self._log(t["id"], "budget", model=model, note="on the API key")
        opts = ClaudeAgentOptions(
            model=model,
            cwd=t["folder"],
            permission_mode="bypassPermissions",
            system_prompt={"type": "preset", "preset": "claude_code",
                           "append": prompts.system_prompt(
                               t["person_id"], t["kind"], t["folder"], size=t.get("size") or "small",
                               extra=isolation.prompt_note(t["kind"], t["folder"], t.get("worktrees") or []))},
            setting_sources=list(prof["settings"]),
            skills="all" if prof["settings"] else None,
            mcp_servers=servers,
            hooks={"PreToolUse": [HookMatcher(matcher=None,
                                              hooks=[self._make_gate_hook(t["id"], t["person_id"], t["folder"], t["kind"])],
                                              timeout=self.approval_timeout + 120),
                                  HookMatcher(matcher="Read",
                                              hooks=[_image_hook()])]},
            agents=agents,
            env=env,
            add_dirs=[t["workspace"]] + [w["path"] for w in t.get("worktrees") or []],
            resume=t["session_id"] if resume and t["session_id"] else None,
            stderr=_stderr,
            max_buffer_size=MAX_BUFFER,
        )
        effort = prof["effort"] or self.effort
        if effort:
            opts.effort = effort
        if prof["budget"]:
            opts.max_budget_usd = float(prof["budget"])
        if auth["DONNA_CLAUDE_MODE"] == claude_auth.API:      # never past the day's API cap
            room = claude_auth.headroom(priority)
            opts.max_budget_usd = min(opts.max_budget_usd or room, room)
            opts.settings = claude_auth.settings(auth)        # the key, via apiKeyHelper
        if self.cli_path:
            opts.cli_path = self.cli_path
        return opts

    def _limit_retry(self, task_id: str, why: str, st: dict) -> bool:
        """The plan's limit cut the run off: resume it on the API key at once, or, when the key
        can't be used (none, refused, today's cap spent), when the plan resets. A run stopped at
        the API cap (rt.capped) also waits for the reset."""
        rt = self._rt.get(task_id)
        if rt is None or rt.cancelled or self._closed:
            return False
        if (self.store.get(task_id) or {}).get("state") in FINAL:
            return False
        capped = rt.capped
        n = self._limit_counts.get(task_id, 0)
        res = st.get("result")
        # Claude's own refusal is its result; a task that ran out of turns or budget is
        # not "Claude is out", even if its last words talk about an API key.
        own = (getattr(res, "result", "") or "") if res is not None else ""
        if getattr(res, "subtype", "") in ("error_max_turns", "error_max_budget_usd"):
            own = ""
        out = "" if rt.codex else engine.claude_out(error=own)
        if out and engine.failover_on() and n < 6 and self._codex_ready() \
                and not self._codex_blocked(task_id):       # Codex already refused this task
            # Claude is out: carry on on Codex in a moment, not at the reset.
            try:
                engine.flip_to_codex(out, source=f"task {task_id}")
            except Exception as e:
                log.warning("engine flip failed: %s", e)
            if self._codex_for(task_id):    # only if it really switched (not forced to Claude)
                self._limit_counts[task_id] = n + 1
                self._log(task_id, "limit_retry", n=n + 1, delay=2, engine="codex", why=why[:300])
                self._set(task_id, state="queued", last_update="Claude is out; continuing on Codex")
                st["retry"], st["retry_prompt"] = 2.0, prompts.LIMIT_RESUME_PROMPT
                return True
        if rt.codex:
            from . import codex_engine
            if n >= 6:
                return False
            if codex_engine.codex_out(why) and self._claude_usable(rt):
                # Codex itself is out (its limit, a lost login) but Claude can run now (the plan,
                # or the API key while the plan is limited): carry on on Claude in a moment. Only
                # this task stays off Codex until its reset; the engine state is left alone.
                until = codex_engine.reset_time(why) or time.time() + claude_auth.DEFAULT_HOLD
                self._no_codex_until[task_id] = until
                self._limit_counts[task_id] = n + 1
                self._log(task_id, "limit_retry", n=n + 1, delay=2, engine="claude", why=why[:300],
                          no_codex_until=round(until))
                self._set(task_id, state="queued", last_update="Codex is out; continuing on Claude")
                st["retry"], st["retry_prompt"] = 2.0, prompts.LIMIT_RESUME_PROMPT
                return True
            # Codex itself failed (CodexClient marks is_error only with no final answer):
            # park, never fail. A limit waits an hour (or the next engine switch); a
            # dropped stream or a 5xx is tried again in a few minutes.
            limited = codex_engine.codex_out(why) or bool(engine.claude_out(error=why))
            self._limit_counts[task_id] = n + 1
            delay = claude_auth.DEFAULT_HOLD if limited else 180.0 * (n + 1)
            self._held[task_id] = time.time()
            st["held"] = True
            note = ("Claude and Codex are both at their limits; resuming when one is back"
                    if limited else "Codex hiccuped; trying again in a few minutes")
            self._log(task_id, "limit_retry", n=n + 1, delay=round(delay), engine="none", why=why[:300])
            self._set(task_id, state="queued", last_update=note)
            st["retry"], st["retry_prompt"] = delay, prompts.LIMIT_RESUME_PROMPT
            return True
        if not capped and (rt.auth != claude_auth.PLAN or not claude_auth.is_limit(why, error=True)):
            if out and self._codex_blocked(task_id) and n < 6:
                # Claude refused too (a login, the key, its spend limit: not the plan's limit,
                # which the path below handles) and Codex already refused this task: both are
                # out, so park like the Codex branch does instead of failing.
                self._limit_counts[task_id] = n + 1
                delay = claude_auth.DEFAULT_HOLD
                self._held[task_id] = time.time()
                st["held"] = True
                self._log(task_id, "limit_retry", n=n + 1, delay=round(delay), engine="none",
                          why=why[:300])
                self._set(task_id, state="queued",
                          last_update="Claude and Codex are both out; resuming when one is back")
                st["retry"], st["retry_prompt"] = delay, prompts.LIMIT_RESUME_PROMPT
                return True
            return False
        if rt.limit_waits >= 4 or n >= 10:
            return False
        rt.limit_waits += 1
        self._limit_counts[task_id] = n + 1
        if capped:
            why = claude_auth.status().get("limit_text") or why
        if not capped and claude_auth.limit_hit(why, source=f"task {task_id}", priority=rt.priority):
            delay, note = 2.0, "Claude plan limit hit; continuing on the API key"
        else:
            until = claude_auth.status().get("until") if capped else claude_auth.reset_time(why)
            until = until if until and until > time.time() else time.time() + claude_auth.DEFAULT_HOLD
            delay = max(60.0, until - time.time() + 90)
            note = "Claude plan limit hit; resuming when it resets " + time.strftime(
                "%a %-I:%M %p", time.localtime(time.time() + delay))
            self._held[task_id] = time.time()       # resume_held() may wake it sooner
            st["held"] = True
        self._log(task_id, "limit_retry", n=rt.limit_waits, delay=round(delay), why=why[:300])
        self._set(task_id, state="queued", last_update=note)
        st["retry"], st["retry_prompt"] = delay, prompts.LIMIT_RESUME_PROMPT
        return True

    def _api_cap_check(self, task_id: str, rt, client) -> None:
        """While on the key: stop the run once today's API cap is spent (live estimate)."""
        if rt.capped or rt.auth != claude_auth.API:
            return
        if rt.live_usd < claude_auth.headroom(rt.priority):
            return
        rt.capped = True
        self._log(task_id, "api_cap", live_usd=round(rt.live_usd, 3))
        if client is not None:
            fut = asyncio.ensure_future(client.interrupt())
            fut.add_done_callback(lambda f: f.cancelled() or f.exception())

    def resume_held(self, why: str = "") -> list:
        """Wake the tasks parked until a limit resets (the engine switched:
        Codex can take them now, or Claude is back). Thread-safe."""
        woke = []
        for task_id in list(self._held):
            if self._held.pop(task_id, None) is None:
                continue
            woke.append(task_id)
        if woke:
            self._call_soon(lambda ids=list(woke), w=why: self._wake(ids, w))
        return woke

    def _wake(self, ids: list, why: str) -> None:
        """resume_held's work, on the task loop."""
        for task_id in ids:
            t = self.store.get(task_id)
            rt = self._rt.get(task_id)
            if not t or t["state"] != "queued" or (rt and (rt.cancelled or (
                    rt.atask is not None and not rt.atask.done()))):
                continue
            self._log(task_id, "resume_held", why=why[:200])
            self._set(task_id, last_update="Resuming now (" + (why or "engine switched")[:80] + ")")
            self._launch(task_id, prompts.LIMIT_RESUME_PROMPT, resume=bool(t["session_id"]))

    # ------------------------------------------------------------ pacing
    def _paced(self, t: dict) -> bool:
        try:
            return pacing.paced_task(t)
        except Exception as e:
            log.warning("pacing: can't tell if %s is paced: %s", (t or {}).get("id"), e)
            return False

    async def _pace_start(self, task_id: str, t: dict, rt) -> bool:
        """The engine a paced task's run starts on (True = Codex): its session's
        own engine while that has room this hour, else the other one, else wait
        for the next hour. Codex only when it can run here at all."""
        sid = t.get("session_id") or ""
        current = ("codex" if sid.startswith("codex:") else "claude") if sid else \
            ("codex" if rt.codex else "claude")
        codex_ok = engine.failover_on() and self._codex_ready() and not self._codex_blocked(task_id) \
            and not (self._client_factory is not None and self._codex_factory is None)
        waited = False
        while True:
            pick = await asyncio.to_thread(pacing.pick_for_task, current)
            if pick == "codex" and not codex_ok:
                pick = "claude" if await asyncio.to_thread(pacing.has_room, "claude") else ""
            if pick or rt.cancelled or self._closed:
                break
            await self._pace_sleep(task_id, rt, current)
            waited = True
        if waited and pick:
            self._set(task_id, last_update="Working")
        if pick and pick != current:
            self._log(task_id, "pace_engine", engine=pick, was=current)
        return pick == "codex" if pick else rt.codex

    async def _pace_sleep(self, task_id: str, rt, name: str) -> None:
        """Wait for the next hour's slice with the task's slot given back."""
        t = self.store.get(task_id) or {}
        slot = self._slot(t.get("person_id"))
        until = pacing.next_hour() + 60
        self._log(task_id, "pace_wait", engine=name, until=round(until))
        self._set(task_id, last_update=f"Paced: this hour's {name.title()} share is used; "
                  "carrying on about " + time.strftime("%-I:%M %p", time.localtime(until)))
        if rt.holding_slot:
            rt.holding_slot = False
            slot.release()
        while time.time() < until and not rt.cancelled and not self._closed:
            await asyncio.sleep(max(0.0, min(self.pace_poll, until - time.time())))
        if not rt.cancelled and not self._closed:
            await slot.acquire()
            rt.holding_slot = True

    def _codex_ready(self) -> bool:
        if self._codex_factory is not None:
            return True
        if self._client_factory is not None:
            return False
        from . import codex_engine
        return codex_engine.available()

    def _use_codex(self) -> bool:
        """Claude is out (engine.py): runs start on Codex."""
        if self._client_factory is not None and self._codex_factory is None:
            return False            # tests that fake Claude stay on it
        try:
            return engine.current() == engine.CODEX
        except Exception as e:
            log.warning("engine state unreadable: %s", e)
            return False

    def _codex_blocked(self, task_id: str) -> bool:
        """Codex refused this task with its own limit and hasn't reset yet."""
        return self._no_codex_until.get(task_id, 0.0) > time.time()

    def _codex_for(self, task_id: str) -> bool:
        """This task's next run goes to Codex."""
        return self._use_codex() and not self._codex_blocked(task_id)

    def _claude_usable(self, rt) -> bool:
        """Can a Claude run go now: on the API key (the plan is limited, the key is on and
        under today's cap), or on the plan when nothing says it is limited (claude_auth,
        budget, and a refusal engine.flip_to_codex noted)."""
        now = time.time()
        try:
            if claude_auth.mode(rt.priority, now) == claude_auth.API:
                return True
            cs = claude_auth.status(now)
            if cs.get("stored_mode") == claude_auth.API and float(cs.get("until") or 0) > now:
                return False        # the plan is limited and the key can't be used
            return not (engine._claude_looks_limited(now)
                        or engine.claude_refused(now, within=claude_auth.DEFAULT_HOLD))
        except Exception as e:
            log.warning("claude state unreadable: %s", e)
            return False

    def _codex_client(self, options, task_id: str):
        if self._codex_factory is not None:
            return self._codex_factory(options)
        from .codex_engine import CodexClient
        t = self.store.get(task_id) or {}
        # Writable: its own folder (cwd) and its worktrees, as isolation allows on Claude.
        roots = [w["path"] for w in t.get("worktrees") or []]
        return CodexClient.from_options(options, kind="task", add_dirs=roots,
                                        tool_timeout=self.ask_timeout + 300)

    def _handoff(self, task_id: str, t: dict, to_codex: bool) -> str:
        """What a run on the other engine needs to carry on: the brief and a
        digest of the log (the conversation itself can't move between them)."""
        events = []
        try:
            with open(os.path.join(self.logs_dir, f"{task_id}.jsonl"), encoding="utf-8") as f:
                for line in f:
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
        lines = []
        for e in events:
            ev = e.get("event")
            if ev == "text" and not e.get("sub"):
                lines.append("SAID: " + str(e.get("text") or "")[:600])
            elif ev == "tool" and not e.get("sub"):
                lines.append(f"TOOL {e.get('name')}: " + str(e.get("input") or "")[:300])
            elif ev == "prompt":
                lines.append("PROMPT: " + str(e.get("text") or "")[:400])
            elif ev in ("artifact", "progress"):
                lines.append(f"{ev.upper()}: " + str(e.get("message") or e.get("path") or "")[:200])
        digest, size = [], 0
        for ln in reversed(lines):          # the most recent steps, about 14k chars
            if size + len(ln) > 14000:
                break
            digest.append(ln)
            size += len(ln)
        digest.reverse()
        who = ("another agent (Claude), which was cut off by Claude's usage limit"
               if to_codex else "another agent (GPT on Codex) while Claude was out")
        return (f"HANDOFF: this task was started by {who}. You are continuing the SAME task. "
                "Don't redo finished work: read the folder first (PLAN.md, logs, outputs, git status "
                f"of any worktree), then carry on from the last step.\n\n"
                + prompts.first_prompt(t["brief"], t["context"])
                + "\n\nWhat it did so far (oldest first, most recent steps):\n" + "\n".join(digest)
                + "\n\nEND OF HANDOFF.")

    def _new_client(self, options):
        if self._client_factory is not None:
            return self._client_factory(options)
        from claude_agent_sdk import ClaudeSDKClient
        return ClaudeSDKClient(options=options)

    async def _run(self, task_id: str, prompt: str, resume: bool):
        t = self.store.get(task_id)
        person = t["person_id"]
        rt = self._rt[task_id]
        slot = self._slot(person)
        client = None
        st = {"final": "", "result": None}
        try:
            await slot.acquire()
            rt.holding_slot = True
            if self.store.get(task_id)["state"] == "cancelled":
                return
            self._set(task_id, state="running", last_update="Working", boot=boot_time() or None)
            self._log(task_id, "run", engine=2, resume=resume)     # engine=2: logs "notified" (watch.sh)
            if t["kind"] in isolation.SHIP_KINDS and not t["session_id"] and not t.get("worktrees"):
                await self._make_worktrees(task_id, t)
            t = self.store.get(task_id)
            rt.codex = self._codex_for(task_id)
            rt.paced = self._paced(t)
            if rt.paced:
                rt.codex = await self._pace_start(task_id, t, rt)
            sid = t.get("session_id") or ""
            if resume and sid and sid.startswith("codex:") != rt.codex:
                # The session belongs to the other engine: start fresh, handed the log.
                prompt = self._handoff(task_id, t, rt.codex) + "\n\n" + prompt
                resume = False
                self._log(task_id, "handoff", to="codex" if rt.codex else "claude", from_session=sid)
            client = await self._connect(task_id, t, resume)
            self._log(task_id, "prompt", text=prompt)
            await client.query(prompt)
            it = client.receive_messages().__aiter__()
            while True:
                await self._drain(task_id, client, it, st)
                if not await self._deliver_pending(task_id, client):
                    break
            if st.get("next") is not None:
                st["next"].cancel()
            final_text, result = st["final"], st["result"]
            if ((result is not None and result.is_error) or rt.capped) and \
                    self._limit_retry(task_id, ((result.result if result is not None else "") or final_text or ""), st):
                return
            await self._finish(task_id, result, final_text)
        except asyncio.CancelledError:
            if not self._closed and self.store.get(task_id)["state"] != "cancelled":
                self._set(task_id, state="cancelled", last_update="Cancelled")
            self._log(task_id, "cancelled", shutdown=self._closed)
        except Exception as e:
            if resume and not st.get("seen") and "No conversation found" in str(e) and not rt.cancelled:
                # Its Claude session is gone (not on this Mac any more): start over from the folder.
                self._log(task_id, "resume_lost", error=str(e)[:300])
                self._set(task_id, state="queued", session_id=None, last_update="Restarting (session lost)")
                st["restart"] = True
                return
            log.exception("task %s failed", task_id)
            self._log(task_id, "error", error=repr(e))
            self._set(task_id, state="failed", error=repr(e)[:1000], last_update="Failed")
            if (sent := await self._notify_person(person, f"\"{t['title']}\" hit an error and stopped: {str(e)[:200]}",
                                         "failed", task_id)):
                self._log(task_id, "notified", what="failed", via="inbox" if sent == "inbox" else "text")
        finally:
            nxt = st.get("next")
            if nxt is not None:
                nxt.cancel()
                nxt.add_done_callback(lambda f: f.cancelled() or f.exception())
            for fut in list(rt.approvals.values()):
                if not fut.done():
                    fut.set_result((False, "task ended"))
            client = client or rt.client       # cancelled while _connect was still starting it
            if client is not None:
                try:
                    await asyncio.wait_for(client.disconnect(), 15)
                except BaseException:
                    pass
            rt.client = None
            if rt.holding_slot:
                rt.holding_slot = False
                slot.release()
            if st.get("retry") is not None and rt.atask is not None:
                delay = st["retry"]

                def _again(_f):
                    def _go():
                        if st.get("held") and self._held.pop(task_id, None) is None:
                            return          # resume_held() already woke it
                        t2 = self.store.get(task_id)
                        if not t2 or t2["state"] in FINAL or self._closed or rt.cancelled:
                            return
                        if t2["session_id"]:
                            self._launch(task_id, st.get("retry_prompt") or prompts.LIMIT_RESUME_PROMPT,
                                         resume=True)
                        else:
                            self._launch(task_id, prompts.first_prompt(t2["brief"], t2["context"]), resume=False)
                    self.loop.call_later(delay, _go)
                rt.atask.add_done_callback(_again)
            if st.get("restart") and rt.atask is not None:
                t = self.store.get(task_id)
                again = prompts.LOST_SESSION_PROMPT + "\n\n" + prompts.first_prompt(t["brief"], t["context"])
                rt.atask.add_done_callback(lambda _f: self._launch(task_id, again, resume=False))

    async def _connect(self, task_id: str, t: dict, resume: bool):
        """Start the Claude CLI. When the machine is busy its startup can miss the SDK's
        60 s initialize deadline ("Control request timeout: initialize"); that is
        transient, so wait and start it again instead of failing the task."""
        rt = self._rt[task_id]
        for wait in self.init_retry_waits + (None,):
            opts = self._options(t, resume)
            if rt.codex:
                rt.auth = "codex"           # no API-key accounting, no API cap
                self._log(task_id, "engine", engine="codex")
                client = rt.client = self._codex_client(opts, task_id)
            else:
                client = rt.client = self._new_client(opts)
            try:
                await client.connect()
                return client
            except Exception as e:
                rt.client = None
                try:
                    await asyncio.wait_for(client.disconnect(), 15)
                except BaseException:
                    pass
                if wait is None or rt.cancelled or "Control request timeout: initialize" not in str(e):
                    raise
                self._log(task_id, "init_retry", error=str(e)[:200], wait=wait)
                await asyncio.sleep(wait)

    async def _make_worktrees(self, task_id: str, t: dict):
        """A new project task about a git repo gets its own worktree of it.
        Best effort: on failure the task runs as before (logged as worktree_error)."""
        try:
            repos = isolation.repos_for(t["brief"], t["workspace"])
        except Exception as e:
            self._log(task_id, "worktree_error", error=str(e)[:300])
            return
        made = []
        for repo in repos:
            try:
                made.append(await asyncio.to_thread(isolation.ensure_worktree, repo, task_id))
                self._log(task_id, "worktree", **made[-1])
            except Exception as e:
                self._log(task_id, "worktree_error", repo=repo, error=str(e)[:300])
        if made:
            self._set(task_id, worktrees=made)

    async def _deliver_pending(self, task_id, client, wait: bool = True) -> bool:
        """Send the person's messages that came in while the task worked. A paced
        task's message is a new turn, sent once its engine has room this hour:
        `wait` blocks until then (between turns, nothing being read); wait=False
        (from _drain, a stream read pending) leaves it queued for later."""
        pend = self.store.get(task_id)["pending_replies"]
        rt = self._rt.get(task_id)
        if not pend or (rt is not None and rt.cancelled):
            return False
        if rt is not None and rt.paced:     # a new turn: only once this hour has room
            name = "codex" if rt.codex else "claude"
            if not await asyncio.to_thread(pacing.has_room, name):
                if not wait:
                    return False
                while not await asyncio.to_thread(pacing.has_room, name) \
                        and not rt.cancelled and not self._closed:
                    await self._pace_sleep(task_id, rt, name)
                if not rt.cancelled and not self._closed:
                    self._set(task_id, last_update="Working")
            pend = self.store.get(task_id)["pending_replies"]
            if not pend or rt.cancelled or self._closed:
                return False
        self._set(task_id, pending_replies=[])
        follow = "\n\n".join(pend)
        self._log(task_id, "prompt", text=follow)
        await client.query(f"Message from the person while you were working:\n{follow}")
        return True

    async def _drain(self, task_id, client, it, st):
        """Read messages until the turn's ResultMessage has arrived AND no background
        subagents are still running. Background subagents (Agent tool with
        run_in_background) outlive the turn that started them; the CLI starts a new
        turn when they finish. If it doesn't within `bg_resume_wait`, nudge it.
        Between turns (waiting on background work), the person's messages are
        delivered right away, not after all background work ends."""
        rt = self._rt[task_id]
        need_result, after_bg, nudged = True, False, False
        last_msg = time.monotonic()
        bg_timeout = self.bg_timeout
        while True:
            if not need_result and not rt.bg:
                return
            if not need_result and await self._deliver_pending(task_id, client, wait=False):
                need_result, after_bg = True, False
                continue
            timeout = None
            if not need_result and rt.bg:
                timeout = max(0.0, min(self.reply_poll, bg_timeout - (time.monotonic() - last_msg)))
            elif need_result and after_bg and not nudged:
                timeout = self.bg_resume_wait
            # Never cancel __anext__ (that would close the SDK's message generator):
            # keep one pending read and wait on it with a timeout instead.
            if st.get("next") is None:
                st["next"] = asyncio.ensure_future(it.__anext__())
            done, _ = await asyncio.wait({st["next"]}, timeout=timeout)
            if done:
                fut, st["next"] = st["next"], None
                try:
                    msg = fut.result()
                except StopAsyncIteration:
                    return
                last_msg = time.monotonic()
            else:
                if rt.bg and time.monotonic() - last_msg < bg_timeout:
                    continue         # poll tick: look for their messages again
                if rt.bg:            # background work silent too long: stop waiting, let it check
                    self._log(task_id, "bg_timeout", tasks=list(rt.bg))
                    rt.bg.clear()
                    need_result, after_bg, nudged = True, False, True
                    await client.query("Nothing has been heard from your background tasks for a long time; "
                                       "they may have ended without reporting. Check their outputs and logs "
                                       "now, then continue the task and finish it (don't just keep waiting).")
                    continue
                nudged = True
                self._log(task_id, "nudge")
                await client.query("Your background subagents have finished (their results are above). "
                                   "Continue the task and finish it.")
                continue
            st["seen"] = True
            before = len(rt.bg)
            st["final"], res = self._handle_message(task_id, msg, st["final"], st["result"])
            if res is not st["result"]:
                st["result"] = res
                need_result, after_bg = False, False
            if before and not rt.bg and not need_result:
                need_result, after_bg = True, True     # expect the follow-up turn

    def _handle_message(self, task_id, msg, final_text, result):
        from claude_agent_sdk import (AssistantMessage, ResultMessage, SystemMessage, TextBlock,
                                      ToolUseBlock)
        rt = self._rt.get(task_id)
        if isinstance(msg, SystemMessage) and rt is not None:
            sub, data = msg.subtype, msg.data or {}
            tid_ = getattr(msg, "task_id", None) or data.get("task_id")
            if sub == "task_started" and tid_:
                rt.bg.add(tid_)
                tu = getattr(msg, "tool_use_id", None) or data.get("tool_use_id")
                rt.bg_tool[tid_] = tu
                rt.bg_owner[tid_] = rt.tool_parent.get(tu)
                self._log(task_id, "subtask_started", id=tid_, desc=getattr(msg, "description", "") or data.get("description"))
            elif sub in ("task_notification", "task_updated") and tid_:
                status = getattr(msg, "status", None) or data.get("status") or (data.get("patch") or {}).get("status")
                if status in ("completed", "failed", "stopped", "killed"):
                    rt.bg.discard(tid_)
                    self._log(task_id, "subtask_done", id=tid_, status=status)
                    # A subagent that ended takes its own background shells with it, and the
                    # CLI never reports those: stop waiting for them.
                    tu = rt.bg_tool.get(tid_)
                    orphans = [b for b in rt.bg if tu and rt.bg_owner.get(b) == tu]
                    for b in orphans:
                        rt.bg.discard(b)
                    if orphans:
                        self._log(task_id, "subtask_orphans_dropped", ids=orphans)
        if isinstance(msg, SystemMessage):
            if msg.subtype == "init":
                sid = msg.data.get("session_id")
                if sid:
                    self._set(task_id, session_id=sid)
                self._log(task_id, "init", session_id=sid, model=msg.data.get("model"),
                          api_key_source=msg.data.get("apiKeySource"),
                          tools=len(msg.data.get("tools") or []),
                          skills=msg.data.get("skills"))
        elif isinstance(msg, AssistantMessage):
            if rt is not None and rt.auth == claude_auth.API and msg.usage \
                    and (msg.message_id or id(msg)) not in rt.msg_ids:
                rt.msg_ids.add(msg.message_id or id(msg))
                rt.live_usd += claude_auth.estimate_usd(msg.model, msg.usage)
                self._api_cap_check(task_id, rt, rt.client)
            for b in msg.content:
                if isinstance(b, TextBlock) and b.text.strip():
                    if msg.parent_tool_use_id is None:
                        final_text = b.text
                    self._log(task_id, "text", text=b.text[:4000], sub=bool(msg.parent_tool_use_id))
                elif isinstance(b, ToolUseBlock):
                    if rt is not None:
                        rt.tool_parent[b.id] = msg.parent_tool_use_id
                    self._log(task_id, "tool", name=b.name,
                              input=json.dumps(b.input, default=str)[:1500], sub=bool(msg.parent_tool_use_id))
        elif isinstance(msg, ResultMessage):
            result = msg
            if msg.session_id:
                self._set(task_id, session_id=msg.session_id)
            prev = self.store.get(task_id)["cost_usd"] or 0
            self._set(task_id, cost_usd=prev + (msg.total_cost_usd or 0))
            if rt is not None and rt.auth == claude_auth.API:
                total = float(msg.total_cost_usd or 0)      # cumulative for this CLI run
                delta = max(0.0, total - rt.api_cost_seen) if total else rt.live_usd
                rt.api_cost_seen = max(rt.api_cost_seen, total)
                rt.live_usd = 0.0
                claude_auth.spend(delta, f"task {task_id}", estimated=not total)
            self._log(task_id, "result", is_error=msg.is_error, subtype=msg.subtype, turns=msg.num_turns,
                      cost=msg.total_cost_usd, duration_ms=msg.duration_ms, result=(msg.result or "")[:4000])
        return final_text, result

    async def _pdf_artifacts(self, task_id: str):
        """Their phone reads PDFs, not .md/.txt/.html files on this Mac: give
        every such deliverable a PDF twin (unless it already has one)."""
        from ._task_pdf import html_to_pdf, markdown_file_to_pdf
        for a in list(self.store.get(task_id)["artifacts"]):
            base, ext = os.path.splitext(a)
            if ext.lower() not in (".md", ".markdown", ".txt", ".html") or not os.path.isfile(a) \
                    or os.path.exists(base + ".pdf"):
                continue
            try:
                pdf = await asyncio.to_thread(
                    (lambda: html_to_pdf(a, base + ".pdf")) if ext.lower() == ".html"
                    else (lambda: markdown_file_to_pdf(a)))
                self._add_artifact(task_id, pdf)
            except Exception as e:
                self._log(task_id, "pdf_failed", path=a, error=str(e)[:200])

    async def _finish(self, task_id: str, result, final_text: str):
        t = self.store.get(task_id)
        if t["state"] == "cancelled":
            return
        text = ((result.result if result is not None else None) or final_text or "").strip()
        is_error = bool(result is not None and result.is_error)
        # Pick up URLs and existing files mentioned in the summary as artifacts.
        for u in _URL_RE.findall(text):
            u = u.rstrip(".,;:")
            if not re.search(r"localhost|127\.0\.0\.1", u):
                self._add_artifact(task_id, u)
        for p in re.findall(r"(/(?:Users|private|tmp|var)/[^\s`'\"<>]+)", text):
            p = p.rstrip(".,;:)")
            if os.path.exists(p):
                self._add_artifact(task_id, p)
        if is_error:
            self._set(task_id, state="failed", result=text[:8000], error=(result.subtype or "error"),
                      last_update="Failed")
            if (sent := await self._notify_person(t["person_id"], f"\"{t['title']}\" failed: {text[:300] or result.subtype}",
                                         "failed", task_id)):
                self._log(task_id, "notified", what="failed", via="inbox" if sent == "inbox" else "text")
            return
        await self._pdf_artifacts(task_id)
        self._set(task_id, state="done", result=text[:8000], last_update="Done", pending_question=None)
        t = self.store.get(task_id)
        msg = text[:1200] if text else f"Done: {t['title']}"
        arts = [a for a in t["artifacts"] if a not in msg]
        if arts:
            msg += "\n" + "\n".join(arts[:6])
        if (sent := await self._notify_person(t["person_id"], msg, "done", task_id)):
            self._log(task_id, "notified", what="done", via="inbox" if sent == "inbox" else "text")
