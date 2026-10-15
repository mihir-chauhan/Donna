"""Folders Donna never reads, lists, indexes or sends: private data.

The list is settings.private_paths in data/donna/config.json (for example
another app's encrypted data dir, ["~/Vault/data", "~/Vault/runtime"]),
plus DONNA_PRIVATE_DIRS (colon-separated) from the environment. Empty by
default. A sibling folder (say ~/Vault/app, the code) stays open.

Used by the task gate (_task_isolation.check_tool), the chat brain's
PreToolUse hook, the notes indexer and send_file. This is a seatbelt like
the rm guard, not a sandbox: it matches paths and path-like text in tool
inputs, so an obfuscated shell command can slip past.
"""

from __future__ import annotations

import os
import re

def _configured() -> list[str]:
    try:
        from . import settings
        return [str(d) for d in (settings.Settings.load().private_paths or [])]
    except Exception:
        return []


def private_dirs() -> list[str]:
    raw = [d for d in os.environ.get("DONNA_PRIVATE_DIRS", "").split(":")]
    out = []
    for d in raw + _configured():
        d = d.strip()
        if d:
            p = os.path.realpath(os.path.expanduser(d))
            if p not in out:
                out.append(p)
    return out


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(p)).lower()   # APFS is case-insensitive


def is_private(path: str, cwd: str | None = None) -> bool:
    if not path:
        return False
    p = os.path.expanduser(str(path))
    if not os.path.isabs(p):
        p = os.path.join(cwd or os.getcwd(), p)
    n = _norm(p)
    return any(n == _norm(d) or n.startswith(_norm(d) + os.sep) for d in private_dirs())


def _text_patterns() -> list[tuple[re.Pattern, str]]:
    """Each private dir as it may appear inside a shell command or a glob:
    ~/X, $HOME/X, ${HOME}/X, /Users/me/X, or just the last two path parts."""
    home = os.path.realpath(os.path.expanduser("~"))
    pats = []
    for d in private_dirs():
        rel = os.path.relpath(d, home) if d.startswith(home + os.sep) else d.lstrip("/")
        parts = [re.escape(x) for x in rel.split(os.sep) if x]
        tail = parts[-2:] if len(parts) >= 2 else parts
        # "Vault/data" with any run of slashes or ./ between parts
        pats.append((re.compile(r"(?<![\w.-])" + r"(?:/+(?:\./+)*)".join(tail) + r"(?![\w.-])", re.I),
                     os.path.join("~", rel) if d.startswith(home + os.sep) else d))
    return pats


REASON = ("{path} is private data (settings.private_paths). Donna and her tasks never read, list, "
          "search, copy or send anything in it. Work on the app that owns it is code-only, and "
          "tests use synthetic data in a temp dir.")


def prompt_note() -> str:
    """The line task prompts get ("" when nothing is private)."""
    home = os.path.realpath(os.path.expanduser("~"))
    dirs = [("~" + d[len(home):]) if d.startswith(home + os.sep) else d
            for d in private_dirs()]
    if not dirs:
        return ""
    return ("\nPrivate: " + ", ".join(dirs) + " are off-limits: never read, list, search or send "
            "them. Work on the app that owns them is code-only; test with synthetic data in a temp dir.")


def check(name: str, tin: dict | None, cwd: str | None = None) -> str | None:
    """Why this tool call is refused (None = fine)."""
    tin = tin or {}
    cwd = cwd or os.getcwd()
    # Path-valued fields (Read/Write/Edit/Glob/Grep/NotebookEdit and most MCP file tools).
    for key in ("file_path", "path", "notebook_path", "directory", "dir", "folder", "cwd"):
        v = tin.get(key)
        if isinstance(v, str) and is_private(v, cwd):
            return REASON.format(path=v)
    if name in ("Glob", "Grep"):
        base = str(tin.get("path") or cwd)
        for key in ("pattern", "glob"):
            v = tin.get(key)
            if isinstance(v, str) and v and not v.startswith("*") and is_private(os.path.join(base, v), cwd):
                return REASON.format(path=os.path.join(base, v))
    # A shell command that names a private dir, or runs inside one. (Only the
    # command is scanned: file contents being written may mention the path.)
    if name == "Bash":
        if is_private(cwd, cwd):
            return REASON.format(path=cwd)
        cmd = str(tin.get("command") or "")
        low = cmd.lower()
        for d in private_dirs():
            if d.lower() in low:
                return REASON.format(path=d)
        for pat, label in _text_patterns():
            if pat.search(cmd):
                return REASON.format(path=label)
    return None
