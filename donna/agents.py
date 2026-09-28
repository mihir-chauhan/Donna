"""The launchd jobs Donna made for people (com.donna.* LaunchAgents), so
they're visible (`python -m donna status`) and a failing one gets noticed:
housekeeping texts its owner once per new failure (daemon.agents_tick).

Read-only: plists are parsed and `launchctl list <label>` is asked for the
last exit status; nothing is loaded, unloaded, changed or removed here.
"""
from __future__ import annotations

import glob
import os
import plistlib
import re
import subprocess

from . import persons

PREFIX = "com.donna."


def agents_dir() -> str:
    return os.path.expanduser(os.environ.get("DONNA_LAUNCHAGENTS_DIR")
                              or "~/Library/LaunchAgents")


def _launchctl(label: str) -> str:
    try:
        out = subprocess.run(["launchctl", "list", label], capture_output=True,
                             text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout if out.returncode == 0 else ""


def _exit_code(raw) -> int | None:
    """launchd reports a wait() status: 1024 means exit code 4; a negative
    or small non-multiple is a signal."""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    if n > 255 and n % 256 == 0:
        return n >> 8
    return n


def _own_labels() -> set:
    try:
        from . import launchagents
        return launchagents.system_labels()
    except Exception:
        return set()


def _owner(paths: list) -> str:
    """Whose job: the person whose ~/Donna/<Name>/ workspace it runs from."""
    for pid in persons.IDS:
        ws = persons.get(pid).workspace
        if any(str(p or "").startswith(ws + os.sep) for p in paths):
            return pid
    return ""


def list_agents(directory: str = None, launchctl=_launchctl) -> list:
    """[{label, path, program, loaded, pid, last_exit, person}] for every
    com.donna.* LaunchAgent."""
    out = []
    for path in sorted(glob.glob(os.path.join(directory or agents_dir(),
                                              PREFIX + "*.plist"))):
        try:
            with open(path, "rb") as fh:
                pl = plistlib.load(fh)
        except Exception:
            pl = {}
        label = pl.get("Label") or os.path.basename(path)[:-len(".plist")]
        if label in _own_labels():
            continue            # Donna's own agents (launchagents.py)
        args = list(pl.get("ProgramArguments") or [])
        program = " ".join(args) or pl.get("Program") or ""
        info = launchctl(label)
        last = re.search(r'"LastExitStatus"\s*=\s*(-?\d+)', info)
        pid = re.search(r'"PID"\s*=\s*(\d+)', info)
        out.append({
            "label": label, "path": path, "program": program,
            "loaded": bool(info),
            "pid": int(pid.group(1)) if pid else None,
            "last_exit": _exit_code(last.group(1)) if last else None,
            "person": _owner(args + [pl.get("WorkingDirectory") or "",
                                     pl.get("StandardOutPath") or ""]),
            "log": pl.get("StandardErrorPath") or pl.get("StandardOutPath")
            or ""})
    return out


def describe(agent: dict) -> str:
    state = ("running (pid %s)" % agent["pid"] if agent["pid"] else
             "not loaded" if not agent["loaded"] else
             "last exit %s" % agent["last_exit"]
             if agent["last_exit"] is not None else "loaded, not run yet")
    who = persons.get(agent["person"]).name if agent["person"] else "?"
    return f"{agent['label']} ({who}): {state} — {agent['program'][:120]}"


def failing(agents: list) -> list:
    return [a for a in agents if a["last_exit"] not in (None, 0)
            and not a["pid"]]


def log_tail(path: str, lines: int = 6) -> str:
    try:
        with open(path, errors="replace") as fh:
            return "".join(fh.readlines()[-lines:]).strip()[-800:]
    except OSError:
        return ""
