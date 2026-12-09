"""Donna's own launch agents, from launchd/*.plist.template:

    python -m donna agents install   [--only a,b] [--with-ears] [--no-load]
                                     [--dir DIR] [--prefix P] [--dry-run]
    python -m donna agents uninstall [--only a,b] [--dir DIR] [--prefix P]
    python -m donna agents status    [--dir DIR] [--prefix P]
    python -m donna agents print NAME   the rendered plist, nothing written

Agents (label = <prefix>.<name>, prefix default "com.donna"):

    daemon           python -m donna run (KeepAlive)
    proactive        python -m donna proactive tick, every 20 minutes
    proactive-brief  python -m donna proactive brief, daily at 7:40
    task-watch       donna/watch/watch.sh, every 5 minutes
    supervisor       python -m donna supervise tick, every 20 minutes
    status-digest    python -m donna digest send, every 2 hours 8:00-22:00
                     (one text with what background work did)
    ears             "Donna Ears.app", the FaceTime microphone helper
                     (needs Xcode command line tools; only with --with-ears
                     or --only ears, or `python -m donna call-setup`)

Templates are filled with the repo path (wherever it is cloned), the venv's
python, HOME, the data dir and the log dir. Plists go to
~/Library/LaunchAgents, or DONNA_LAUNCHAGENTS_DIR / --dir. Agents are
loaded with `launchctl bootstrap gui/$UID` ONLY when writing to the real
~/Library/LaunchAgents and not --no-load / --dry-run / DONNA_AGENTS_NO_LOAD=1:
a plist written anywhere else (tests, a dry run) is never loaded.

The prefix comes from --prefix, env DONNA_AGENT_PREFIX or
settings.agent_prefix. Use a different one when another Donna install
already uses com.donna.* on the same Mac.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import re
import subprocess
import sys
from xml.sax.saxutils import escape

from . import settings as settingsmod

TEMPLATE_DIR = os.path.join(settingsmod.REPO, "launchd")
CORE = ("daemon", "proactive", "proactive-brief", "task-watch", "supervisor",
        "status-digest")
ALL = CORE + ("ears",)
DEFAULT_PREFIX = "com.donna"
_PREFIX_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]$")


def real_agents_dir() -> str:
    return os.path.expanduser("~/Library/LaunchAgents")


def agents_dir() -> str:
    return os.path.expanduser(os.environ.get("DONNA_LAUNCHAGENTS_DIR")
                              or real_agents_dir())


def prefix() -> str:
    p = os.environ.get("DONNA_AGENT_PREFIX") or ""
    if not p:
        try:
            p = getattr(settingsmod.Settings.load(), "agent_prefix", "") or ""
        except Exception:
            p = ""
    p = (p or DEFAULT_PREFIX).strip().rstrip(".")
    if not _PREFIX_OK.match(p):
        raise ValueError(f"bad launch agent prefix {p!r}")
    return p


def label(name: str, pfx: str = None) -> str:
    return f"{pfx or prefix()}.{name}"


def system_labels(pfx: str = None) -> set:
    return {label(n, pfx) for n in ALL}


def plist_path(name: str, directory: str = None, pfx: str = None) -> str:
    return os.path.join(directory or agents_dir(), label(name, pfx) + ".plist")


def venv_python() -> str:
    """The repo's .venv python (bootstrap.sh makes it), else this one."""
    p = os.path.join(settingsmod.REPO, ".venv", "bin", "python")
    return p if os.path.exists(p) else sys.executable


def context(name: str, pfx: str = None) -> dict:
    from . import ears
    from . import proactive
    data = settingsmod.data_root()
    home = os.path.expanduser("~")
    path = ":".join([os.path.join(home, ".local", "bin"), "/opt/homebrew/bin",
                     "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin",
                     "/sbin"])
    extra = ""
    passthru = ["DONNA_DATA_DIR", "DONNA_WORKSPACE_ROOT", "AJAP_DATA_DIR"]
    if name == "task-watch":            # the optional nightly-job watch
        passthru = [v for v in passthru if v != "DONNA_DATA_DIR"] + [
            "DONNA_WATCH_NIGHTLY_DIR", "DONNA_WATCH_NIGHTLY_LABEL",
            "DONNA_WATCH_NIGHTLY_PERSON"]
    for var in passthru:
        if os.environ.get(var):
            extra += (f"\n    <key>{var}</key>\n    <string>"
                      f"{escape(os.environ[var])}</string>")
    return {"LABEL": label(name, pfx), "REPO": settingsmod.REPO,
            "PYTHON": venv_python(), "HOME": home, "DATA": data,
            "LOGS": os.path.join(data, "logs"), "PATH": path,
            "BRIEF_HOUR": str(proactive.BRIEF_HOUR),
            "BRIEF_MINUTE": str(proactive.BRIEF_MIN),
            "EARS_BINARY": ears.BINARY, "EARS_SOCKET": ears.SOCKET,
            "EARS_LOG": ears.LOG, "EXTRA_ENV": extra}


def render(name: str, pfx: str = None) -> str:
    """The plist text for one agent (validated as a plist)."""
    if name not in ALL:
        raise KeyError(f"no launch agent {name!r} (have: {', '.join(ALL)})")
    with open(os.path.join(TEMPLATE_DIR, f"{name}.plist.template"),
              encoding="utf-8") as fh:
        text = fh.read()
    ctx = context(name, pfx)

    def fill(m):
        key = m.group(1)
        if key not in ctx:
            raise KeyError(f"{name}.plist.template: unknown placeholder {key}")
        return ctx[key] if key == "EXTRA_ENV" else escape(ctx[key])
    out = re.sub(r"\{\{([A-Z_]+)\}\}", fill, text)
    plistlib.loads(out.encode())            # must parse
    return out


def _launchctl(*args) -> tuple:
    try:
        done = subprocess.run(["launchctl", *args], capture_output=True,
                              text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    return done.returncode, (done.stdout + done.stderr).strip()


def may_load(directory: str) -> bool:
    """Only plists in the real ~/Library/LaunchAgents are ever loaded."""
    if os.environ.get("DONNA_AGENTS_NO_LOAD") == "1":
        return False
    return os.path.realpath(directory) == os.path.realpath(real_agents_dir())


def _dirs_for(name: str) -> list:
    data = settingsmod.data_root()
    out = [os.path.join(data, "logs")]
    if name.startswith("proactive"):
        out.append(os.path.join(data, "proactive"))
    if name == "task-watch":
        out.append(os.path.join(data, "watch"))
    if name in ("supervisor", "status-digest"):
        out.append(os.path.join(data, "supervision"))
    return out


def foreign(path: str, text: str) -> bool:
    """An existing plist at our label that another install wrote (another
    clone, or the original install sharing the com.donna prefix): not the
    same content and not pointing at this repo."""
    try:
        with open(path, encoding="utf-8") as fh:
            old = fh.read()
    except (OSError, UnicodeDecodeError):
        return False
    repo = settingsmod.REPO.rstrip("/")
    mine = re.search(re.escape(repo) + r"(?=[/<\"\s]|$)", old) is not None
    return old != text and not mine


def install(names=None, load: bool = True, directory: str = None,
            pfx: str = None, dry_run: bool = False, force: bool = False) -> list:
    """Write (and, in the real LaunchAgents dir, load) the agents. Returns
    the plist paths. dry_run: render and validate only. Refuses (before
    writing anything) to replace another install's agent unless force."""
    names = list(names or CORE)
    directory = directory or agents_dir()
    if not force:
        taken = [plist_path(n, directory, pfx) for n in names if n != "ears"
                 and foreign(plist_path(n, directory, pfx), render(n, pfx))]
        if "ears" in names:             # one helper per Mac user
            from . import ears
            why = ears.held_by_other(plist_path("ears", directory, pfx))
            if why:
                raise RuntimeError(ears.refusal(why))
        if taken:
            raise RuntimeError(
                "another Donna install already uses " + ", ".join(
                    os.path.basename(t)[:-6] for t in taken) +
                ". Pick another label prefix (agent_prefix in data/donna/"
                "config.json or DONNA_AGENT_PREFIX), or --force to take them over.")
    out = []
    for name in names:
        text = render(name, pfx)
        path = plist_path(name, directory, pfx)
        out.append(path)
        if dry_run:
            continue
        if name == "ears":
            from . import ears
            ears.claim(path, take_over=force)   # one helper per Mac user
            ears.build()
        for d in _dirs_for(name):
            os.makedirs(d, exist_ok=True)
        os.makedirs(directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
        if load and may_load(directory):
            dom = f"gui/{os.getuid()}"
            _launchctl("bootout", f"{dom}/{label(name, pfx)}")
            code, msg = _launchctl("bootstrap", dom, path)
            if code != 0:
                raise RuntimeError(f"launchctl bootstrap {path} failed: {msg}")
    return out


def uninstall(names=None, unload: bool = True, directory: str = None,
              pfx: str = None, force: bool = False) -> list:
    """Unload (real dir only) and remove the agents. Returns removed paths.
    Another install's agents at the same labels are left alone (force
    removes them too)."""
    names = list(names or ALL)
    directory = directory or agents_dir()
    removed = []
    for name in names:
        path = plist_path(name, directory, pfx)
        if not force and os.path.exists(path):
            if name == "ears":
                from . import ears
                if ears.held_by_other(path):
                    continue
            elif foreign(path, render(name, pfx)):
                continue
        if unload and may_load(directory):
            _launchctl("bootout", f"gui/{os.getuid()}/{label(name, pfx)}")
        if os.path.exists(path):
            os.remove(path)
            removed.append(path)
    return removed


def status(directory: str = None, pfx: str = None) -> list:
    directory = directory or agents_dir()
    rows = []
    for name in ALL:
        path = plist_path(name, directory, pfx)
        loaded = False
        if may_load(directory):
            code, _ = _launchctl("print", f"gui/{os.getuid()}/{label(name, pfx)}")
            loaded = code == 0
        rows.append({"name": name, "label": label(name, pfx), "path": path,
                     "installed": os.path.exists(path), "loaded": loaded})
    return rows


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="python -m donna agents")
    ap.add_argument("action", choices=["install", "uninstall", "status",
                                       "print"])
    ap.add_argument("name", nargs="?", default="")
    ap.add_argument("--only", default="", help="comma-separated agent names")
    ap.add_argument("--with-ears", action="store_true")
    ap.add_argument("--no-load", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--dir", default="", help="write plists here instead "
                    "(never loaded)")
    ap.add_argument("--prefix", default="")
    ap.add_argument("--force", action="store_true",
                    help="replace agents another install wrote")
    a = ap.parse_args(argv)
    pfx = a.prefix or None
    directory = os.path.expanduser(a.dir) if a.dir else None
    names = [n.strip() for n in a.only.split(",") if n.strip()] or None
    if a.action in ("install", "uninstall") and names is None and \
            a.action == "install":
        names = list(CORE) + (["ears"] if a.with_ears else [])
    for n in names or []:
        if n not in ALL:
            print(f"unknown agent {n!r} (have: {', '.join(ALL)})")
            return 2
    try:
        if a.action == "print":
            print(render(a.name or "daemon", pfx), end="")
            return 0
        if a.action == "install":
            paths = install(names, load=not a.no_load, directory=directory,
                            pfx=pfx, dry_run=a.dry_run, force=a.force)
            loads = (not a.no_load and not a.dry_run
                     and may_load(directory or agents_dir()))
            verb = ("would write" if a.dry_run else
                    "installed + loaded" if loads else "written (not loaded)")
            for p in paths:
                print(f"{verb}: {p}")
            return 0
        if a.action == "uninstall":
            for p in uninstall(names, directory=directory, pfx=pfx,
                               force=a.force):
                print(f"removed: {p}")
            return 0
        for r in status(directory, pfx):
            print(f"{r['label']:<36} {'installed' if r['installed'] else 'missing':<10}"
                  f"{'loaded' if r['loaded'] else ''}  {r['path']}")
        return 0
    except (OSError, RuntimeError, ValueError, KeyError) as e:
        print(f"error: {e}")
        return 1
