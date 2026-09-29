"""Task isolation (scout vs ship, per-task worktrees) and the zero-token watcher."""

import json
import os
import sqlite3
import subprocess
import time

import pytest

from donna import _task_isolation as iso

WATCH = os.path.join(os.path.dirname(__file__), "..", "donna", "watch", "watch.sh")


def _git(*a, cwd=None):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True,
                   capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    """A repo with an origin (bare) whose main has one commit, plus a .venv dir."""
    _git("init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git"))
    r = tmp_path / "Code" / "proj"
    _git("clone", "-q", str(tmp_path / "origin.git"), str(r))
    (r / "app.py").write_text("print('hi')\n")
    (r / ".gitignore").write_text(".venv\n")
    _git("add", ".", cwd=r)
    _git("commit", "-qm", "init", cwd=r)
    _git("branch", "-M", "main", cwd=r)
    _git("push", "-q", "-u", "origin", "main", cwd=r)
    (r / ".venv").mkdir()
    return str(r)


# ------------------------------------------------------------- scout vs ship
def test_modes():
    assert iso.mode("project") == "ship"
    assert [iso.mode(k) for k in ("research", "general", "deck")] == ["scout"] * 3


@pytest.mark.parametrize("path,ok", [
    ("notes.md", True),                     # relative: inside the folder
    ("{folder}/sub/x.txt", True),
    ("/tmp/scratch.txt", True),
    ("~/.claude/projects/x/memory/m.md", True),
    ("~/Documents/elsewhere.txt", False),
    ("~/Library/LaunchAgents/com.x.plist", False),
])
def test_scout_writes_only_in_its_folder(tmp_path, path, ok):
    folder = str(tmp_path / "ws" / "task")
    os.makedirs(folder)
    p = path.format(folder=folder, home=str(tmp_path))
    why = iso.check_tool("research", "Write", {"file_path": p}, folder)
    assert (why is None) == ok
    if not ok:
        assert "scout" in why and folder in why
    assert iso.check_tool("project", "Write", {"file_path": p}, folder) is None     # ship: anywhere


@pytest.mark.parametrize("cmd,blocked", [
    ("git push origin main", True),
    ("cd x && git -C repo push", True),
    ("gh pr create --base main", True),
    ("gh pr merge 3 --squash", True),
    ("gh repo create foo --public", True),
    (".venv/bin/python -m donna deploy", True),
    ("launchctl bootstrap gui/501 x.plist", True),
    ("launchctl kickstart gui/501/com.x", True),
    ("crontab jobs.txt", True),
    ("git status && git log --oneline -5", False),
    ("gh pr list", False),
    ("launchctl list | grep donna", False),
    ("crontab -l", False),
    ("curl -s https://example.com > page.html", False),
])
def test_scout_cannot_ship(tmp_path, cmd, blocked):
    why = iso.check_tool("general", "Bash", {"command": cmd}, str(tmp_path))
    assert (why is not None) == blocked
    assert iso.check_tool("project", "Bash", {"command": cmd}, str(tmp_path)) is None


def test_prod_checkout_is_never_edited(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(iso, "PROD_REPOS", {repo: ("data/", ".venv/")})
    folder = str(tmp_path / "ws" / "t")
    code = os.path.join(repo, "app.py")
    for kind in ("project", "general"):
        why = iso.check_tool(kind, "Edit", {"file_path": code}, folder)
        assert why and "prod" in why
    assert iso.check_tool("project", "Write", {"file_path": os.path.join(repo, "data", "x.db")}, folder) is None
    wt = [{"repo": repo, "path": repo + "-task-ab12", "branch": "task/ab12"}]
    assert repo + "-task-ab12" in iso.check_tool("project", "Edit", {"file_path": code}, folder, worktrees=wt)
    assert iso.check_tool("project", "Edit", {"file_path": repo + "-task-ab12/app.py"}, folder, worktrees=wt) is None


# ------------------------------------------------------------------ worktrees
def test_repos_for_brief(tmp_path, repo, monkeypatch):
    ws = str(tmp_path / "ws")
    os.makedirs(ws)
    monkeypatch.setattr(iso, "AJAP_REPO", repo)
    assert iso.repos_for("Fix a bug in Donna's code: the dispatcher drops replies", ws) == [repo]
    assert iso.repos_for("Upgrade Donna's task dispatcher (start_task)", ws) == [repo]
    assert iso.repos_for("Build a smart DJ app", ws) == []
    assert iso.repos_for("Build a machine-health monitor for Donna's Mac", ws) == []
    monkeypatch.setattr(iso, "AJAP_REPO", str(tmp_path / "nope"))
    assert iso.repos_for(f"Add a CLI flag in {repo}/app.py please", ws) == [repo]
    inner = tmp_path / "ws" / "own"
    _git("init", "-q", str(inner))
    assert iso.repos_for(f"Improve {inner}", ws) == []          # task folders are not shared repos


def test_ensure_worktree(repo):
    w = iso.ensure_worktree(repo, "ab12cd34")
    assert w["path"] == repo + "-task-ab12cd34" and w["branch"] == "task/ab12cd34"
    assert w["base"] == "origin/main"
    assert os.path.isfile(os.path.join(w["path"], "app.py"))
    assert os.path.islink(os.path.join(w["path"], ".venv"))
    head = subprocess.run(["git", "-C", w["path"], "branch", "--show-current"], capture_output=True, text=True)
    assert head.stdout.strip() == "task/ab12cd34"
    again = iso.ensure_worktree(repo, "ab12cd34")                 # resume: reused, not recreated
    assert again["path"] == w["path"]
    other = iso.ensure_worktree(repo, "ef56ef56")                 # a second task: its own checkout
    assert other["path"] != w["path"]
    note = iso.prompt_note("project", "/f", [w])
    assert w["path"] in note and "SHIP" in note
    assert "SCOUT" in iso.prompt_note("research", "/f", [])
    subprocess.run(["git", "-C", repo, "worktree", "remove", w["path"]], check=True)   # clean: no --force


# -------------------------------------------------------------------- watcher
class Watch:
    def __init__(self, tmp_path):
        self.data = tmp_path / "data"
        (self.data / "task_logs").mkdir(parents=True)
        self.state = tmp_path / "watchstate"
        self.pings = tmp_path / "pings.txt"
        self.kicks = tmp_path / "kicks.txt"
        self.nightly = tmp_path / "nightly"
        self.nightly.mkdir()
        self.notify = tmp_path / "notify.sh"
        self.notify.write_text(f'#!/bin/bash\necho "$1|$2" >> {self.pings}\n')
        self.kick = tmp_path / "kick.sh"
        self.kick.write_text(f'#!/bin/bash\necho "$1" >> {self.kicks}\n')
        os.chmod(self.notify, 0o755)
        os.chmod(self.kick, 0o755)
        from donna._task_store import TaskStore
        self.store = TaskStore(str(self.data / "tasks.db"))
        (self.data / "donna.lock").write_text(f"{os.getpid()}\n")     # "Donna is running"

    def add(self, tid, state, updated, folder, **kw):
        os.makedirs(folder, exist_ok=True)
        self.store.insert(id=tid, person_id="alex", kind=kw.pop("kind", "project"), title=f"T {tid}",
                          brief="b", context="", workspace=str(folder), folder=str(folder), state=state,
                          session_id="s", started=updated, updated=updated, last_update="",
                          artifacts=[], pending_replies=[], **kw)

    def log(self, tid, *events, t=None):
        with open(self.data / "task_logs" / f"{tid}.jsonl", "a") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")
        if t:
            os.utime(self.data / "task_logs" / f"{tid}.jsonl", (t, t))

    def run(self, now=None, **env):
        e = dict(os.environ, DONNA_WATCH_DATA=str(self.data), DONNA_WATCH_STATE=str(self.state),
                 DONNA_WATCH_NOTIFY=str(self.notify), DONNA_WATCH_KICK=str(self.kick),
                 DONNA_WATCH_NIGHTLY_DIR=str(self.nightly), **env)
        if now:
            e["DONNA_WATCH_NOW"] = str(int(now))
        r = subprocess.run(["bash", WATCH], env=e, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return self.read()

    def read(self):
        return self.pings.read_text().splitlines() if self.pings.exists() else []


def test_watcher_stall_needs_and_quiet_tasks(tmp_path):
    w = Watch(tmp_path)
    now = time.time()
    old = now - 3 * 3600
    stuck, busy, fresh = (tmp_path / "ws" / n for n in ("stuck", "busy", "fresh"))
    w.add("stuck001", "running", old, stuck)
    w.log("stuck001", {"event": "text"}, t=old)
    os.utime(stuck, (old, old))
    w.add("busy0001", "running", old, busy)                        # log quiet but files changing
    w.log("busy0001", {"event": "text"}, t=old)
    (busy / "render.log").write_text("frame 99\n")
    w.add("fresh001", "running", now - 60, fresh)
    w.add("ask00001", "waiting_input", old, tmp_path / "ws" / "ask", pending_question="Blue or green?")
    w.add("ask00002", "waiting_input", now - 600, tmp_path / "ws" / "ask2", pending_question="Soon?")
    pings = w.run()
    assert len(pings) == 2, pings
    assert any("T stuck001" in p and "stuck" in p for p in pings)
    assert any("T ask00001" in p and "Blue or green?" in p for p in pings)
    assert all(p.startswith("alex|") for p in pings)
    assert w.run() == pings                                         # once each: no repeat pings
    w.log("stuck001", {"event": "text"}, t=now - 2 * 3600)          # progress, then quiet again
    assert len(w.run()) == 3


def test_watcher_skips_stalls_while_donna_is_down(tmp_path):
    w = Watch(tmp_path)
    old = time.time() - 3 * 3600
    w.add("stuck001", "running", old, tmp_path / "ws" / "s")
    os.utime(tmp_path / "ws" / "s", (old, old))
    (w.data / "donna.lock").write_text("999999\n")
    assert w.run() == []
    assert "daemon not running" in (w.state / "watch.log").read_text()


def test_watcher_finish_pings_only_when_the_result_text_was_missed(tmp_path):
    w = Watch(tmp_path)
    now = time.time()
    w.add("oldfin01", "done", now - 3600, tmp_path / "ws" / "a")     # before the watcher: baseline
    assert w.run() == []
    ago = now - 1200
    w.add("sent0001", "done", ago, tmp_path / "ws" / "b")
    w.log("sent0001", {"event": "run", "engine": 2}, {"event": "result"}, {"event": "notified", "what": "done"})
    w.add("miss0001", "failed", ago, tmp_path / "ws" / "c")
    w.log("miss0001", {"event": "run", "engine": 2}, {"event": "notified", "what": "done"},
          {"event": "run", "engine": 2}, {"event": "result"})       # follow-up run finished, not texted
    w.add("oldeng01", "done", ago, tmp_path / "ws" / "d")            # old engine: no notified lines
    w.log("oldeng01", {"event": "run"}, {"event": "result"})
    w.add("justnow1", "done", now - 30, tmp_path / "ws" / "e")       # grace: text may be on its way
    w.log("justnow1", {"event": "run", "engine": 2})
    pings = w.run()
    assert len(pings) == 1 and "T miss0001" in pings[0] and "failed" in pings[0]
    assert w.run() == pings


def test_watcher_works_on_old_databases_without_worktrees_column(tmp_path):
    w = Watch(tmp_path)
    w.store.close()
    db = sqlite3.connect(w.data / "tasks.db")
    db.execute("ALTER TABLE tasks DROP COLUMN worktrees")
    db.commit()
    db.close()
    old = time.time() - 3 * 3600
    db = sqlite3.connect(w.data / "tasks.db")
    db.execute("INSERT INTO tasks (id, person_id, kind, title, brief, workspace, folder, state, started, updated)"
               " VALUES ('x1', 'alex', 'project', 'Old one', 'b', '/nonexistent', '/nonexistent', 'running', ?, ?)",
               (old, old))
    db.commit()
    db.close()
    pings = w.run()
    assert len(pings) == 1 and "Old one" in pings[0]


def test_watcher_catches_up_a_missed_nightly_run(tmp_path):
    w = Watch(tmp_path)
    import datetime as dt
    day = dt.datetime.now().replace(hour=6, minute=0, second=0, microsecond=0)
    yesterday = (day - dt.timedelta(days=1)).date().isoformat()
    (w.nightly / "state.json").write_text(json.dumps({"last_ok": yesterday, "fails": 0}))
    early = day.replace(hour=4).timestamp()
    w.run(now=early)
    assert not w.kicks.exists()                                   # not due yet
    w.run(now=day.timestamp())
    assert w.kicks.read_text().split() == ["com.donna.nightly-skills"]
    w.run(now=day.replace(hour=7).timestamp())
    assert len(w.kicks.read_text().split()) == 1                  # one retry per night
    assert w.read() == []
    pings = w.run(now=day.replace(hour=10).timestamp())
    assert len(pings) == 1 and "nightly-skills" in pings[0]
    (w.nightly / "state.json").write_text(json.dumps({"last_ok": day.date().isoformat()}))
    w.run(now=day.replace(hour=11).timestamp())
    assert len(w.read()) == 1


# ------------------------------------------------------------- guardrails
@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    folder = h / "Donna" / "Alex" / "task-1"
    os.makedirs(folder)
    os.makedirs(h / "assistant" / "data" / "donna" / "secrets")
    os.makedirs(h / "assistant-task-ab12")
    os.makedirs(h / "other" / "build")
    os.makedirs(h / "Documents")
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(iso, "PROD_REPOS", {str(h / "assistant"): ("data/", ".venv/")})
    return str(h), str(folder)


@pytest.mark.parametrize("cmd,blocked", [
    ("rm -rf ~", True),
    ("rm -rf ~/", True),
    ("rm -rf $HOME", True),
    ('rm -rf "${HOME}"/*', True),
    ("rm -rf /", True),
    ("sudo rm -rf /usr/local", True),
    ("rm -fr ~/Documents", True),
    ("rm -r -f ~/Donna", True),
    ("rm --recursive --force ~/Donna/Alex", True),
    ("rm -rf ..", True),                             # the workspace, from the task folder
    ("rm -rf ../*", True),
    ("cd ~ && rm -rf *", True),
    ("echo hi; (cd ~/Donna && rm -Rf Alex)", True),
    ("rm -rf ~/assistant", True),
    ("rm -rf ~/assistant/data/donna", True),
    ("rm -rf build ~/assistant/donna", True),
    ("rm -rf -- ~/other", True),
    ("rm -rf ~/assistant-task-ffff", True),               # someone else's worktree
    ("/bin/rm -rf ~/Library", True),
    ("rm -rf /tmp", True),
    ("if [ -d ~/Documents ]; then rm -rf ~/Documents; fi", True),
    ("for d in a b; do rm -rf ~/Documents; done", True),
    ("env rm -rf ~", True),
    ("sudo -n env A=1 rm -rf ~/Documents", True),
    ("bash -c 'rm -rf ~/Documents'", True),
    ("bash -lc \"cd ~ && rm -rf *\"", True),
    ("rm -rf \\\n  ~/Documents", True),               # a continued line
    ("cd; rm -rf Documents", True),                  # bare cd goes home
    ("pushd ~ && rm -rf *", True),
    ("rm -rf /tmp/*", True),
    ("# don't keep the old output\nrm -rf ~/Documents", True),
    ('echo "# Notes" > n.md && rm -rf ~/Documents', True),
    ('git commit -m "#12 fix" ; rm -rf ~', True),
    ("sudo -u root rm -rf ~/Documents", True),
    ("cd ~ && cd /tmp && cd - && rm -rf Documents", True),
    ('echo "# Notes" > n.md; rm -rf build', False),
    ("(cd ~ && ls)>out.txt; rm -rf build", False),
    ("pushd ~ >/dev/null; ls; popd; rm -rf build", False),
    ("ls a#b; rm -rf build  # it's old", False),
    ("rm -rf /var/folders", True),
    ("rm -rf ~/D*", True),
    ("ln -s ~/Documents docs; rm -rf docs/", True),   # through a link, into its target
    ("rm -rf\x00~", False),                          # nonsense must not raise
    ("rm -rf build > /dev/null 2>&1", False),
    ("rm -rf build 2> /dev/null", False),
    ("rm -rf build &> /dev/null || true", False),
    ("rm -rf dist  # clean /tmp stuff\nls ~", False),
    ("rm -rf /tmp/scratch-*", False),
    ("rm -rf ~/other/*.tmp", False),                 # some things in a deeper folder
    ("rm -rf ~/assistant/data/*.db", True),
    ('git commit -m "cleanup; rm -rf ~/assistant leftovers"', False),
    ("cat > clean.sh <<'EOF'\nrm -rf /tmp\nEOF\nchmod +x clean.sh", False),
    ("(cd ~ && ls); rm -rf build", False),            # the subshell's cd is over
    ("rm -rf build dist", False),                    # inside the task folder
    ("rm -rf .", False),
    ("rm -rf *", False),
    ("rm -rf {folder}/out", False),
    ("rm -rf ~/assistant-task-ab12", False),              # its own worktree
    ("cd ~/assistant-task-ab12 && rm -rf .pytest_cache", False),
    ("rm -rf ~/other/build", False),                 # a named folder deeper down
    ("rm -rf /tmp/scratch-123", False),
    ("rm -rf $TMP/x", False),                        # unknown variable: not judged
    ("rm -f ~/notes.txt", False),                    # not recursive
    ("rm ~/Documents", False),
    ("git rm -r --cached x && ls -r ~", False),
    ("echo 'rm -rf is dangerous' > note.md", False),
])
def test_recursive_rm_must_be_narrow(home, cmd, blocked):
    h, folder = home
    wt = [{"repo": h + "/assistant", "path": h + "/assistant-task-ab12", "branch": "task/ab12"}]
    if cmd.startswith("ln -s"):
        os.symlink(h + "/Documents", folder + "/docs")
    for kind in ("project", "research"):
        why = iso.check_tool(kind, "Bash", {"command": cmd.replace("{folder}", folder)}, folder, folder, wt)
        assert (why is not None) == blocked, why
        if blocked:
            assert "Recursive delete blocked" in why


@pytest.mark.parametrize("rel,blocked", [
    ("data/donna/secrets/google.json", True),
    ("data/tokens/x.json", True),
    (".env", True),
    ("data/.env", True),
    ("data/donna/config.json", False),
    ("data/secrets.md", False),
])
def test_prod_credentials_are_not_edited(home, rel, blocked):
    h, folder = home
    why = iso.check_tool("project", "Write", {"file_path": os.path.join(h, "assistant", rel)}, folder)
    assert (why is not None and "credentials" in why) == blocked
    # a project's own .env in its task folder is its business
    assert iso.check_tool("project", "Write", {"file_path": os.path.join(folder, ".env")}, folder) is None


def test_rm_of_a_link_is_not_rm_of_its_target(home):
    h, folder = home
    wt = h + "/assistant-task-ab12"
    os.makedirs(h + "/assistant/.venv")
    os.symlink(h + "/assistant/.venv", wt + "/.venv")      # how a task worktree gets its venv
    wts = [{"repo": h + "/assistant", "path": wt}]
    assert iso.check_tool("project", "Bash", {"command": "rm -rf .venv"}, folder, wt, wts) is None
    assert "prod" in iso.check_tool("project", "Bash", {"command": "rm -rf .venv/"}, folder, wt, wts)
    assert "prod" in iso.check_tool("project", "Bash", {"command": "rm -rf .venv/*"}, folder, wt, wts)


def test_rm_of_the_shared_memory_root_is_denied(home):
    h, folder = home
    root = os.path.expanduser("~/.claude/projects")
    os.makedirs(root)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(iso, "_SCOUT_OK", ("/tmp", root))
        assert "shares" in iso.check_tool("project", "Bash", {"command": "rm -rf ~/.claude/projects"}, folder)
        assert iso.check_tool("project", "Bash", {"command": "rm -rf ~/.claude/projects/x/tmp"}, folder) is None


def test_a_bug_in_the_rm_guard_never_blocks_a_tool_call(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("parser bug")
    monkeypatch.setattr(iso, "_broad_rm", boom)
    assert iso.check_tool("project", "Bash", {"command": "rm -rf build"}, str(tmp_path)) is None
    assert "scout" in iso.check_tool("research", "Bash", {"command": "rm -rf x; git push"}, str(tmp_path))
    monkeypatch.undo()
    assert iso.check_tool("project", "Bash", {"command": "rm -rf \x00 'unclosed"}, str(tmp_path)) is None
