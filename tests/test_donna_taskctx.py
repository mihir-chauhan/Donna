"""Task context: what background tasks are doing reaches Donna's context
(texts and calls), task_log reads a whole log, and every past session is
rendered into searchable history. Fake task store, logs and Claude Code
transcripts in a temp dir; nothing real is read."""
import asyncio
import json
import os
import time
import types

import pytest

from donna import brain, persons, taskctx, tools

from tests.test_donna import donna, fake_llm, root  # noqa: F401


class FakeStore:
    def __init__(self, rows):
        self.rows = rows

    def for_person(self, pid):
        return [r for r in self.rows if r["person_id"] == pid]


class FakeTM:
    def __init__(self, rows, logs_dir):
        self.store = FakeStore(rows)
        self.logs_dir = logs_dir

    def shutdown(self, *a, **k):
        pass

    def status(self, pid, task_id=None):
        return [{"id": r["id"], "title": r["title"], "state": r["state"]}
                for r in self.store.for_person(pid)
                if not task_id or r["id"] == task_id]


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def _jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


@pytest.fixture
def world(tmp_path, monkeypatch, root):  # noqa: F811
    projects = tmp_path / "claude-projects"
    monkeypatch.setenv("DONNA_CLAUDE_PROJECTS", str(projects))
    taskctx._cache.clear()
    taskctx._last_sync.clear()
    ws = persons.get("alex").workspace
    now = time.time()
    logs = str(tmp_path / "task_logs")
    dj = os.path.join(ws, "budget-app-fixes")
    old = os.path.join(ws, "old-brightspace")
    rows = [
        {"id": "aaaa1111", "person_id": "alex", "title": "Budget app fixes",
         "state": "running", "folder": dj, "session_id": "s1",
         "started": now - 3600, "updated": now - 60,
         "last_update": "Rebuilding the drop", "pending_question": None,
         "result": "", "error": "", "artifacts": [],
         "brief": "Fix the Rock Your Body transition"},
        {"id": "bbbb2222", "person_id": "alex", "title": "Old Brightspace",
         "state": "done", "folder": old, "session_id": "s2",
         "started": now - 9 * 86400, "updated": now - 8 * 86400,
         "last_update": "Done", "pending_question": None,
         "result": "Connected Brightspace via the MCP server.", "error": "",
         "artifacts": ["/x/REPORT.pdf"], "brief": "Brightspace upgrade"},
    ]
    _jsonl(os.path.join(logs, "aaaa1111.jsonl"), [
        {"t": now - 3600, "event": "start", "brief": "Fix the drop"},
        {"t": now - 600, "event": "tool", "name": "Bash",
         "input": '{"command": "python -m budgetapp xr make --pair rock", '
                  '"description": "Render the Rock Your Body transi'},
        {"t": now - 500, "event": "tool", "name": "Write",
         "input": json.dumps({"file_path": os.path.join(dj, "deliver",
                                                        "A-B.mp3"),
                              "content": "x" * 50})},
        {"t": now - 400, "event": "reply", "text": "Alex: make it punchier"},
        {"t": now - 300, "event": "text",
         "text": "Drop is 3 dB softer than the DJ's; boosting the kick."},
    ])
    _jsonl(str(projects / taskctx.slug(dj) / "s1.jsonl"), [
        {"type": "user", "timestamp": _iso(now - 3600),
         "message": {"content": "Task from the person: fix the drop"}},
        {"type": "assistant", "timestamp": _iso(now - 600),
         "message": {"content": [{"type": "tool_use", "name": "Bash",
                                  "input": {"command": "python -m budgetapp xr "
                                            "make --pair rock"}}]}},
        {"type": "user", "timestamp": _iso(now - 590),
         "message": {"content": [{"type": "tool_result", "is_error": True,
                                  "content": "ValueError: stem cache "
                                             "missing for body.m4a"}]}},
        {"type": "assistant", "timestamp": _iso(now - 300),
         "message": {"content": [{"type": "text", "text": "Drop is 3 dB "
                                  "softer than the DJ's; boosting the "
                                  "kick."}]}},
    ])
    _jsonl(os.path.join(logs, "bbbb2222.jsonl"), [
        {"t": now - 9 * 86400, "event": "start", "brief": "Brightspace"},
        {"t": now - 9 * 86400 + 60, "event": "text",
         "text": "Using brightspace-mcp-server v3.7.2 with SMS sign-in."},
        {"t": now - 8 * 86400, "event": "result", "is_error": False,
         "result": "Connected Brightspace via the MCP server."},
    ])
    # An older Claude Code session with no tasks.db row, and a chat turn
    # in the workspace itself (not a task: must be skipped).
    _jsonl(str(projects / (taskctx.slug(ws) + "-nightly-skills") / "n1.jsonl"),
           [{"type": "assistant", "timestamp": _iso(now - 5 * 86400),
             "message": {"content": [{"type": "text", "text":
                                      "Nightly scan: Claude Code 2.1.284 "
                                      "adds the advisor tool."}]}}])
    _jsonl(str(projects / taskctx.slug(ws) / "chat.jsonl"),
           [{"type": "assistant", "timestamp": _iso(now),
             "message": {"content": [{"type": "text",
                                      "text": "chat turn, not a task"}]}}])
    return types.SimpleNamespace(tm=FakeTM(rows, logs), now=now, dj=dj,
                                 ws=ws)


def test_digest_shows_what_a_running_task_is_actually_doing(world):
    block = taskctx.context_block(world.tm, "alex", world.now)
    assert "[aaaa1111] Budget app fixes — running" in block
    assert "Bash: Render the Rock Your Body transi" in block   # cut-off log
    assert "files written: deliver/A-B.mp3" in block
    assert "stem cache missing for body.m4a" in block           # transcript
    assert "Donna passed on: Alex: make it punchier" in block
    assert "its last words: Drop is 3 dB softer" in block
    assert "bbbb2222" not in block          # finished 8 days ago: history


def test_task_log_reads_a_whole_log_by_id_or_name(world):
    t = taskctx.find(world.tm, "alex", "budget app")
    assert t["id"] == "aaaa1111"
    text = taskctx.render(t, world.tm.logs_dir)
    assert "brief: Task from the person: fix the drop" in text
    assert "ran: Bash: python -m budgetapp xr make --pair rock" in text
    assert "ERROR: ValueError: stem cache missing" in text
    assert "note: Donna passed on: Alex: make it punchier" in text
    only = taskctx.render(t, world.tm.logs_dir, grep="stem cache")
    assert "1 log lines matching" in only and "punchier" not in only
    assert taskctx.find(world.tm, "alex", "bbbb")["title"] == \
        "Old Brightspace"
    assert taskctx.find(world.tm, "alex", "nightly")["transcripts"]
    assert taskctx.find(world.tm, "alex", "nothing like this") is None


def test_history_backfills_every_past_session_and_only_rewrites_changes(
        world):
    assert taskctx.sync_history(world.tm, "alex") == 3
    d = taskctx.history_dir("alex")
    assert sorted(os.listdir(d)) == ["session-nightly-skills.md",
                                     "task-aaaa1111.md", "task-bbbb2222.md"]
    old = open(os.path.join(d, "task-bbbb2222.md")).read()
    assert "# Past task: Old Brightspace" in old
    assert "Result: Connected Brightspace via the MCP server." in old
    assert "brightspace-mcp-server v3.7.2" in old
    assert "advisor tool" in open(os.path.join(
        d, "session-nightly-skills.md")).read()
    assert taskctx.sync_history(world.tm, "alex") == 0


def test_texts_get_task_activity_and_past_tasks_are_searchable(
        world, donna):  # noqa: F811
    donna.tasks = world.tm
    ctx = brain.build_context(donna, "alex", [])
    assert "WHAT YOUR TASKS ARE DOING" in ctx
    assert "stem cache missing" in ctx
    taskctx.sync_history(world.tm, "alex")
    ts = {t.name: t for t in tools.build(donna, "alex")}
    out = asyncio.run(ts["memory_search"].handler({"query": "mcp server"}))
    assert "[past task task-bbbb2222" in out["content"][0]["text"]
    out = asyncio.run(ts["task_log"].handler({"task": "budget app",
                                              "grep": "error"}))
    assert "stem cache missing" in out["content"][0]["text"]
    out = asyncio.run(ts["task_log"].handler({"task": "zzz"}))
    assert out.get("is_error")
    assert "task_log" in brain.system_prompt("alex", donna.kb("alex"))
    sysp = brain.system_prompt("alex", donna.kb("alex"))
    assert "Write the brief one level up" in sysp and "short seller" in sysp


def test_calls_see_task_activity_refresh_each_turn(world, donna):  # noqa: F811
    from donna import calls
    donna.tasks = world.tm
    s = calls.CallSession(donna, "alex", audio_factory=lambda: None)
    assert "stem cache missing" in s._context_prompt()
    assert s._fresh_activity() == ""               # nothing new
    with open(os.path.join(world.tm.logs_dir, "aaaa1111.jsonl"), "a") as fh:
        fh.write(json.dumps({"t": time.time(), "event": "text",
                             "text": "Kick boosted, re-rendering."}) + "\n")
    fresh = s._fresh_activity()
    assert "Kick boosted" in fresh and "WHAT YOUR TASKS ARE DOING" in fresh
    assert s._fresh_activity() == ""
