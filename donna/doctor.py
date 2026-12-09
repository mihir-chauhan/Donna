"""`python -m donna doctor [--json] [--deps-only]`: is this Mac ready for Donna?

Checks dependencies (macOS, python, git, the Claude Code CLI and its login,
the venv's packages, Playwright's Chromium, optional BlackHole / swiftc /
ffmpeg / node), permissions it can test without prompting (Full Disk Access
for chat.db, Accessibility), and the configuration (people.json, config.json,
profiles, the repo location). Each row is required or optional; the exit
code is 1 when a required one fails. bootstrap.sh --check runs
`--deps-only` (before onboarding there is no configuration to check).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys

from . import settings as settingsmod

MIN_PY = (3, 11)
MIN_MACOS = (13, 0)
PACKAGES = ("anthropic", "claude_agent_sdk", "requests", "playwright", "pypdf",
            "numpy")
OPTIONAL_PACKAGES = ("sounddevice", "kokoro_onnx", "pyautogui", "mss")


def _run(args, timeout=15) -> tuple:
    try:
        done = subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout)
        return done.returncode, (done.stdout + done.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)


def row(name, ok, detail, required=True, fix="") -> dict:
    return {"name": name, "ok": bool(ok), "detail": str(detail)[:200],
            "required": required, "fix": fix}


# ------------------------------------------------------------ deps

def check_macos() -> dict:
    if sys.platform != "darwin":
        return row("macOS", False, f"{platform.system()} (iMessage, FaceTime, "
                   "Find My and launchd need macOS; see docs/MACOS.md)",
                   required=False)
    ver = platform.mac_ver()[0] or "0"
    parts = tuple(int(x) for x in (ver.split(".") + ["0"])[:2])
    return row("macOS", parts >= MIN_MACOS, ver,
               fix=f"macOS {MIN_MACOS[0]}+ is needed")


def check_python() -> dict:
    v = sys.version_info
    return row("python", (v.major, v.minor) >= MIN_PY,
               f"{v.major}.{v.minor}.{v.micro} ({sys.executable})",
               fix="brew install python@3.12")


def check_tool(name, required=True, fix="", version_arg="--version") -> dict:
    path = shutil.which(name)
    if not path:
        return row(name, False, "not found", required, fix)
    code, out = _run([path, version_arg])
    return row(name, code == 0, (out.splitlines() or [path])[0], required, fix)


def check_claude() -> list:
    path = shutil.which("claude") or next(
        (p for p in (os.path.expanduser("~/.local/bin/claude"),
                     "/opt/homebrew/bin/claude", "/usr/local/bin/claude")
         if os.path.exists(p)), "")
    if not path:
        return [row("claude CLI", False, "not found",
                    fix="install Claude Code: curl -fsSL "
                        "https://claude.ai/install.sh | bash")]
    code, out = _run([path, "--version"])
    rows = [row("claude CLI", code == 0, (out.splitlines() or [""])[0])]
    code, out = _run([path, "auth", "status", "--json"], timeout=20)
    try:
        info = json.loads(out) if code == 0 else {}
    except ValueError:
        info = {}
    logged = bool(info.get("loggedIn"))
    how = info.get("authMethod") or info.get("subscriptionType") or ""
    rows.append(row("claude login", logged,
                    f"logged in{(' (' + str(how) + ')') if how else ''}"
                    if logged else "not logged in",
                    fix="run `claude` once and sign in (or `claude auth login`)"))
    return rows


def check_packages() -> list:
    out = []
    missing = [p for p in PACKAGES if importlib.util.find_spec(p) is None]
    out.append(row("python packages", not missing,
                   "all installed" if not missing else
                   "missing: " + ", ".join(missing),
                   fix=".venv/bin/pip install -r requirements.txt"))
    opt = [p for p in OPTIONAL_PACKAGES if importlib.util.find_spec(p) is None]
    out.append(row("call packages", not opt, "all installed" if not opt else
                   "missing: " + ", ".join(opt), required=False,
                   fix=".venv/bin/pip install -r requirements.txt"))
    return out


def check_chromium() -> dict:
    roots = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "",
             os.path.expanduser("~/Library/Caches/ms-playwright"),
             os.path.expanduser("~/.cache/ms-playwright")]
    found = any(r and os.path.isdir(r) and any(
        n.startswith("chromium") for n in os.listdir(r)) for r in roots)
    chrome = os.path.exists("/Applications/Google Chrome.app")
    return row("Chromium (Playwright)", found or chrome,
               "playwright chromium" if found else
               "Google Chrome app" if chrome else "not installed",
               required=False,
               fix=".venv/bin/python -m playwright install chromium")


def check_blackhole() -> dict:
    found = any(os.path.exists(p) for p in (
        "/Library/Audio/Plug-Ins/HAL/BlackHole2ch.driver",
        "/Library/Audio/Plug-Ins/HAL/BlackHole16ch.driver"))
    return row("BlackHole (FaceTime audio)", found,
               "installed" if found else "not installed", required=False,
               fix="brew install blackhole-2ch blackhole-16ch (docs/CALLS.md)")


def check_swiftc() -> dict:
    code, out = _run(["xcrun", "--find", "swiftc"])
    return row("swiftc (Donna Ears helper)", code == 0,
               out.splitlines()[0] if code == 0 and out else "not found",
               required=False, fix="xcode-select --install")


def deps() -> list:
    rows = [check_macos(), check_python(),
            check_tool("git", fix="xcode-select --install"),
            *check_claude(), *check_packages(), check_chromium(),
            check_tool("ffmpeg", required=False,
                       fix="brew install ffmpeg (Instagram reels, voice notes)",
                       version_arg="-version"),
            check_tool("node", required=False,
                       fix="brew install node (only for the brightspace-mcp-server engine)"),
            check_tool("gh", required=False,
                       fix="brew install gh (deploy, GitHub issues)")]
    if sys.platform == "darwin":
        rows += [check_blackhole(), check_swiftc(),
                 check_tool("whisper-server", required=False,
                            fix="brew install whisper-cpp (calls, voice notes)",
                            version_arg="--help"),
                 check_tool("SwitchAudioSource", required=False,
                            fix="brew install switchaudio-osx (calls)",
                            version_arg="-c")]
    return rows


# ------------------------------------------------------------ permissions

def permissions() -> list:
    if sys.platform != "darwin":
        return []
    out = []
    try:
        from ajap import chatdb
        status, detail = chatdb.cached_access(max_age=0.0)
        out.append(row("Full Disk Access (Messages)", status == chatdb.OK,
                       "chat.db readable" if status == chatdb.OK else detail,
                       fix="System Settings > Privacy & Security > Full Disk "
                           "Access: add the python Donna runs"))
    except Exception as e:
        out.append(row("Full Disk Access (Messages)", False, str(e)))
    try:
        from . import _cap_findmy
        ok = bool(_cap_findmy.trusted())
        out.append(row("Accessibility", ok, "granted" if ok else "not granted",
                       required=False,
                       fix="System Settings > Privacy & Security > "
                           "Accessibility (Find My, FaceTime)"))
    except Exception as e:
        out.append(row("Accessibility", False, f"can't check: {e}",
                       required=False))
    return out


# ------------------------------------------------------------ config

def config() -> list:
    from . import persons, profile
    out = []
    repo = os.path.realpath(settingsmod.REPO)
    ws = os.path.realpath(persons.workspace_root())
    inside = repo == ws or repo.lower().startswith(ws.lower() + os.sep) or \
        ws.lower().startswith(repo.lower() + os.sep)
    out.append(row("repo location", not inside, repo,
                   fix=f"clone the repo outside {ws} (Donna's workspaces "
                       "live there), e.g. ~/src/Donna"))
    try:
        cfg = persons.load()
        names = ", ".join(f"{p['name']} ({p['id']}, {p['calendar']})"
                          for p in cfg["people"])
        out.append(row("people.json", True, f"owner {cfg['owner']}: {names}"))
        for p in cfg["people"]:
            has = bool(profile.text(p["id"]))
            out.append(row(f"profile {p['id']}", has,
                           profile.path(p["id"]) if has else "empty or missing",
                           required=False,
                           fix="edit data/donna/<id>/profile.md "
                               "(config/profile.example.md)"))
    except persons.NotConfigured as e:
        out.append(row("people.json", False, str(e),
                       fix="python -m donna onboard"))
    path = os.path.join(settingsmod.data_root(), "config.json")
    try:
        with open(path) as fh:
            json.load(fh)
        out.append(row("config.json", True, path))
    except OSError:
        out.append(row("config.json", False, "missing (defaults are used)",
                       required=False, fix="python -m donna onboard"))
    except ValueError as e:
        out.append(row("config.json", False, f"not valid JSON: {e}",
                       fix=f"fix {path}"))
    env = os.path.join(settingsmod.REPO, ".env")
    out.append(row(".env", os.path.exists(env),
                   "present" if os.path.exists(env) else "missing",
                   required=False, fix="cp .env.example .env"))
    return out


def run(deps_only: bool = False) -> list:
    rows = deps()
    if not deps_only:
        rows += permissions() + config()
    return rows


def table(rows: list) -> str:
    w = max(len(r["name"]) for r in rows) + 2
    lines = []
    for r in rows:
        mark = "ok" if r["ok"] else ("MISSING" if r["required"] else "optional")
        line = f"  {r['name']:<{w}}{mark:<10}{r['detail']}"
        if not r["ok"] and r["fix"]:
            line += f"\n  {'':<{w}}{'':<10}-> {r['fix']}"
        lines.append(line)
    return "\n".join(lines)


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="python -m donna doctor")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--deps-only", action="store_true")
    a = ap.parse_args(argv)
    rows = run(deps_only=a.deps_only)
    bad = [r for r in rows if r["required"] and not r["ok"]]
    if a.json:
        print(json.dumps({"ok": not bad, "checks": rows}, indent=1))
    else:
        print(table(rows))
        print("\n" + ("All required checks passed." if not bad else
                      f"{len(bad)} required check(s) failed: "
                      + ", ".join(r["name"] for r in bad)))
    return 1 if bad else 0
