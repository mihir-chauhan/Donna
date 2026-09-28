"""TaskManager lifecycle with the Agent SDK client faked out."""

import asyncio
import os
import threading
import time

import pytest

from claude_agent_sdk import (AssistantMessage, ResultMessage, SystemMessage, TaskNotificationMessage,
                              TaskStartedMessage, TextBlock)

from donna.tasks import TaskManager


def _result(text, sid="sess-1", is_error=False):
    return ResultMessage(subtype="error_during_execution" if is_error else "success", duration_ms=5,
                         duration_api_ms=5, is_error=is_error, num_turns=1, session_id=sid,
                         total_cost_usd=0.01, result=text)


class FakeClient:
    """Runs a scripted coroutine `script(fake, prompt)` per query; yields its messages."""

    instances = []

    def __init__(self, options, script):
        self.options = options
        self.script = script
        self.queue: asyncio.Queue | None = None
        self.prompts = []
        self.connected = False
        self.disconnected = False
        FakeClient.instances.append(self)

    @property
    def task_id(self):
        return self.options.env["DONNA_TASK_ID"]

    async def connect(self):
        self.connected = True
        self.queue = asyncio.Queue()

    async def query(self, prompt):
        self.prompts.append(prompt)
        asyncio.get_running_loop().create_task(self._drive(prompt))

    async def _drive(self, prompt):
        try:
            await self.queue.put(SystemMessage(subtype="init", data={"session_id": "sess-1", "model": "fake"}))
            msgs = await self.script(self, prompt)
            for m in msgs:
                await self.queue.put(m)
        except Exception as e:  # surface as an error result
            await self.queue.put(_result(f"script error {e!r}", is_error=True))

    async def receive_messages(self):
        while True:
            m = await self.queue.get()
            if m == "sleep":
                await asyncio.sleep(0.3)
                continue
            yield m

    async def disconnect(self):
        self.disconnected = True

    # helpers the scripts use
    def mgr_tools(self, tm):
        return tm._rt[self.task_id].tools

    async def call_hook(self, tool_name, tool_input):
        hook = self.options.hooks["PreToolUse"][0].hooks[0]
        return await hook({"tool_name": tool_name, "tool_input": tool_input, "cwd": self.options.cwd},
                          "tu1", {"signal": None})


class Harness:
    def __init__(self, tmp_path, script, **kw):
        self.notes = []
        self.approvals = []
        self._n = 0
        self.lock = threading.Lock()

        def notify(pid, text):
            self.notes.append((pid, text))

        def request_approval(pid, tid, kind, summary):
            with self.lock:
                self._n += 1
                aid = f"a{self._n}"
            self.approvals.append((aid, pid, tid, kind, summary))
            return aid

        kw.setdefault("notify_interval", 0)
        self.tm = TaskManager(str(tmp_path / "data"), notify, request_approval,
                              workspace_root=str(tmp_path / "ws"),
                              client_factory=lambda opts: FakeClient(opts, lambda c, p: script(self, c, p)),
                              **kw)

    def wait_for(self, pred, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.02)
        return False


@pytest.fixture(autouse=True)
def _reset():
    FakeClient.instances.clear()
    yield


def test_general_task_lifecycle(tmp_path):
    async def script(h, c, prompt):
        tools = c.mgr_tools(h.tm)
        await tools["report_progress"].handler({"message": "Plan ready"})
        out = tmp_path / "ws" / "Sam" / "hello.txt"
        await tools["add_artifact"].handler({"path_or_url": str(out), "label": "file"})
        return [AssistantMessage(content=[TextBlock("Made hello.txt")], model="m"),
                _result("Created hello.txt. Site: https://sam.github.io/x")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "general", "Make a hello file please")
    st = h.tm.wait(tid, 5)
    assert st["state"] == "done"
    assert st["kind"] == "general"
    assert st["folder"].startswith(str(tmp_path / "ws" / "Sam"))
    assert "https://sam.github.io/x" in st["artifacts"]
    assert any("Plan ready" in t for _, t in h.notes)
    assert any("Created hello.txt" in t for _, t in h.notes)
    c = FakeClient.instances[0]
    assert c.options.permission_mode == "bypassPermissions"
    assert c.options.cwd == st["folder"]
    assert c.options.env["ANTHROPIC_API_KEY"] == ""
    assert "donna_task" in c.options.mcp_servers
    assert c.options.setting_sources == ["user", "project"]
    assert c.disconnected
    assert h.tm.store.get(tid)["session_id"] == "sess-1"
    h.tm.shutdown()


def test_ask_person_round_trip(tmp_path):
    answers = []

    async def script(h, c, prompt):
        r = await c.mgr_tools(h.tm)["ask_person"].handler({"question": "Blue or green?"})
        answers.append(r["content"][0]["text"])
        return [_result("Used green.")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "project", "Build a site")
    assert h.wait_for(lambda: h.tm.status("alex", tid)[0]["state"] == "waiting_input")
    st = h.tm.status("alex", tid)[0]
    assert st["question"] == "Blue or green?"
    assert any("Blue or green?" in t and pid == "alex" for pid, t in h.notes)
    assert h.tm.reply("alex", tid, "green")
    assert h.tm.wait(tid, 5)["state"] == "done"
    assert answers == ["The person answered: green"]
    h.tm.shutdown()


def test_ask_timeout_continues(tmp_path):
    answers = []

    async def script(h, c, prompt):
        r = await c.mgr_tools(h.tm)["ask_person"].handler({"question": "?"})
        answers.append(r["content"][0]["text"])
        return [_result("ok")]

    h = Harness(tmp_path, script, ask_timeout=0.2)
    tid = h.tm.start_task("me", "general", "x")
    assert h.tm.wait(tid, 5)["state"] == "done"
    assert "didn't answer" in answers[0]
    h.tm.shutdown()


@pytest.mark.parametrize("approve", [True, False])
def test_approval_gate_blocks_until_resolved(tmp_path, approve):
    decisions = []

    async def script(h, c, prompt):
        allowed = await c.call_hook("Bash", {"command": "brew install node"})
        decisions.append(("brew", allowed))
        d = await c.call_hook("Bash", {"command": "vercel domains buy lunch.dev"})
        decisions.append(("buy", d))
        return [_result("finished")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "project", "Site with a domain")
    assert h.wait_for(lambda: h.tm.status("me", tid)[0]["state"] == "waiting_approval")
    assert len(h.approvals) == 1
    aid, pid, t, kind, summary = h.approvals[0]
    assert (pid, t, kind) == ("me", tid, "spend") and "domains buy" in summary
    time.sleep(0.1)
    assert len(decisions) == 1          # still blocked on the purchase
    h.tm.resolve_approval(aid, approve, "ok" if approve else "too pricey")
    assert h.tm.wait(tid, 5)["state"] == "done"
    assert decisions[0] == ("brew", {})
    out = decisions[1][1]["hookSpecificOutput"]
    assert out["permissionDecision"] == ("allow" if approve else "deny")
    if not approve:
        assert "too pricey" in out["permissionDecisionReason"]
    rows = h.tm.store.approvals_for(tid)
    assert rows[0]["approved"] == int(approve)
    h.tm.shutdown()


def test_approval_timeout_denies(tmp_path):
    decisions = []

    async def script(h, c, prompt):
        decisions.append(await c.call_hook("Bash", {"command": "echo hi | mail -s x prof@example.edu"}))
        return [_result("done")]

    h = Harness(tmp_path, script, approval_timeout=0.2)
    tid = h.tm.start_task("me", "general", "email prof")
    assert h.tm.wait(tid, 5)["state"] == "done"
    assert decisions[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert h.approvals[0][3] == "send"
    h.tm.shutdown()


def test_early_resolution_before_wait(tmp_path):
    """Core may resolve inside request_approval (e.g. auto policy) before the hook waits."""
    decisions = []

    async def script(h, c, prompt):
        decisions.append(await c.call_hook("Bash", {"command": "sendmail -t < m.eml"}))
        return [_result("done")]

    h = Harness(tmp_path, script)
    orig = h.tm._request_approval

    def eager(pid, tid, kind, summary):
        aid = orig(pid, tid, kind, summary)
        h.tm._approval_task[aid] = tid
        h.tm.resolve_approval(aid, True, "")
        return aid
    h.tm._request_approval = eager
    tid = h.tm.start_task("me", "general", "x")
    assert h.tm.wait(tid, 5)["state"] == "done"
    assert decisions[0]["hookSpecificOutput"]["permissionDecision"] == "allow"
    h.tm.shutdown()


def test_cancel_running_task(tmp_path):
    async def script(h, c, prompt):
        await asyncio.sleep(30)
        return [_result("never")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "research", "long research")
    assert h.wait_for(lambda: h.tm.status("me", tid)[0]["state"] == "running")
    assert not h.tm.cancel("alex", tid)          # other person can't cancel it
    assert h.tm.cancel("me", tid)
    st = h.tm.wait(tid, 5)
    assert st["state"] == "cancelled"
    assert h.wait_for(lambda: FakeClient.instances[0].disconnected)
    h.tm.shutdown()


def test_cancel_while_waiting_for_answer(tmp_path):
    async def script(h, c, prompt):
        await c.mgr_tools(h.tm)["ask_person"].handler({"question": "?"})
        return [_result("x")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "general", "x")
    assert h.wait_for(lambda: h.tm.status("me", tid)[0]["state"] == "waiting_input")
    h.tm.cancel("me", tid)
    assert h.tm.wait(tid, 5)["state"] == "cancelled"
    h.tm.shutdown()


def test_per_person_isolation_and_concurrency(tmp_path):
    release = threading.Event()
    running = []

    async def script(h, c, prompt):
        running.append(c.task_id)
        while not release.is_set():
            await asyncio.sleep(0.02)
        return [_result("ok")]

    import inspect
    from donna.tasks import TaskManager
    assert inspect.signature(TaskManager).parameters[
        "per_person_concurrency"].default == 5      # prod default
    h = Harness(tmp_path, script, per_person_concurrency=2)
    a = [h.tm.start_task("me", "general", f"task {i}") for i in range(3)]
    b = h.tm.start_task("alex", "general", "alex task")
    assert h.wait_for(lambda: len(running) == 3)
    time.sleep(0.2)
    assert len(running) == 3          # 2 for Sam + 1 for Alex; the third of Sam's is queued
    states = sorted(t["state"] for t in h.tm.status("me"))
    assert states == ["queued", "running", "running"]
    assert [t["id"] for t in h.tm.status("alex")] == [b]
    assert all(t["id"] in a for t in h.tm.status("me"))
    assert h.tm.status("alex", a[0]) == []
    assert not h.tm.reply("alex", a[0], "hi")
    release.set()
    for t in a + [b]:
        assert h.tm.wait(t, 5)["state"] == "done"
    h.tm.shutdown()


def test_waiting_task_frees_slot(tmp_path):
    async def script(h, c, prompt):
        if "ASKME" in prompt:
            await c.mgr_tools(h.tm)["ask_person"].handler({"question": "?"})
        return [_result("ok")]

    h = Harness(tmp_path, script, per_person_concurrency=1)
    t1 = h.tm.start_task("me", "general", "ASKME something")
    assert h.wait_for(lambda: h.tm.status("me", t1)[0]["state"] == "waiting_input")
    t2 = h.tm.start_task("me", "general", "quick job")
    assert h.tm.wait(t2, 5)["state"] == "done"      # ran while t1 waited
    h.tm.reply("me", t1, "yes")
    assert h.tm.wait(t1, 5)["state"] == "done"
    h.tm.shutdown()


def test_reply_while_running_becomes_followup_turn(tmp_path):
    gate = threading.Event()

    async def script(h, c, prompt):
        if len(c.prompts) == 1:
            while not gate.is_set():
                await asyncio.sleep(0.02)
            return [_result("first turn")]
        return [_result("handled: " + prompt[-20:])]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "general", "x")
    assert h.wait_for(lambda: h.tm.status("me", tid)[0]["state"] == "running")
    h.tm.reply("me", tid, "also make it blue")
    gate.set()
    st = h.tm.wait(tid, 5)
    assert st["state"] == "done"
    assert "also make it blue" in FakeClient.instances[0].prompts[1]
    assert "handled" in st["result"]
    h.tm.shutdown()


def test_reply_after_done_resumes_session(tmp_path):
    async def script(h, c, prompt):
        return [_result("ok " + str(len(FakeClient.instances)))]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "general", "x")
    assert h.tm.wait(tid, 5)["state"] == "done"
    h.tm.reply("me", tid, "one more thing")
    assert h.wait_for(lambda: len(FakeClient.instances) == 2)
    assert h.tm.wait(tid, 5)["state"] == "done"
    assert FakeClient.instances[1].options.resume == "sess-1"
    assert "one more thing" in FakeClient.instances[1].prompts[0]
    h.tm.shutdown()


def test_error_result_marks_failed(tmp_path):
    async def script(h, c, prompt):
        return [_result("boom", is_error=True)]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "deck", "deck")
    assert h.tm.wait(tid, 5)["state"] == "failed"
    assert any("failed" in t for _, t in h.notes)
    h.tm.shutdown()


def test_restart_recovery_resumes(tmp_path):
    block = threading.Event()

    async def script(h, c, prompt):
        while not block.is_set():
            await asyncio.sleep(0.02)
        return [_result("resumed ok")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "project", "long project")
    assert h.wait_for(lambda: h.tm.store.get(tid)["session_id"] == "sess-1")
    h.tm.shutdown()
    assert h.tm.store is not None
    FakeClient.instances.clear()
    block.set()
    h2 = Harness(tmp_path, script)
    st = h2.tm.wait(tid, 5)
    assert st["state"] == "done" and st["result"] == "resumed ok"
    c = FakeClient.instances[0]
    assert c.options.resume == "sess-1"
    assert "restarted" in c.prompts[0]
    h2.tm.shutdown()


def test_notifications_rate_limited(tmp_path):
    async def script(h, c, prompt):
        t = c.mgr_tools(h.tm)
        for i in range(5):
            await t["report_progress"].handler({"message": f"step {i}"})
        return [_result("done")]

    h = Harness(tmp_path, script, notify_interval=3600)
    tid = h.tm.start_task("me", "general", "x")
    h.tm.wait(tid, 5)
    progress = [t for _, t in h.notes if "step" in t]
    assert progress == [f"{h.tm.status('me', tid)[0]['title']}: step 0"]
    assert h.tm.status("me", tid)[0]["state"] == "done"
    h.tm.shutdown()


def test_task_logs_written(tmp_path):
    async def script(h, c, prompt):
        return [AssistantMessage(content=[TextBlock("hi")], model="m"), _result("ok")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "general", "x")
    h.tm.wait(tid, 5)
    log = (tmp_path / "data" / "task_logs" / f"{tid}.jsonl").read_text()
    assert '"event": "start"' in log and '"event": "result"' in log
    h.tm.shutdown()


def _started(tid):
    return TaskStartedMessage(subtype="task_started", data={}, task_id=tid, description="research",
                              uuid="u", session_id="sess-1")


def _notified(tid):
    return TaskNotificationMessage(subtype="task_notification", data={}, task_id=tid, status="completed",
                                   output_file="", summary="done", uuid="u", session_id="sess-1")


def test_waits_for_background_subagents(tmp_path):
    async def script(h, c, prompt):
        if len(c.prompts) > 1:
            return [_result("nudged")]
        return [_started("b1"), _started("b2"), _result("started two researchers, waiting"),
                "sleep", _notified("b1"), "sleep", _notified("b2"),
                AssistantMessage(content=[TextBlock("Report written")], model="m"),
                _result("Here are 3 lunch spots")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "research", "lunch")
    st = h.tm.wait(tid, 5)
    assert st["state"] == "done" and st["result"] == "Here are 3 lunch spots"
    assert len(FakeClient.instances[0].prompts) == 1
    h.tm.shutdown()


def test_nudges_when_cli_does_not_resume(tmp_path):
    async def script(h, c, prompt):
        if len(c.prompts) > 1:
            return [_result("final after nudge")]
        return [_started("b1"), _result("waiting"), "sleep", _notified("b1")]

    h = Harness(tmp_path, script, bg_resume_wait=0.3)
    tid = h.tm.start_task("me", "research", "lunch")
    st = h.tm.wait(tid, 5)
    assert st["result"] == "final after nudge"
    assert "background subagents have finished" in FakeClient.instances[0].prompts[1]
    h.tm.shutdown()


# ------------------------------------------------------------ profiles / guards

def test_small_research_is_one_cheap_agent(tmp_path):
    async def script(h, c, prompt):
        return [_result("3 spots: North Library basement, Main Library, East Hall")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "research", "quiet study spots w coffee", size="small")
    st = h.tm.wait(tid, 5)
    assert st["state"] == "done" and st["size"] == "small"
    o = FakeClient.instances[0].options
    assert o.agents is None                     # no researcher subagents
    assert o.setting_sources == [] and o.skills is None
    assert o.effort == "medium" and o.max_budget_usd == 3.0
    assert "RESEARCH (small)" in o.system_prompt["append"]
    h.tm.shutdown()


def test_large_research_uses_sonnet_researchers(tmp_path):
    async def script(h, c, prompt):
        return [_result("report")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "research", "deep market study", size="large")
    h.tm.wait(tid, 5)
    o = FakeClient.instances[0].options
    assert o.agents["researcher"].model == "sonnet"
    assert o.effort == "high" and o.max_budget_usd is None
    assert "RESEARCH (large)" in o.system_prompt["append"]
    h.tm.shutdown()


def test_old_task_databases_get_the_size_column(tmp_path):
    import sqlite3
    from donna._task_store import TaskStore
    path = tmp_path / "tasks.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, person_id TEXT NOT NULL, kind TEXT NOT NULL, "
               "title TEXT NOT NULL, brief TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', workspace TEXT "
               "NOT NULL, folder TEXT NOT NULL, state TEXT NOT NULL, session_id TEXT, started REAL NOT NULL, "
               "updated REAL NOT NULL, last_update TEXT NOT NULL DEFAULT '', artifacts TEXT NOT NULL "
               "DEFAULT '[]', pending_question TEXT, pending_replies TEXT NOT NULL DEFAULT '[]', result TEXT "
               "NOT NULL DEFAULT '', cost_usd REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '')")
    db.execute("INSERT INTO tasks (id, person_id, kind, title, brief, workspace, folder, state, started, "
               "updated) VALUES ('t', 'me', 'general', 'x', 'x', '/w', '/w/x', 'done', 1, 1)")
    db.commit()
    db.close()
    st = TaskStore(str(path))
    assert st.get("t")["size"] == "small"
    st.close()


@pytest.mark.parametrize("cmd,denied", [
    ("pkill -f 'python -m http.server'", True),
    ("killall node", True),
    ("kill $(pgrep -f vite)", True),
    ("python -m http.server 8000 & SRV=$!; sleep 1; kill $SRV", False),
    ("echo pkill is bad > notes.txt", False),
])
def test_broad_kills_are_denied(tmp_path, cmd, denied):
    decisions = []

    async def script(h, c, prompt):
        decisions.append(await c.call_hook("Bash", {"command": cmd}))
        return [_result("done")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "project", "site")
    h.tm.wait(tid, 5)
    out = decisions[0].get("hookSpecificOutput") or {}
    assert (out.get("permissionDecision") == "deny") == denied
    if denied:
        assert "by the PID" in out["permissionDecisionReason"]
    assert h.approvals == []            # a guard, never a question for the person
    h.tm.shutdown()


def test_capability_email_send_in_a_task_is_gated(tmp_path):
    decisions = []

    async def script(h, c, prompt):
        decisions.append(await c.call_hook("mcp__donna__email_draft", {"to": ["p@x.com"], "body": "hi"}))
        decisions.append(await c.call_hook("mcp__donna__send_email_draft", {"draft_id": "d1"}))
        decisions.append(await c.call_hook("mcp__donna__create_event",
                                           {"title": "dinner", "start": "fri 7pm", "attendees": ["p@x.com"]}))
        return [_result("done")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "general", "email maya")
    assert h.wait_for(lambda: len(h.approvals) == 1)
    h.tm.resolve_approval(h.approvals[0][0], True)
    assert h.wait_for(lambda: len(h.approvals) == 2)
    h.tm.resolve_approval(h.approvals[1][0], False, "no invites")
    assert h.tm.wait(tid, 5)["state"] == "done"
    assert decisions[0] == {}
    assert decisions[1]["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert decisions[2]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert [a[3] for a in h.approvals] == ["send", "send"]
    h.tm.shutdown()


# ------------------------------------------------ isolation / restart-proof / replies

def _git_repo(tmp_path):
    import subprocess
    g = lambda *a, cwd=None: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd,
                                            check=True, capture_output=True)
    g("init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git"))
    r = tmp_path / "AJAP"
    g("clone", "-q", str(tmp_path / "origin.git"), str(r))
    (r / "app.py").write_text("x = 1\n")
    g("add", ".", cwd=r)
    g("commit", "-qm", "init", cwd=r)
    g("branch", "-M", "main", cwd=r)
    g("push", "-q", "-u", "origin", "main", cwd=r)
    return str(r)


def test_project_task_on_donnas_code_gets_its_own_worktree(tmp_path, monkeypatch):
    from donna import _task_isolation as iso
    repo = _git_repo(tmp_path)
    monkeypatch.setattr(iso, "AJAP_REPO", repo)
    monkeypatch.setattr(iso, "PROD_REPOS", {repo: ("data/",)})
    decisions = []

    async def script(h, c, prompt):
        decisions.append(await c.call_hook("Edit", {"file_path": repo + "/app.py"}))
        wt = h.tm.store.get(c.task_id)["worktrees"][0]["path"]
        decisions.append(await c.call_hook("Edit", {"file_path": wt + "/app.py"}))
        return [_result("fixed")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "project", "Fix the reply bug in Donna's code")
    st = h.tm.wait(tid, 10)
    assert st["state"] == "done" and st["mode"] == "ship"
    wt = st["worktrees"][0]
    assert wt["path"] == f"{repo}-task-{tid}" and wt["branch"] == f"task/{tid}"
    assert os.path.isfile(os.path.join(wt["path"], "app.py"))
    o = FakeClient.instances[0].options
    assert wt["path"] in o.system_prompt["append"] and wt["path"] in o.add_dirs
    assert decisions[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert wt["path"] in decisions[0]["hookSpecificOutput"]["permissionDecisionReason"]
    assert decisions[1] == {}
    h.tm.shutdown()


def test_unrelated_project_gets_no_worktree(tmp_path):
    async def script(h, c, prompt):
        return [_result("ok")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "project", "Build a smart DJ web app")
    st = h.tm.wait(tid, 5)
    assert st["worktrees"] == [] and "Mode: SHIP" in FakeClient.instances[0].options.system_prompt["append"]
    h.tm.shutdown()


def test_scout_task_is_read_only_outside_its_folder(tmp_path):
    decisions = []

    async def script(h, c, prompt):
        folder = h.tm.store.get(c.task_id)["folder"]
        decisions.append(await c.call_hook("Write", {"file_path": os.path.join(folder, "report.md")}))
        decisions.append(await c.call_hook("Write", {"file_path": os.path.expanduser("~/Desktop/x.md")}))
        decisions.append(await c.call_hook("Bash", {"command": "git push origin main"}))
        return [_result("report")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "research", "compare laptops")
    st = h.tm.wait(tid, 5)
    assert st["mode"] == "scout"
    assert decisions[0] == {}
    assert [d["hookSpecificOutput"]["permissionDecision"] for d in decisions[1:]] == ["deny", "deny"]
    assert "SCOUT" in FakeClient.instances[0].options.system_prompt["append"]
    log = (tmp_path / "data" / "task_logs" / f"{tid}.jsonl").read_text()
    assert log.count('"denied_isolation"') == 2
    h.tm.shutdown()


def test_a_broad_recursive_rm_is_denied_for_a_ship_task_too(tmp_path):
    decisions = []

    async def script(h, c, prompt):
        decisions.append(await c.call_hook("Bash", {"command": "rm -rf build"}))
        decisions.append(await c.call_hook("Bash", {"command": "rm -rf ~/"}))
        return [_result("ok")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "project", "Build a smart DJ web app")
    h.tm.wait(tid, 5)
    assert decisions[0] == {}
    assert decisions[1]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Recursive delete blocked" in decisions[1]["hookSpecificOutput"]["permissionDecisionReason"]
    h.tm.shutdown()


def test_recovery_after_a_reboot_says_background_work_is_gone(tmp_path, monkeypatch):
    import donna.tasks as tasks_mod
    block = threading.Event()

    async def script(h, c, prompt):
        while not block.is_set():
            await asyncio.sleep(0.02)
        return [_result("resumed")]

    monkeypatch.setattr(tasks_mod, "boot_time", lambda: 1000.0)
    h = Harness(tmp_path, script)
    tid = h.tm.start_task("alex", "project", "render videos")
    assert h.wait_for(lambda: h.tm.store.get(tid)["session_id"] == "sess-1")
    assert h.tm.store.get(tid)["boot"] == 1000.0
    h.tm.shutdown()
    FakeClient.instances.clear()
    block.set()
    monkeypatch.setattr(tasks_mod, "boot_time", lambda: 5000.0)      # the Mac rebooted
    h2 = Harness(tmp_path, script)
    assert h2.tm.wait(tid, 5)["state"] == "done"
    c = FakeClient.instances[0]
    assert c.options.resume == "sess-1" and "rebooted" in c.prompts[0]
    h2.tm.shutdown()


def test_lost_session_restarts_fresh_from_the_folder(tmp_path):
    class Lost(FakeClient):
        async def connect(self):
            if self.options.resume:
                raise RuntimeError("Claude Code returned an error result: No conversation found with session ID: x")
            await super().connect()

    async def script(h, c, prompt):
        return [_result("picked up")]

    h = Harness(tmp_path, script)
    h.tm._client_factory = lambda opts: Lost(opts, lambda c, p: script(h, c, p))
    tid = h.tm.start_task("me", "general", "x")
    assert h.tm.wait(tid, 5)["state"] == "done"
    h.tm.reply("me", tid, "one more thing")                       # resumes sess-1: gone
    assert h.wait_for(lambda: len(FakeClient.instances) == 3)
    st = h.tm.wait(tid, 5)
    assert st["state"] == "done" and st["result"] == "picked up"
    fresh = FakeClient.instances[2]
    assert fresh.options.resume is None and "could not be restored" in fresh.prompts[0]
    log = (tmp_path / "data" / "task_logs" / f"{tid}.jsonl").read_text()
    assert '"resume_lost"' in log
    h.tm.shutdown()


def test_a_slow_cli_start_is_retried_not_failed(tmp_path):
    class Slow(FakeClient):
        async def connect(self):
            if len(FakeClient.instances) < 3:
                raise Exception("Control request timeout: initialize")
            await super().connect()

    async def script(h, c, prompt):
        return [_result("made it")]

    h = Harness(tmp_path, script, init_retry_waits=(0, 0))
    h.tm._client_factory = lambda opts: Slow(opts, lambda c, p: script(h, c, p))
    tid = h.tm.start_task("me", "general", "x")
    st = h.tm.wait(tid, 5)
    assert st["state"] == "done" and st["result"] == "made it"
    assert len(FakeClient.instances) == 3
    assert all(c.disconnected for c in FakeClient.instances)
    assert "Task from the person" in FakeClient.instances[2].prompts[0]
    log = (tmp_path / "data" / "task_logs" / f"{tid}.jsonl").read_text()
    assert log.count('"init_retry"') == 2 and '"event": "error"' not in log
    h.tm.shutdown()


def test_init_timeouts_give_up_after_the_retries(tmp_path):
    class Dead(FakeClient):
        async def connect(self):
            raise Exception("Control request timeout: initialize")

    async def script(h, c, prompt):
        return [_result("never")]

    h = Harness(tmp_path, script, init_retry_waits=(0,))
    h.tm._client_factory = lambda opts: Dead(opts, lambda c, p: script(h, c, p))
    tid = h.tm.start_task("me", "general", "x")
    st = h.tm.wait(tid, 5)
    assert st["state"] == "failed" and "initialize" in st["error"]
    assert len(FakeClient.instances) == 2
    h.tm.shutdown()


def test_other_connect_errors_are_not_retried(tmp_path):
    class Broken(FakeClient):
        async def connect(self):
            raise RuntimeError("CLI not found")

    async def script(h, c, prompt):
        return [_result("never")]

    h = Harness(tmp_path, script, init_retry_waits=(0, 0))
    h.tm._client_factory = lambda opts: Broken(opts, lambda c, p: script(h, c, p))
    tid = h.tm.start_task("me", "general", "x")
    assert h.tm.wait(tid, 5)["state"] == "failed"
    assert len(FakeClient.instances) == 1
    h.tm.shutdown()


def test_cancel_during_the_init_retry_wait_ends_the_task(tmp_path):
    class Slow(FakeClient):
        async def connect(self):
            raise Exception("Control request timeout: initialize")

    async def script(h, c, prompt):
        return [_result("never")]

    h = Harness(tmp_path, script, init_retry_waits=(30, 30))
    h.tm._client_factory = lambda opts: Slow(opts, lambda c, p: script(h, c, p))
    tid = h.tm.start_task("me", "general", "x")
    log = tmp_path / "data" / "task_logs" / f"{tid}.jsonl"
    assert h.wait_for(lambda: log.exists() and '"init_retry"' in log.read_text())
    h.tm.cancel("me", tid)
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "cancelled")
    time.sleep(0.2)
    assert len(FakeClient.instances) == 1 and FakeClient.instances[0].disconnected
    h.tm.shutdown()


def test_task_prompt_has_the_ambition_checklist():
    from donna import _task_prompts as prompts
    for kind, size in (("project", "small"), ("research", "large"), ("general", "small")):
        p = prompts.system_prompt("alex", kind, "/tmp/x", size=size)
        assert "Aim high" in p and "Outside judge" in p and "rawest material" in p
        assert "{" not in p.split("Aim high")[1].split("Task type")[0]


def test_finish_text_is_logged_for_the_watcher(tmp_path):
    async def script(h, c, prompt):
        return [_result("all done")]

    h = Harness(tmp_path, script)
    tid = h.tm.start_task("me", "general", "x")
    h.tm.wait(tid, 5)
    log = (tmp_path / "data" / "task_logs" / f"{tid}.jsonl").read_text()
    assert '"engine": 2' in log and '"event": "notified"' in log
    assert log.index('"event": "run"') < log.index('"event": "notified"')
    h.tm.shutdown()


def _started_by(tid, tool_use_id):
    return TaskStartedMessage(subtype="task_started", data={}, task_id=tid, description="bg",
                              uuid="u", session_id="sess-1", tool_use_id=tool_use_id)


def _notified_for(tid, tool_use_id):
    return TaskNotificationMessage(subtype="task_notification", data={}, task_id=tid, status="completed",
                                   output_file="", summary="done", uuid="u", session_id="sess-1",
                                   tool_use_id=tool_use_id)


def test_background_shells_of_a_finished_subagent_are_not_waited_for(tmp_path):
    from claude_agent_sdk import ToolUseBlock

    async def script(h, c, prompt):
        if len(c.prompts) > 1:
            return [_result("final")]
        return [
            AssistantMessage(content=[ToolUseBlock(id="tu_agent", name="Agent", input={})], model="m"),
            _started_by("agent1", "tu_agent"),
            AssistantMessage(content=[ToolUseBlock(id="tu_bash", name="Bash", input={"command": "until ..."})],
                             model="m", parent_tool_use_id="tu_agent"),
            _started_by("shell1", "tu_bash"),                     # the subagent's blocking shell
            _result("waiting on the renders"),
            "sleep", _notified_for("agent1", "tu_agent"),         # subagent ends; shell1 never reports
            AssistantMessage(content=[TextBlock("All rendered")], model="m"),
            _result("All rendered"),
        ]

    h = Harness(tmp_path, script, bg_timeout=30)
    tid = h.tm.start_task("alex", "project", "render")
    st = h.tm.wait(tid, 5)
    assert st["state"] == "done" and st["result"] == "All rendered"
    log = (tmp_path / "data" / "task_logs" / f"{tid}.jsonl").read_text()
    assert '"subtask_orphans_dropped"' in log and "shell1" in log
    h.tm.shutdown()


def test_replies_reach_a_task_waiting_on_background_work(tmp_path):
    release = threading.Event()

    async def script(h, c, prompt):
        if "while you were working" in prompt:
            return [_result("got it: " + prompt.splitlines()[-1])]
        async def later():
            while not release.is_set():
                await asyncio.sleep(0.02)
            await c.queue.put(_notified("b1"))
            await c.queue.put(_result("renders done"))
        asyncio.get_running_loop().create_task(later())
        return [_started("b1"), _result("waiting on renders")]

    h = Harness(tmp_path, script, reply_poll=0.05)
    tid = h.tm.start_task("alex", "project", "render")
    assert h.wait_for(lambda: h.tm.store.get(tid)["state"] == "running" and len(FakeClient.instances) == 1
                      and len(FakeClient.instances[0].prompts) == 1)
    time.sleep(0.2)
    h.tm.reply("alex", tid, "use LaTeX for formulas")
    c = FakeClient.instances[0]
    assert h.wait_for(lambda: len(c.prompts) == 2)                # delivered while b1 still runs
    assert "use LaTeX" in c.prompts[1]
    assert h.tm.store.get(tid)["state"] == "running"
    release.set()
    assert h.tm.wait(tid, 5)["state"] == "done"
    h.tm.shutdown()


def test_silent_background_work_gets_a_check_not_a_fake_finish(tmp_path):
    async def script(h, c, prompt):
        if "Nothing has been heard" in prompt:
            return [_result("checked: renders finished, all 12 videos ok")]
        return [_started("ghost"), _result("Waiting on the queue.")]

    h = Harness(tmp_path, script, bg_timeout=0.3, reply_poll=0.05)
    tid = h.tm.start_task("alex", "project", "render")
    st = h.tm.wait(tid, 5)
    assert st["result"] == "checked: renders finished, all 12 videos ok"
    h.tm.shutdown()
