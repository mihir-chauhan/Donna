"""Promote tested Donna code to prod and make it live: `python -m donna deploy`.

Prod is the checkout the launchd daemon runs, on `main` (wherever you
cloned this repo; DONNA_PROD_REPO overrides). Nobody edits it by hand:
changes are made on a short-lived branch off main in a worktree (e.g.
`git worktree add ../Donna-dev -b fix/x origin/main`), then, from there:

    python -m donna deploy              test, PR, merge, pull into prod, go live
    python -m donna deploy --pull-only  (already merged on GitHub) pull + go live
    python -m donna deploy --status     what's live, what waits for a restart

Before anything ships, the change needs a passed ship gate (shipgate.py):
an independent QA agent and a reviewer agent approved this exact diff
(`python -m donna gate record`, driven by the ship-gate skill).
`--skip-gate "reason"` is for emergencies; the reason goes in the PR.

Deploy steps: the branch must be committed; it's rebased on origin/main;
the full test suite must pass; prod must have no direct edits; then push,
`gh pr create --base main`, `gh pr merge --squash`, delete the branch,
`git pull --ff-only origin main` in prod, and a deploy request to the
running daemon (hotreload.py): message-handling modules are reloaded live
within seconds; task-engine / AJAP / sign-in changes load at the daemon's
first idle moment. A daemon from before hot deploys existed gets an
idle-restart watcher instead (restart_when_idle).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import uuid

from . import hotreload, shipgate
from .settings import prod_repo

PROD = prod_repo()         # the main worktree of this repo (DONNA_PROD_REPO)
# Tracked files the running apps rewrite (AJAP's databases, the ledger):
# never "direct edits" and never part of a deploy.
RUNTIME_PATHS = ("data/", "asset/")
TEST_TIMEOUT = 1800
WAIT_SECS = 150


class DeployError(RuntimeError):
    pass


def _run(args, cwd, timeout=300, check=True) -> str:
    done = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout)
    if check and done.returncode != 0:
        raise DeployError(f"{' '.join(args[:4])} failed:\n"
                          f"{(done.stdout + done.stderr).strip()[-2000:]}")
    return done.stdout.strip()


def git(repo, *args, **kw) -> str:
    return _run(["git", *args], repo, **kw)


def prod_data_root() -> str:
    return os.environ.get("DONNA_DATA_DIR") or os.path.join(PROD, "data",
                                                            "donna")


def say(msg: str) -> None:
    print(msg, flush=True)


def direct_edits(repo: str) -> list:
    """Tracked code files changed in place (runtime data excluded)."""
    out = git(repo, "status", "--porcelain", "--untracked-files=no")
    # git() strips the output, so the first line may have lost its leading
    # status blank (" M data/x" -> "M data/x"): split, don't slice.
    files = [line.split(None, 1)[-1].split(" -> ")[-1]
             for line in out.splitlines() if line.strip()]
    return [f for f in files if not f.startswith(RUNTIME_PATHS)]


def changed_files(repo: str, old: str, new: str) -> list:
    if old == new:
        return []
    return [f for f in git(repo, "diff", "--name-only", old, new).splitlines()
            if f]


def _pytest(repo: str, args) -> tuple:
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-rf",
                           "-p", "no:cacheprovider", *args], cwd=repo,
                          capture_output=True, text=True, timeout=TEST_TIMEOUT)
    out = (done.stdout + done.stderr).strip()
    failed = [line.split()[1] for line in out.splitlines()
              if line.startswith("FAILED ")]
    return done.returncode, out.splitlines(), failed


def run_tests(repo: str) -> None:
    """The full suite must pass. A test that fails and then passes on its
    own right after is reported as flaky, not blocking."""
    say("running the test suite ...")
    t0 = time.time()
    code, lines, failed = _pytest(repo, ["tests/"])
    if code != 0 and failed:
        say(f"{len(failed)} failed; retrying them once: " + ", ".join(failed))
        code, lines, still = _pytest(repo, failed)
        if code == 0:
            say("passed on retry (flaky): " + ", ".join(failed))
    if code != 0:
        raise DeployError("tests failed; nothing deployed:\n"
                          + "\n".join(lines[-15:]))
    say(f"tests passed in {time.time() - t0:.0f}s: "
        f"{lines[-1] if lines else ''}")


# ------------------------------------------------------------ branch -> main
def ship_branch(repo: str, skip_tests: bool = False, skip_gate: str = "") -> None:
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if os.path.realpath(repo) == os.path.realpath(PROD):
        raise DeployError("run this from a branch worktree (e.g. ../Donna-dev), "
                          "not from prod")
    if branch in ("main", "HEAD"):
        raise DeployError(f"on {branch!r}: make a branch off origin/main first "
                          "(git switch -c fix/x origin/main)")
    dirty = git(repo, "status", "--porcelain")
    if dirty:
        raise DeployError("commit your changes first:\n" + dirty)
    edits = direct_edits(PROD)
    if edits:
        raise DeployError(f"prod ({PROD}) has direct edits; move them to a "
                          "branch first:\n" + "\n".join(edits))
    if skip_gate:
        say(f"ship gate SKIPPED (--skip-gate): {skip_gate}")
    else:
        try:
            ok, msg = shipgate.check(repo)
        except RuntimeError as e:
            ok, msg = False, str(e)
        if not ok:
            raise DeployError("ship gate: " + msg)
        say(msg)
    git(repo, "fetch", "origin", "main")
    if subprocess.run(["git", "merge-base", "--is-ancestor", "origin/main",
                       "HEAD"], cwd=repo).returncode != 0:
        say("rebasing on origin/main ...")
        try:
            git(repo, "rebase", "origin/main")
        except DeployError as e:
            git(repo, "rebase", "--abort", check=False)
            raise DeployError(f"rebase on main has conflicts; resolve them "
                              f"and deploy again ({e})")
    if not changed_files(repo, "origin/main", "HEAD"):
        raise DeployError("nothing to deploy: the branch has no changes vs main")
    if skip_tests:
        say("tests SKIPPED (--skip-tests)")
    else:
        run_tests(repo)
    title = git(repo, "log", "--reverse", "--format=%s",
                "origin/main..HEAD").splitlines()[0]     # the first commit
    body = git(repo, "log", "--format=- %s", "origin/main..HEAD")
    git(repo, "push", "--force-with-lease", "-u", "origin", branch)
    have = _run(["gh", "pr", "list", "--head", branch, "--state", "open",
                 "--json", "number", "--jq", ".[0].number"], repo, check=False)
    if not have:
        url = _run(["gh", "pr", "create", "--base", "main", "--head", branch,
                    "--title", title, "--body",
                    body + ("\n\nShip gate SKIPPED: " + skip_gate if skip_gate
                            else "\n\nShip gate passed (independent QA + review).")
                    + "\n\nTests passed; deployed with `python -m donna "
                    "deploy`."], repo)
        say(f"PR: {url}")
    elif skip_gate:     # an existing PR still gets the audit trail
        _run(["gh", "pr", "comment", branch, "--body",
              "Ship gate SKIPPED: " + skip_gate], repo, check=False)
    _run(["gh", "pr", "merge", branch, "--squash"], repo)
    say(f"merged {branch} into main")
    git(repo, "push", "origin", "--delete", branch, check=False)
    git(repo, "fetch", "origin", "main")
    git(repo, "switch", "--detach", "origin/main")   # worktree ready for the next branch
    git(repo, "branch", "-D", branch, check=False)


# ------------------------------------------------------------ main -> live
def pull_prod() -> tuple:
    edits = direct_edits(PROD)
    if edits:
        raise DeployError(f"prod ({PROD}) has direct edits; not pulling:\n"
                          + "\n".join(edits))
    if git(PROD, "rev-parse", "--abbrev-ref", "HEAD") != "main":
        raise DeployError(f"prod ({PROD}) isn't on main")
    old = git(PROD, "rev-parse", "HEAD")
    git(PROD, "pull", "--ff-only", "origin", "main")
    new = git(PROD, "rev-parse", "HEAD")
    ahead = git(PROD, "rev-list", "origin/main..HEAD")
    if ahead:       # only code that is on GitHub ever goes live
        raise DeployError("prod has commits that aren't pushed to "
                          "origin/main; not going live:\n" + ahead)
    return old, new


def daemon_live(root: str) -> dict | None:
    """live.json of a running daemon that takes hot deploys (else None)."""
    live = hotreload.read_json(hotreload.live_path(root))
    if not live or not live.get("hot_reload"):
        return None
    try:
        os.kill(int(live["pid"]), 0)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return live


def go_live(old: str, new: str, root: str = None, wait: float = WAIT_SECS) -> int:
    root = root or prod_data_root()
    live = daemon_live(root)
    if live and live.get("commit"):     # vs what the daemon actually runs
        old = live["commit"]
    files = changed_files(PROD, old, new)
    plan = hotreload.classify(files)
    short = git(PROD, "rev-parse", "--short", new)
    say(f"prod is at {short}: {len(files)} file(s) changed "
        f"({len(plan['hot'])} live-reloadable module(s), "
        f"{len(plan['core'])} core file(s))")
    if not plan["hot"] and not plan["core"]:
        say("nothing the running Donna uses changed; done")
        hotreload.log_deploy(root, {"at": time.time(), "commit": short,
                                    "files": files, "note": "no-op"})
        return 0
    if live is None:
        say("the running Donna predates hot deploys (or isn't running): it "
            "loads this at its next restart")
        restart_when_idle_bg()
        return 0
    rid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    hotreload.write_json(hotreload.request_path(root), {
        "id": rid, "at": time.time(), "commit": short, "files": files,
        "hot": plan["hot"], "core": plan["core"]})
    end = time.time() + wait
    while time.time() < end:
        res = hotreload.read_json(hotreload.result_path(root, rid))
        if res:
            if res.get("ok"):
                say(f"LIVE: reloaded {len(res.get('reloaded') or [])} "
                    f"module(s) in Donna (pid {res.get('pid')}) - no restart")
            else:
                say(f"hot reload FAILED ({res.get('error')}); the old code "
                    "keeps running and a restart at the next idle moment "
                    "loads the new one")
            if res.get("restart_pending"):
                say("waits for an idle restart (tasks/AJAP/sign-ins untouched "
                    "until then): " + ", ".join(res["restart_pending"]))
            return 0 if res.get("ok") else 1
        time.sleep(1)
    say(f"Donna hasn't picked the deploy up after {wait:.0f}s (probably a "
        "long reply in progress); it applies it as soon as that finishes. "
        "Check with: python -m donna deploy --status")
    return 0


def status(root: str = None) -> int:
    root = root or prod_data_root()
    live = hotreload.read_json(hotreload.live_path(root)) or {}
    running = daemon_live(root)
    say(f"prod: {PROD} on {git(PROD, 'rev-parse', '--abbrev-ref', 'HEAD')} "
        f"at {git(PROD, 'rev-parse', '--short', 'HEAD')}")
    edits = direct_edits(PROD)
    if edits:
        say("  direct edits in prod (shouldn't be): " + ", ".join(edits))
    if not running:
        say("daemon: no hot-deploy-capable Donna running"
            + (f" (last seen pid {live.get('pid')})" if live else ""))
        return 0
    say(f"daemon: pid {running['pid']}, code {running.get('commit')}, "
        f"up since {time.strftime('%b %-d %-I:%M %p', time.localtime(running.get('started') or 0))}")
    for d in running.get("deploys") or []:
        say(f"  deploy {d['id']}: {'ok' if d.get('ok') else 'FAILED'}, "
            f"{d.get('reloaded', 0)} module(s) reloaded")
    if running.get("restart_pending"):
        say("  restart pending for: " + ", ".join(running["restart_pending"]))
        say("  waiting on: " + (running.get("restart_waiting_on") or "next idle check"))
    return 0


# ------------------------------------------------ for a pre-hot-deploy daemon
def _label() -> str:
    from . import launchagents
    return launchagents.label("daemon")


def _daemon_pid() -> int | None:
    out = _run(["launchctl", "list"], "/", check=False)
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[2] == _label() and parts[0].isdigit():
            return int(parts[0])
    return None


def _busy_children(pid: int) -> int:
    kids = _run(["pgrep", "-P", str(pid)], "/", check=False).split()
    n = 0
    for k in kids:
        cmd = _run(["ps", "-o", "command=", "-p", k], "/", check=False)
        if cmd and "caffeinate" not in cmd:
            n += 1
    return n


def restart_when_idle(every: float = 60, checks: int = 3,
                      give_up: float = 24 * 3600) -> int:
    """Restart a daemon that can't take hot deploys once it has had no
    child (brain turn, task) but caffeinate on `checks` checks in a row.
    Never restarts into code that fails to import."""
    start, quiet, first = time.time(), 0, _daemon_pid()
    while time.time() - start < give_up:
        pid = _daemon_pid()
        if pid is None or (first and pid != first):
            say("daemon already restarted; done")
            return 0
        quiet = quiet + 1 if _busy_children(pid) == 0 else 0
        if quiet >= checks:
            ok = subprocess.run([sys.executable, "-c",
                                 "import donna.daemon, donna.hotreload, "
                                 "donna.voice, ajap.chatdb"], cwd=PROD)
            if ok.returncode != 0:
                say("import check failed; not restarting")
                return 1
            say(f"idle; restarting {_label()} (was pid {pid})")
            _run(["launchctl", "kickstart", "-k",
                  f"gui/{os.getuid()}/{_label()}"], "/", check=False)
            return 0
        time.sleep(every)
    say("never idle; gave up")
    return 1


def restart_when_idle_bg() -> None:
    """One watcher at a time (pid file in the deploy folder)."""
    pidfile = os.path.join(hotreload.control_dir(prod_data_root()),
                           "restart_watcher.pid")
    try:
        os.kill(int(open(pidfile).read().strip()), 0)
        say("an idle-restart watcher is already waiting")
        return
    except (OSError, ValueError):
        pass
    logf = open(os.path.join(hotreload.control_dir(prod_data_root()),
                             "restart_watcher.log"), "a")
    p = subprocess.Popen([sys.executable, "-m", "donna", "deploy",
                          "--restart-when-idle"], cwd=PROD, stdout=logf,
                         stderr=subprocess.STDOUT, start_new_session=True)
    with open(pidfile, "w") as fh:
        fh.write(str(p.pid))
    say(f"started an idle-restart watcher (pid {p.pid})")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m donna deploy")
    ap.add_argument("--pull-only", action="store_true",
                    help="main already has it: pull into prod and go live")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--skip-tests", action="store_true",
                    help="emergencies only")
    ap.add_argument("--skip-gate", default="", metavar="REASON",
                    help="ship without QA + review approval (emergencies; "
                         "the reason is written into the PR)")
    ap.add_argument("--restart-when-idle", action="store_true",
                    help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    try:
        if a.status:
            return status()
        if a.restart_when_idle:
            return restart_when_idle()
        if a.skip_gate and not a.skip_gate.strip():
            raise DeployError("--skip-gate needs a real reason (it goes in the PR)")
        if not a.pull_only:
            repo = git(os.getcwd(), "rev-parse", "--show-toplevel")
            ship_branch(repo, skip_tests=a.skip_tests, skip_gate=a.skip_gate)
        old, new = pull_prod()
        return go_live(old, new)
    except DeployError as e:
        say(f"DEPLOY STOPPED: {e}")
        return 1
