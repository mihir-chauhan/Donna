"""Hot deploys: new Donna code goes live in the running daemon without a
restart, and without touching running tasks, AJAP or sign-ins.

The daemon's modules come in two layers:

  * FRONT: how a text is read, understood and answered (daemon, brain,
    tools, voice, attachments, capabilities, ...). These are reloaded in
    place with importlib.reload while the daemon runs. The live `Donna`
    object is moved onto the new class, so the next poll, turn or reminder
    runs the new code.
  * CORE: everything with live state that must not be swapped: the task
    engine (tasks.py and its running Claude sessions), AJAP (ajap_host,
    ajap_ops, ajap/*), sign-in flows (signin.py), the KB, Messages IO and
    the owner lock. A deploy that changes one of these is picked up by a
    restart at the first moment the daemon is idle (daemon.idle_reason);
    launchd brings it back and tasks resume from their saved sessions.

A reload runs only while no turn is in flight (Gate: turns hold it shared,
the reload takes it exclusively) and is all-or-nothing: if any module fails
to reload, every module reloaded so far gets its old namespace back.

The deploy CLI (deploy.py) talks to the daemon through files in
<data>/deploy/: it writes request.json; the daemon answers with
result-<id>.json and keeps live.json (pid, what's loaded, what waits for a
restart) up to date.
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager

log = logging.getLogger("donna.hotreload")

# Reload order: a module comes after the FRONT modules it imports.
FRONT = (
    "donna.settings", "donna.persons", "donna.profile", "donna.insights", "donna.llm", "donna.style",
    "donna.voice", "donna.attachments", "donna.reflect",
    "donna._task_prompts", "donna._task_pdf", "donna.agents",
    "donna._cap_web", "donna._cap_notes", "donna._cap_outlook_web",
    "donna._cap_login", "donna._cap_msgraph", "donna._cap_google",
    "donna._cap_brightspace", "donna._cap_brightspace_mcp",
    "donna._cap_findmy", "donna._cap_local", "donna._cap_signals", "donna.migrate",
    "donna.capabilities",
    "donna._ajap_tools",
    "donna.taskctx", "donna.tools", "donna.brain", "donna.quiet",
    "donna.supervise",
    "donna.proactive",
    "donna.morning",
    "donna.daemon",
)
# Never loaded by the daemon (CLIs, simulators): a change needs nothing.
NOT_LOADED = (
    "donna.__main__", "donna.deploy", "donna.sim", "donna.sim_e2e",
    "donna._sim_ajap", "donna._sim_sso", "donna.onboard", "donna.doctor",
    "donna.launchagents",
)
_LOCK_TYPES = (type(threading.Lock()), type(threading.RLock()))


def module_for(path: str) -> str | None:
    """Repo-relative file path -> dotted module name (None: not Python)."""
    if not path.endswith(".py"):
        return None
    mod = path[:-3].replace("/", ".")
    return mod[: -len(".__init__")] if mod.endswith(".__init__") else mod


def classify(paths) -> dict:
    """Changed files -> {"hot": [modules], "core": [files], "none": [files]}.
    hot: reloaded live. core: needs the idle restart. none: nothing for the
    running daemon (tests, docs, the extension, CLIs)."""
    hot, core, none = set(), [], []
    for p in paths:
        mod = module_for(p)
        if mod in FRONT:
            hot.add(mod)
        elif mod and (mod.startswith("donna.") or mod == "donna") \
                and mod not in NOT_LOADED:
            core.append(p)
        elif mod and (mod.startswith("ajap.") or mod == "ajap"):
            core.append(p)
        else:
            none.append(p)
    return {"hot": [m for m in FRONT if m in hot], "core": sorted(core),
            "none": sorted(none)}


class Gate:
    """Readers/writer gate. Turns and polls hold it shared (re-entrant per
    thread); a reload holds it exclusively, so it never runs mid-turn. A
    waiting writer holds back new readers, but only for `timeout` seconds:
    then it gives up and tries again later."""

    def __init__(self):
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting = 0
        self._local = threading.local()

    @contextmanager
    def shared(self):
        depth = getattr(self._local, "depth", 0)
        if depth:
            self._local.depth = depth + 1
            try:
                yield
            finally:
                self._local.depth -= 1
            return
        with self._cond:
            while self._writer or self._waiting:
                self._cond.wait()
            self._readers += 1
        self._local.depth = 1
        try:
            yield
        finally:
            self._local.depth = 0
            with self._cond:
                self._readers -= 1
                self._cond.notify_all()

    def acquire(self, timeout: float) -> bool:
        """Exclusive. False (and nothing held) when turns are still going
        after `timeout` seconds."""
        end = time.monotonic() + timeout
        with self._cond:
            self._waiting += 1
            try:
                while self._writer or self._readers:
                    left = end - time.monotonic()
                    if left <= 0:
                        return False
                    self._cond.wait(left)
                self._writer = True
                return True
            finally:
                self._waiting -= 1
                self._cond.notify_all()

    def release(self) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()

    @property
    def busy(self) -> int:
        return self._readers


def reload_modules(names, order=FRONT) -> list:
    """importlib.reload each (already imported) module, in FRONT order.
    Locks at module level keep their identity (a task may hold one). All or
    nothing: on any error every module gets its old namespace back and the
    error is raised. Returns the modules reloaded."""
    order = [m for m in order if m in set(names)]
    saved, done = {}, []
    try:
        for name in order:
            mod = sys.modules.get(name)
            if mod is None:
                continue            # not imported yet: first use loads it new
            old = dict(mod.__dict__)
            saved[name] = old
            importlib.reload(mod)
            keep = set(getattr(mod, "_HOT_KEEP", ())) | {
                k for k, v in old.items() if isinstance(v, _LOCK_TYPES)}
            for k in keep:
                if k in old and k in mod.__dict__:
                    mod.__dict__[k] = old[k]
            done.append(name)
    except BaseException:
        for name, old in saved.items():
            mod = sys.modules.get(name)
            if mod is not None:
                mod.__dict__.clear()
                mod.__dict__.update(old)
        raise
    return done


def swap_class(obj) -> bool:
    """Move a live object onto the current version of its class (same
    module, same name) after that module was reloaded."""
    cls = type(obj)
    mod = sys.modules.get(cls.__module__)
    new = getattr(mod, cls.__qualname__, None) if mod else None
    if new is None or new is cls or not isinstance(new, type):
        return False
    obj.__class__ = new
    return True


# ------------------------------------------------------------ control files
def control_dir(root: str) -> str:
    d = os.path.join(root, "deploy")
    os.makedirs(d, exist_ok=True)
    return d


def write_json(path: str, data: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=1, default=str)
    os.replace(tmp, path)


def read_json(path: str) -> dict | None:
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def request_path(root: str) -> str:
    return os.path.join(control_dir(root), "request.json")


def result_path(root: str, rid: str) -> str:
    return os.path.join(control_dir(root), f"result-{rid}.json")


def live_path(root: str) -> str:
    return os.path.join(control_dir(root), "live.json")


def log_deploy(root: str, entry: dict) -> None:
    with open(os.path.join(control_dir(root), "deploys.jsonl"), "a") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")
