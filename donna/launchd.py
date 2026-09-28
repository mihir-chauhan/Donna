"""Run Donna always: the daemon's per-user launchd LaunchAgent.

    python -m donna install     write <agents dir>/<prefix>.daemon.plist
                                and load it (RunAtLoad + KeepAlive)
    python -m donna uninstall   unload it and remove the plist
    python -m donna status      is it loaded / running / holding the lock

The plist comes from launchd/daemon.plist.template (launchagents.py, which
also installs the proactive loop and the task watcher: `python -m donna
agents install`). Logs go to data/donna/logs/. The daemon keeps the Mac
awake itself (caffeinate child). The interpreter launchd runs (the venv's
python) needs Full Disk Access to read ~/Library/Messages/chat.db.
"""
from __future__ import annotations

import os
import plistlib

from . import launchagents
from . import lock as lockmod

NAME = "daemon"


def __getattr__(name: str):
    if name == "LABEL":             # read on use: the prefix is a setting
        return launchagents.label(NAME)
    raise AttributeError(name)


def plist_path() -> str:
    return launchagents.plist_path(NAME)


def plist(python: str = None, root: str = None) -> dict:
    data = plistlib.loads(launchagents.render(NAME).encode())
    if python:
        data["ProgramArguments"][0] = python
    return data


def install(load: bool = True, path: str = None) -> str:
    if path:
        # An explicit file (tests, --plist): written, never loaded unless it
        # IS the real agents dir.
        directory = os.path.dirname(os.path.abspath(path))
        text = launchagents.render(NAME)
        os.makedirs(directory, exist_ok=True)
        os.makedirs(os.path.join(launchagents.settingsmod.data_root(), "logs"),
                    exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        if load and launchagents.may_load(directory) and \
                os.path.basename(path) == os.path.basename(plist_path()):
            launchagents.install([NAME], load=True, directory=directory)
        return path
    return launchagents.install([NAME], load=load)[0]


def uninstall(unload: bool = True, path: str = None) -> bool:
    if path:
        if os.path.exists(path):
            os.remove(path)
            return True
        return False
    return bool(launchagents.uninstall([NAME], unload=unload))


def status() -> dict:
    row = next(r for r in launchagents.status() if r["name"] == NAME)
    return {"label": row["label"], "installed": row["installed"],
            "loaded": row["loaded"],
            "running": lockmod.daemon_running(),
            "pid": lockmod.owner_pid() if lockmod.daemon_running() else None}
