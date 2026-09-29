"""Task isolation, borrowed from Firstmate (github.com/kunchenguid/firstmate).

Scout vs ship: `project` tasks ship (change code, push, deploy). Every other
kind (research, general, deck) is a scout: it may write only inside its own
task folder (plus temp dirs and Claude's memory), and the shipping commands
(push, PRs, deploy, launchd/cron changes) are denied.

Worktrees: a new project task whose brief names a git repo (Donna's own code,
the checkout she runs from, or any repo path outside the person's workspace)
gets its own worktree `<repo>-task-<id>` on branch `task/<id>`, so two tasks
never edit the same checkout. The prod checkout (the one Donna runs from,
on `main`; settings.prod_repo) is never edited in place by any task.

Guardrails for every task (tasks run with permissions bypassed, so these are
the only brakes): a recursive `rm` may not hit something broad (home or a
folder straight under it, a folder holding the task folder, a prod checkout,
a system dir), and the live credentials inside a prod checkout (secrets/,
tokens/, .env) are not edited by hand.

Everything here is plain functions: the gate hook in tasks.py calls
`check_tool` on every tool call; `repos_for` / `ensure_worktree` run once
when a new project task starts.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess

from . import private_paths

log = logging.getLogger("donna.tasks")

SHIP_KINDS = ("project",)
def _prod() -> str:
    if os.environ.get("DONNA_AJAP_REPO"):
        return os.path.expanduser(os.environ["DONNA_AJAP_REPO"])
    from . import settings
    return settings.prod_repo()


AJAP_REPO = _prod()          # Donna's own code (bundles ajap/)
# Prod checkouts no task edits in place, and the parts of them that are
# runtime data (live DBs, sessions) rather than code.
PROD_REPOS = {AJAP_REPO: ("data/", ".venv/", ".beads/")}

# A brief that means "change Donna's / AJAP's own code".
_AJAP_HINT = re.compile(
    r"\bAJAP'?s?\s+(?:code|codebase|repo|source)\b"
    r"|\bDonna'?s\s+(?:own\s+)?(?:code|codebase|repo|source|dispatcher|task\s+(?:engine|dispatcher|runner)"
    r"|daemon|brain|tools?|prompts?)\b"
    r"|\bstart_task\b|\bdonna/[\w/]+\.py\b", re.I)
_PATH = re.compile(r"(?<![\w.:/~-])(?:~|/[\w.\-]+)(?:/[\w.\-]+)+")      # absolute or ~ paths, not URLs

WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
_SCOUT_OK = ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders",
             os.path.expanduser("~/.claude/projects"))
# Shipping from a scout: push, PRs/releases/repos, Donna deploys, launchd and cron changes.
_SHIP_CMD = re.compile(
    r"\bgit\b[^;&|\n]*\bpush\b"
    r"|\bgh\s+(?:pr\s+(?:create|merge)|repo\s+create|release\s+create)\b"
    r"|-m\s+donna\s+deploy\b"
    r"|\blaunchctl\s+(?:load|unload|bootstrap|bootout|kickstart|enable|disable|remove|submit)\b"
    r"|\bcrontab\s+(?!-l\b)\S"
    r"|\bbrew\s+services\s+(?:start|restart)\b")

# Same shape as scripts/precommit_check.py SECRET_PATHS: live credentials.
_SECRET_PATH = re.compile(r"(^|/)(secrets|tokens)/|(^|/)\.env$")
_OPS = ";|&()<>\n"                              # shell operators, as their own tokens
_CMD_PREFIX = ("sudo", "env", "command", "exec", "time", "nohup", "then", "do", "else", "elif", "!", "{")
_SHELLS = ("bash", "sh", "zsh")
_HEREDOC = re.compile(r"(<<-?\s*(['\"]?)(\w+)\2[^\n]*)\n.*?\n[ \t]*\3[ \t]*(?=\n|$)", re.S)
_HOME_VAR = re.compile(r"\$HOME\b|\$\{HOME\}")
_GLOB = re.compile(r"[*?\[]")

def mode(kind: str) -> str:
    return "ship" if kind in SHIP_KINDS else "scout"


def _real(path: str, cwd: str) -> str:
    p = os.path.expanduser(str(path))
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.realpath(p)


def _under(path: str, root: str) -> bool:
    root = os.path.realpath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def check_tool(kind: str, name: str, tin: dict, folder: str, cwd: str | None = None,
               worktrees: list | None = None) -> str | None:
    """Why this tool call is not allowed for the task (None = fine)."""
    tin = tin or {}
    why = private_paths.check(name, tin, cwd or folder)
    if why:
        return why
    if name in WRITE_TOOLS:
        raw = tin.get("file_path") or tin.get("notebook_path") or ""
        if not raw:
            return None
        p = _real(raw, cwd or folder)
        for repo, data in PROD_REPOS.items():
            if _under(p, repo) and _SECRET_PATH.search(os.path.relpath(p, os.path.realpath(repo))):
                return (f"{p} holds live credentials and is not edited by hand. Leave it alone; if a key "
                        "really has to change, say which one in your final summary.")
            if _under(p, repo) and not any(_under(p, os.path.join(repo, d)) for d in data):
                wt = next((w["path"] for w in worktrees or [] if w.get("repo") == repo), None)
                return (f"{repo} is prod (branch main) and is never edited in place. "
                        + (f"Make this change in your worktree {wt} instead (same relative path)."
                           if wt else "Make code changes in a git worktree on a branch off origin/main "
                                      "(see CONTRIBUTING.md), then deploy."))
        if mode(kind) == "scout" and not any(_under(p, r) for r in (folder, *_SCOUT_OK)):
            return (f"This is a read-only scout task ({kind}): write only inside your task folder "
                    f"{folder}. Put the file there, or, if something elsewhere needs changing, say "
                    "exactly what in your final summary so Donna can start a project task to ship it.")
    elif name == "Bash":
        cmd = str(tin.get("command") or "")
        try:
            why = _broad_rm(cmd, folder, cwd or folder, worktrees)
        except Exception as e:      # a parser bug must not block work
            log.warning("rm guard error: %s", e)
            why = None
        if why:
            return why
        if mode(kind) == "scout" and _SHIP_CMD.search(cmd):
            return (f"This is a read-only scout task ({kind}): pushing, PRs, deploys and launchd/cron "
                    "changes are for project tasks. Describe what should ship in your final summary "
                    "instead; Donna can start a project task for it.")
    return None


# ------------------------------------------------------------ recursive rm
def _no_comments(cmd: str) -> str:
    """The shell text without its `#` comments (a `#` inside quotes, or in
    the middle of a word, is not one). Newlines stay."""
    out, quote, i, n = [], "", 0, len(cmd)
    while i < n:
        c = cmd[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(c)
                i += 1
                c = cmd[i]
            elif c == quote:
                quote = ""
        elif c == "\\" and i + 1 < n:
            out.append(c)
            i += 1
            c = cmd[i]
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or cmd[i - 1] in " \t" + _OPS):
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _segments(cmd: str, cwd: str):
    """(words, cwd) for each simple command in a shell line: quotes respected,
    redirections, comments and heredoc bodies dropped, `cd` followed (and
    forgotten again when its subshell closes)."""
    text = _no_comments(_HEREDOC.sub(r"\1", cmd.replace("\\\n", "")))
    lex = shlex.shlex(text, posix=True, punctuation_chars=_OPS)
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    home = os.path.expanduser("~")
    words: list[str] = []
    stack: list[str] = []                           # cwd outside each open subshell
    dirs: list[str] = []                            # pushd
    prev = cwd                                      # cd -
    skip = False

    def flush():
        nonlocal words, cwd, prev
        w, words = words, []
        while w and (w[0] in _CMD_PREFIX or w[0].startswith("-") or re.match(r"^\w+=", w[0])):
            w = w[2:] if w[0] in ("-u", "-g") else w[1:]    # sudo -n -u root, env A=1, then, do ...
        if w and w[0] == "popd":
            cwd = dirs.pop() if dirs else cwd
            return None
        if w and w[0] in ("cd", "pushd"):
            if w[0] == "pushd":
                dirs.append(cwd)
            was = cwd
            if len(w) == 1:
                cwd = home
            elif w[1] == "-":
                cwd = prev
            elif "$" not in w[1] and "`" not in w[1]:
                cwd = _real(w[1], cwd)
            prev = was
            return None
        return (w, cwd) if w else None

    try:
        for tok in lex:
            if tok and not tok.strip(_OPS):         # an operator
                redirect = "<" in tok or ">" in tok
                if redirect and words and words[-1].isdigit():
                    words.pop()                     # its fd; its file is the next word
                if not redirect or tok.strip("<>&"):
                    seg = flush()
                    if seg:
                        yield seg
                for ch in tok:
                    if ch == "(":
                        stack.append(cwd)
                    elif ch == ")" and stack:
                        cwd = stack.pop()
                skip = redirect
            elif skip:
                skip = False
            else:
                words.append(_HOME_VAR.sub(home, tok))
    except ValueError:                              # unbalanced quotes: judge what was read
        pass
    seg = flush()
    if seg:
        yield seg


def _rm_targets(cmd: str, cwd: str, depth: int = 0) -> list[str]:
    """Resolved targets of every recursive `rm` in a shell command. A bare
    glob (`dir/*`) counts as the directory it empties; one that names part
    of it (`dir/foo-*`) counts as one thing inside; whatever follows the
    first glob (`dir/*/build`) is ignored, which errs on the broad side. A target built from a
    variable or a substitution can't be known here and is skipped."""
    out: list[str] = []
    for words, at in _segments(cmd, cwd):
        name = os.path.basename(words[0])
        if name in _SHELLS and depth < 3:           # bash -c '...'
            i = next((n for n, w in enumerate(words) if re.match(r"^-\w*c$", w)), None)
            if i is not None and i + 1 < len(words):
                out += _rm_targets(words[i + 1], at, depth + 1)
            continue
        if name != "rm":
            continue
        recursive, targets, flags = False, [], True
        for w in words[1:]:
            if flags and w == "--":
                flags = False
            elif flags and w.startswith("-") and len(w) > 1:
                recursive = recursive or w == "--recursive" or (not w.startswith("--") and "r" in w.lower())
            else:
                targets.append(w)
        if not recursive:
            continue
        for t in targets:
            if "$" in t or "`" in t:
                continue
            if _GLOB.search(t):
                parts = t.split("/")
                i = next(n for n, part in enumerate(parts) if _GLOB.search(part))
                keep = i + 1 if parts[i].strip("*?.") else i
                t = "/".join(parts[:keep]) + ("" if keep > i else "/") if keep else "./"
            full = os.path.normpath(os.path.join(at, os.path.expanduser(t)))
            if t.endswith("/") or os.path.basename(full) in ("", ".", ".."):
                out.append(os.path.realpath(full))
            else:                                   # rm removes a symlink itself, not what it points at
                out.append(os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full)))
    return out


def _broad_rm(cmd: str, folder: str, cwd: str, worktrees: list | None = None) -> str | None:
    """Why a recursive rm in `cmd` is too broad to run (None = fine)."""
    if not re.search(r"\brm\b", cmd):
        return None
    home = os.path.realpath(os.path.expanduser("~"))
    own = [os.path.realpath(folder)] + [os.path.realpath(w["path"]) for w in worktrees or [] if w.get("path")]
    temps = [os.path.realpath(r) for r in _SCOUT_OK]
    for p in _rm_targets(cmd, cwd):
        if any(_under(p, o) for o in own):
            continue
        if _under(home, p):
            what = "is the home folder or above it"
        elif any(_under(p, repo) or _under(os.path.realpath(repo), p) for repo in PROD_REPOS):
            what = "is (or is inside) a prod checkout"
        elif any(_under(o, p) for o in own):
            what = "contains your task folder and other people's work"
        elif p in temps:
            what = "is a folder every task shares"
        elif _under(p, home):
            if "/" in os.path.relpath(p, home):
                continue
            what = "is a whole folder straight under the home folder"
        elif any(_under(p, r) for r in temps):
            continue
        elif p.count("/") <= 2:
            what = "is a system or shared folder"
        else:
            continue
        return (f"Recursive delete blocked: {p} {what}. Delete only what you made, by its exact path "
                f"(inside {folder} or a temp dir); if something this broad really must go, say so in "
                "your final summary instead.")
    return None


# ------------------------------------------------------------- worktrees
def _git(repo: str, *args, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout)


def _main_checkout(path: str) -> str | None:
    """The main checkout of the git repo `path` is in (None: not a repo)."""
    try:
        r = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    common = r.stdout.strip()
    return os.path.dirname(common) if common.endswith("/.git") else None


def repos_for(brief: str, workspace_root: str) -> list[str]:
    """Git repos (main checkouts) a project brief is about. Repos inside the
    person's workspace (~/Donna/...) are task folders, not shared repos."""
    found: list[str] = []
    if _AJAP_HINT.search(brief or "") and os.path.isdir(os.path.join(AJAP_REPO, ".git")):
        found.append(AJAP_REPO)
    ws = os.path.realpath(os.path.expanduser(workspace_root))
    for m in _PATH.findall(brief or "")[:20]:
        p = os.path.realpath(os.path.expanduser(m.rstrip(".,;:)")))
        while p and not os.path.isdir(p):
            p = os.path.dirname(p)
        if not p or p in ("/", os.path.expanduser("~")) or _under(p, ws):
            continue
        top = _main_checkout(p)
        if top and not _under(top, ws) and top not in found:
            found.append(top)
    return found


def ensure_worktree(repo: str, task_id: str) -> dict:
    """Create (or reuse) this task's worktree of `repo`. Raises on failure."""
    path = f"{repo.rstrip('/')}-task-{task_id}"
    branch = f"task/{task_id}"
    info = {"repo": repo, "path": path, "branch": branch}
    if os.path.isdir(path):
        return info
    _git(repo, "fetch", "-q", "origin")
    base = _git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD").stdout.strip()
    if not base or base == "origin/HEAD":
        base = "origin/main" if _git(repo, "rev-parse", "-q", "--verify", "origin/main").returncode == 0 else "HEAD"
    have = _git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode == 0
    r = _git(repo, "worktree", "add", "-q", *( [path, branch] if have else ["-b", branch, path, base]))
    if r.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {r.stderr.strip()[:300]}")
    venv = os.path.join(repo, ".venv")
    if os.path.isdir(venv) and not os.path.exists(os.path.join(path, ".venv")):
        os.symlink(venv, os.path.join(path, ".venv"))      # like a dev worktree: share prod's venv
    info["base"] = base
    return info


def _private_note() -> str:
    from . import private_paths
    return private_paths.prompt_note()


def prompt_note(kind: str, folder: str, worktrees: list) -> str:
    if mode(kind) == "scout":
        return (f"Mode: SCOUT (read-only). Write files only inside {folder} (temp dirs are fine too). "
                "Don't edit repos or system config, and don't push, open PRs, deploy or change launchd/cron "
                "jobs: those are blocked. If something should change, say exactly what in your summary."
                + _private_note())
    s = "Mode: SHIP (this task may change code, push and deploy)." + _private_note()
    for w in worktrees or []:
        s += (f"\nIsolation: your own git worktree of {w['repo']} is {w['path']} (branch {w['branch']}, "
              f"off {w.get('base', 'origin/main')}). Make ALL changes to that repo there (rename the branch to "
              f"fix/... or feat/... if you like); other tasks may be editing the same repo in their own "
              f"worktrees. {w['repo']} itself is prod and edits there are blocked. "
              f"Remove the worktree when you're done (`git -C {w['repo']} worktree remove {w['path']}`).")
    return s
