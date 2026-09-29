"""Hot deploys (donna/hotreload.py, Donna.apply_deploy / deploy_tick): new
message-handling code goes live in the running daemon without a restart;
tasks, AJAP and sign-ins keep their live objects; a batch cut off mid-turn
is answered once after a restart. The last test reloads the real modules in
a separate interpreter on a copy of the code."""
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import types

import pytest

from donna import daemon, hotreload, persons
from donna.messages import FakeIO

from tests.test_donna import FakeLLM, fake_llm, root  # noqa: F401

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ------------------------------------------------------------ classify
def test_changed_files_are_sorted_into_live_restart_and_nothing():
    plan = hotreload.classify([
        "donna/voice.py", "donna/daemon.py", "donna/attachments.py",
        "donna/tasks.py", "donna/ajap_host.py", "ajap/controller.py",
        "donna/sim.py", "donna/deploy.py", "tests/test_x.py", "README.md",
        "extension/background.js"])
    assert plan["hot"] == ["donna.voice", "donna.attachments", "donna.daemon"]
    assert plan["core"] == ["ajap/controller.py", "donna/ajap_host.py",
                            "donna/tasks.py"]
    assert "donna/sim.py" in plan["none"] and "README.md" in plan["none"]


def test_front_modules_exist_and_core_is_not_in_front():
    for mod in hotreload.FRONT:
        assert os.path.exists(os.path.join(REPO, *mod.split(".")) + ".py"), mod
    for core in ("donna.tasks", "donna.ajap_host", "donna.signin",
                 "donna.kb", "donna.messages", "donna.lock",
                 "donna.hotreload", "donna._cap_browser"):
        assert core not in hotreload.FRONT


# ------------------------------------------------------------ gate
def test_a_reload_waits_for_the_reply_being_written():
    g = hotreload.Gate()
    inside, release = threading.Event(), threading.Event()

    def turn():
        with g.shared():
            inside.set()
            release.wait(5)
    t = threading.Thread(target=turn)
    t.start()
    inside.wait(5)
    assert g.busy == 1
    assert g.acquire(0.2) is False              # gives up, holds nothing
    got = []
    w = threading.Thread(target=lambda: got.append(g.acquire(5)))
    w.start()
    time.sleep(0.1)
    assert not got                              # still waiting on the turn
    release.set()
    w.join(5)
    assert got == [True]
    g.release()
    t.join(5)


def test_shared_is_reentrant_and_a_waiting_reload_holds_back_new_turns():
    g = hotreload.Gate()
    with g.shared():
        with g.shared():            # nested (an event inside a turn)
            assert g.busy == 1
    assert g.busy == 0
    assert g.acquire(1)
    entered = []
    t = threading.Thread(target=lambda: g.shared().__enter__()
                         or entered.append(1))
    t.start()
    time.sleep(0.1)
    assert not entered              # no turn starts mid-reload
    g.release()
    t.join(5)
    assert entered


# ------------------------------------------------------------ reload
def _write(path, body):
    path.write_text(textwrap.dedent(body))
    st = os.stat(path)
    os.utime(path, (st.st_atime, st.st_mtime + 5))   # never a stale .pyc


@pytest.fixture
def pkg(tmp_path, monkeypatch):
    base = tmp_path / "hotpkg"
    base.mkdir()
    (base / "__init__.py").write_text("")
    _write(base / "a.py", """
        import threading
        VALUE = 1
        LOCK = threading.Lock()
        class Thing:
            def v(self):
                return 1
    """)
    _write(base / "b.py", """
        from hotpkg import a
        def get():
            return a.VALUE
    """)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    import hotpkg.a
    import hotpkg.b
    yield base
    for m in ("hotpkg", "hotpkg.a", "hotpkg.b"):
        sys.modules.pop(m, None)


ORDER = ("hotpkg.a", "hotpkg.b")


def test_reload_runs_new_code_keeps_locks_and_moves_live_objects(pkg):
    import hotpkg.a as a
    import hotpkg.b as b
    thing, lock = a.Thing(), a.LOCK
    _write(pkg / "a.py", """
        import threading
        VALUE = 2
        LOCK = threading.Lock()
        class Thing:
            def v(self):
                return 2
    """)
    assert hotreload.reload_modules(["hotpkg.b", "hotpkg.a"], ORDER) == \
        ["hotpkg.a", "hotpkg.b"]
    assert b.get() == 2 and a.VALUE == 2
    assert a.LOCK is lock                   # a task may be holding it
    assert thing.v() == 1
    assert hotreload.swap_class(thing) and thing.v() == 2


def test_a_broken_module_rolls_every_module_back(pkg):
    import hotpkg.a as a
    import hotpkg.b as b
    _write(pkg / "a.py", """
        import threading
        VALUE = 3
        LOCK = threading.Lock()
        class Thing:
            pass
    """)
    _write(pkg / "b.py", "def get(:\n")
    with pytest.raises(SyntaxError):
        hotreload.reload_modules(ORDER, ORDER)
    assert a.VALUE == 1 and b.get() == 1    # all or nothing


# ------------------------------------------------------------ the daemon
@pytest.fixture
def donna(root, fake_llm):  # noqa: F811
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    for pid in persons.IDS:
        d.poll_person(pid)
    yield d
    d.shutdown()


def _request(root, **kw):
    req = {"id": kw.pop("id", "r1"), "at": time.time(), "commit": "abc1234"}
    req.update(kw)
    hotreload.write_json(hotreload.request_path(root), req)
    return req


def test_a_deploy_request_is_applied_once_and_answered(donna, root,
                                                       monkeypatch):
    calls = []
    monkeypatch.setattr(hotreload, "reload_modules",
                        lambda names: calls.append(list(names)) or list(names))
    tasks = donna.tasks = types.SimpleNamespace(store=None)
    _request(root, hot=["donna.voice", "donna.nope"], core=[])
    donna.deploy_tick(now=time.time() + 10)
    res = hotreload.read_json(hotreload.result_path(root, "r1"))
    assert res["ok"] and res["reloaded"] == ["donna.voice"]
    assert calls == [["donna.voice"]]
    assert donna.tasks is tasks and donna.restart_wanted is None
    live = hotreload.read_json(hotreload.live_path(root))
    assert live["commit"] == "abc1234" and live["pid"] == os.getpid()
    donna.deploy_tick(now=time.time() + 20)
    assert calls == [["donna.voice"]]            # once


def test_a_deploy_waits_while_a_reply_is_being_written(donna, root,
                                                       monkeypatch):
    monkeypatch.setattr(daemon, "RELOAD_WAIT", 0.1)
    monkeypatch.setattr(hotreload, "reload_modules", lambda names: names)
    req = _request(root, hot=["donna.voice"], core=[])
    with donna.gate.shared():
        done = []
        t = threading.Thread(target=lambda: done.append(
            donna.apply_deploy(req)))
        t.start()
        t.join(5)
    assert done == [None]                        # retried next tick
    assert not os.path.exists(hotreload.result_path(root, "r1"))
    assert donna.apply_deploy(req)["ok"]


def test_a_failed_reload_keeps_old_code_and_falls_back_to_a_restart(
        donna, root, monkeypatch):
    def boom(names):
        raise SyntaxError("bad")
    monkeypatch.setattr(hotreload, "reload_modules", boom)
    res = donna.apply_deploy(_request(root, hot=["donna.brain"], core=[]))
    assert not res["ok"] and "SyntaxError" in res["error"]
    assert any("hot reload failed" in f for f in donna.restart_wanted)


class _Store:
    def __init__(self, rows):
        self.rows = rows

    def in_states(self, states):
        return [r for r in self.rows if r["state"] in states]


def test_core_changes_restart_only_when_nothing_would_be_interrupted(
        donna, root):
    now = time.time()
    rows = [{"title": "LinkedIn research", "state": "running",
             "updated": now}]
    donna.tasks = types.SimpleNamespace(store=_Store(rows))
    res = donna.apply_deploy(_request(root, hot=[], core=["donna/tasks.py"]))
    assert res["ok"] and res["restart_pending"] == ["donna/tasks.py"]
    assert "LinkedIn research" in donna.idle_reason(now)
    assert not donna.idle_restart_check(now)
    assert "LinkedIn" in hotreload.read_json(
        hotreload.live_path(root))["restart_waiting_on"]
    rows[0].update(state="waiting_input", updated=now - 60)
    assert donna.idle_reason(now)                # just asked: still busy
    rows[0].update(updated=now - 2 * 3600)       # asked long ago: resumable
    assert donna.idle_reason(now) == ""
    assert not donna.idle_restart_check(now)     # idle twice in a row ...
    assert donna.idle_restart_check(now + 15)
    assert donna.stop.is_set() and donna.restart_exit
    donna.gate.release()


def test_an_overdue_restart_stops_waiting_for_running_tasks(donna, root):
    # With tasks running back to back, a core deploy could wait for weeks.
    # After RESTART_MAX_WAIT queued/running tasks no longer block (they
    # resume from their sessions); a pending approval still does.
    now = time.time()
    rows = [{"title": "Site build", "state": "running", "updated": now},
            {"title": "Next one", "state": "queued", "updated": now}]
    donna.tasks = types.SimpleNamespace(store=_Store(rows))
    donna.apply_deploy(_request(root, hot=[], core=["donna/tasks.py"]))
    since = donna.restart_since
    assert since and not donna.restart_overdue(now)
    assert "Site build" in donna.idle_reason(now)
    donna.apply_deploy(_request(root, hot=[], core=["donna/kb.py"]))
    assert donna.restart_since == since          # the oldest change counts
    assert hotreload.read_json(hotreload.live_path(root))[
        "restart_pending_since"] == since
    later = since + daemon.RESTART_MAX_WAIT + 1
    assert donna.restart_overdue(later)
    rows.append({"title": "Send the email", "state": "waiting_approval",
                 "updated": later})
    assert "Send the email" in donna.idle_reason(later)
    rows.pop()
    assert donna.idle_reason(later) == ""
    assert not donna.idle_restart_check(later)
    assert donna.idle_restart_check(later + 15)
    assert donna.stop.is_set() and donna.restart_exit
    donna.gate.release()


def test_a_restart_pending_from_before_the_clock_still_comes_due(donna, root):
    # A daemon with core files already waiting when this code is hot
    # loaded (restart_since defaults to 0) and the old apply_deploy frame
    # queuing more without setting it. The clock starts when first seen.
    rows = [{"title": "Site build", "state": "running", "updated": 0}]
    donna.tasks = types.SimpleNamespace(store=_Store(rows))
    donna.restart_wanted, donna.restart_since = ["donna/tasks.py"], 0.0
    seen = time.time()
    assert "Site build" in donna.idle_reason(seen)
    assert donna.restart_since == seen
    assert donna.idle_reason(seen + daemon.RESTART_MAX_WAIT + 1) == ""


def test_a_reply_or_a_call_still_blocks_an_overdue_restart(donna, root):
    donna.apply_deploy(_request(root, hot=[], core=["donna/tasks.py"]))
    later = donna.restart_since + daemon.RESTART_MAX_WAIT + 1
    donna.calls = types.SimpleNamespace(active=lambda: True)
    assert donna.idle_reason(later) == "on a FaceTime call"
    donna.calls = None
    assert donna.idle_reason(later) == ""


def test_a_roadmap_being_made_keeps_the_daemon_busy(donna):
    import threading
    gate = threading.Event()
    t = threading.Thread(target=gate.wait, daemon=True)
    t.start()
    donna.__dict__["_roadmap_threads"] = {"alex": t}
    assert "roadmap" in donna.idle_reason()
    gate.set()
    t.join(5)
    assert donna.idle_reason() == ""


def test_outreach_being_prepared_keeps_the_daemon_busy(donna):
    import threading
    gate = threading.Event()
    t = threading.Thread(target=gate.wait, daemon=True)
    t.start()
    donna.__dict__["_outreach_threads"] = {"alex": t}
    assert "outreach" in donna.idle_reason()
    gate.set()
    t.join(5)
    assert donna.idle_reason() == ""


def test_ajap_run_and_signin_keep_the_daemon_busy(donna):
    host = types.SimpleNamespace(is_running=lambda pid: pid == "alex",
                                 is_paused=lambda pid: False)
    donna.ajap_host = host
    assert "AJAP" in donna.idle_reason()
    donna.ajap_host = None
    donna.signin.pending = lambda pid: [{"service": "brightspace"}] \
        if pid == "alex" else []
    assert "sign-in" in donna.idle_reason()


# ------------------------------------------------------------ messages
def test_a_turn_cut_off_by_a_crash_is_answered_once_after_the_restart(
        root, fake_llm):  # noqa: F811
    io = FakeIO()
    d = daemon.Donna(io=io, root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    for pid in persons.IDS:
        d.poll_person(pid)
    io.say("alex", "add milk to my list")

    def killed(*a, **kw):
        raise KeyboardInterrupt        # the process dies mid-turn
    fake_llm.reply = killed
    with pytest.raises(KeyboardInterrupt):
        d.poll_person("alex")
    assert io.texts("alex") == []
    d.shutdown()

    fake_llm.reply = "added"
    d2 = daemon.Donna(io=io, root=root, use_ajap=False,
                      capabilities=types.SimpleNamespace())
    assert d2.replay_inflight("alex") == 1
    assert io.texts("alex") == ["added"]
    assert "restarted while answering" in fake_llm.runs[-1]["prompt"] + \
        str(fake_llm.runs[-1])
    assert d2.poll_person("alex") == 0          # not read again
    assert d2.replay_inflight("alex") == 0      # not replayed again
    d2.shutdown()


def test_a_normal_turn_leaves_nothing_to_replay_and_stale_ones_drop(
        donna, fake_llm):
    donna.io.say("alex", "hi")
    assert donna.poll_person("alex") == 1
    assert donna.kb("alex").get("inflight") is None
    donna.kb("alex").set("inflight", {"at": time.time() - 7200,
                                       "new": [{"text": "old", "when": 1}]})
    runs = len(fake_llm.runs)
    assert donna.replay_inflight("alex") == 0
    assert len(fake_llm.runs) == runs


# ------------------------------------------------------------ for real
SCRIPT = r"""
import json, os, sys, time, types
sys.dont_write_bytecode = True
from donna import daemon, hotreload, llm, persons
from donna.messages import FakeIO

prompts = []
def run(prompt, system, **kw):
    prompts.append(prompt)
    return llm.Result(text="ok")
llm.run = run
llm.text = lambda *a, **k: "{}"

root = os.environ["DONNA_DATA_DIR"]
d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                 capabilities=types.SimpleNamespace())
d.transcribe = lambda m: (f"hello {m['rowid']}", "")
tasks = d.tasks = types.SimpleNamespace(store=None, marker="live tasks")
kb = d.kb("alex")
for pid in persons.IDS:
    d.poll_person(pid)
clip = os.path.join(root, "a.caf")
open(clip, "wb").write(b"caf")
voice = {"path": clip, "mime": "", "uti": "com.apple.coreaudio-format",
         "name": "Audio Message.caf"}
d.io.say("alex", "", attachments=[voice], is_audio=True)
d.poll_person("alex")
before = prompts[-1]
old_class = type(d)

src = open("donna/voice.py").read()
open("donna/voice.py", "w").write(src.replace('TAG = "(voice message) "',
                                              'TAG = "(VOICE V2) "'))
src = open("donna/daemon.py").read()
open("donna/daemon.py", "w").write(src.replace(
    "    # ------------------------------------------------------------ deploys",
    "    def hot_marker(self):\n        return 'v2'\n\n"
    "    # ------------------------------------------------------------ deploys"))
hotreload.write_json(hotreload.request_path(root), {
    "id": "e2e", "at": time.time(), "commit": "new",
    "hot": ["donna.voice", "donna.brain", "donna.daemon"], "core": []})
d.deploy_tick(now=time.time() + 60)
res = hotreload.read_json(hotreload.result_path(root, "e2e"))
d.io.say("alex", "", attachments=[voice], is_audio=True)
d.poll_person("alex")
print(json.dumps({
    "res": res, "before": before, "after": prompts[-1],
    "marker": getattr(d, "hot_marker", lambda: None)(),
    "new_class": type(d) is not old_class,
    "same_tasks": d.tasks is tasks, "same_kb": d.kb("alex") is kb,
    "replies": d.io.texts("alex")}))
"""


def test_real_modules_reload_in_a_running_daemon(tmp_path):
    work = tmp_path / "code"
    ignore = shutil.ignore_patterns("__pycache__", "gui")
    for pkg_name in ("donna", "ajap"):
        shutil.copytree(os.path.join(REPO, pkg_name), work / pkg_name,
                        ignore=ignore)
    if 'TAG = "(voice message) "' not in (work / "donna" / "voice.py") \
            .read_text():
        pytest.skip("voice.TAG changed; update this test")
    env = dict(os.environ, DONNA_DATA_DIR=str(tmp_path / "data"),
               DONNA_WORKSPACE_ROOT=str(tmp_path / "ws"),
               PYTHONPATH=str(work))
    done = subprocess.run([sys.executable, "-c", SCRIPT], cwd=work, env=env,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["res"]["ok"], out["res"]
    assert out["res"]["reloaded"] == ["donna.voice", "donna.brain",
                                      "donna.daemon"]
    assert "(voice message) hello" in out["before"]
    assert "(VOICE V2) hello" in out["after"]            # new code, live
    assert out["marker"] == "v2" and out["new_class"]
    assert out["same_tasks"] and out["same_kb"]          # nothing restarted
    assert out["replies"] == ["ok", "ok"]


# ------------------------------------------------------------ deploy CLI
def _sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def test_prod_only_goes_live_with_code_that_is_pushed(tmp_path, monkeypatch):
    from donna import deploy
    origin, prod = tmp_path / "origin.git", tmp_path / "prod"
    _sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    _sh(tmp_path, "git", "clone", "-q", str(origin), str(prod))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        _sh(prod, "git", "config", k, v)
    (prod / "a.txt").write_text("1")
    _sh(prod, "git", "add", "a.txt")
    _sh(prod, "git", "commit", "-qm", "one")
    _sh(prod, "git", "push", "-q", "origin", "HEAD:main")
    monkeypatch.setattr(deploy, "PROD", str(prod))
    old, new = deploy.pull_prod()
    assert old == new
    (prod / "a.txt").write_text("2")             # a direct edit in prod
    with pytest.raises(deploy.DeployError, match="direct edits"):
        deploy.pull_prod()
    _sh(prod, "git", "commit", "-qam", "local only")   # committed, not pushed
    with pytest.raises(deploy.DeployError, match="aren't pushed"):
        deploy.pull_prod()


def test_direct_edits_ignores_runtime_data_even_on_the_first_line(tmp_path):
    import subprocess
    from donna import deploy as dep
    repo = str(tmp_path)
    run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True,
                                    capture_output=True)
    run("init", "-q")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "ajap.db").write_text("a")
    (tmp_path / "code.py").write_text("a")
    run("add", ".")
    run("commit", "-qm", "x")
    (tmp_path / "data" / "ajap.db").write_text("b")      # " M data/ajap.db"
    assert dep.direct_edits(repo) == []
    (tmp_path / "code.py").write_text("b")
    assert dep.direct_edits(repo) == ["code.py"]
