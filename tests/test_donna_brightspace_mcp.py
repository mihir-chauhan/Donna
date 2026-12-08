"""Donna's brightspace-mcp-server engine: output shapes, engine switch, and the
SMS-code sign-in runner (driven against a fake auth CLI, never a real login)."""
import os
import queue
import shutil
import textwrap
import threading

import pytest

from donna import _cap_brightspace as base
from donna import _cap_brightspace_mcp as r

FAKE = {
    "get_my_courses": [{"id": 111, "name": "Fall 2026 CS 350-001 LEC", "code": "CS350"}],
    "get_upcoming_due_dates": [{"type": "assignment", "id": 5, "title": "PA3", "courseName": "Fall 2026 CS 350-001 LEC",
                                "courseId": 111, "dueDate": "2026-10-01T15:45:00Z",
                                "url": "https://school.brightspace.com/d2l/lms/dropbox/user/folder_submit_files.d2l?db=5&grpid=0&ou=111"}],
    "get_announcements": [{"title": "HW1 released", "body": "<p>Due <b>Monday</b></p>",
                           "courseName": "CS 340", "startDate": "2026-09-22T10:00:00Z"}],
    "get_my_grades": {"courseId": 111, "grades": [{"name": "PA1", "pointsNumerator": 100, "pointsDenominator": 100}]},
    "get_assignments": {"courseId": 111, "assignments": [{"name": "PA3", "dueDate": "2026-10-01T15:45:00Z",
                                                          "url": "https://x/submit?db=5"}]},
    "get_syllabus": {"courseId": 111, "description": None, "hasAttachment": False},
    "get_course_content": {"contentTree": [{"type": "module", "title": "Files", "children": [
        {"type": "topic", "topicType": "file", "id": 9, "topicId": 9, "title": "0_syllabus_overview"},
        {"type": "topic", "topicType": "file", "id": 10, "topicId": 10, "title": "1_intro"}]}]},
}


def client(tmp_path, monkeypatch, calls=None):
    monkeypatch.setattr(r, "_download_dir", lambda pid, c: str(tmp_path))

    def bridge(tool, args=None):
        if calls is not None:
            calls.append((tool, args))
        if tool == "download_file":
            return {"savedTo": os.path.join(str(tmp_path), f"t{args['topicId']}.pdf")}
        return FAKE.get(tool)
    return r.McpBrightspace("alex", bridge=bridge)


def test_shapes_match_builtin_formatters(tmp_path, monkeypatch):
    b = client(tmp_path, monkeypatch)
    up = b.upcoming(7)
    assert up[0]["course"] == "CS 350" and up[0]["link"].endswith("ou=111")
    assert "folder_submit_files" in r.fmt_upcoming(up)
    assert "Monday" in base.fmt_announcements(b.announcements())
    assert "PA1 100/100" in base.fmt_grades(b.grades())
    assert "https://x/submit?db=5" in r.fmt_assignments(b.assignments())


def test_syllabus_falls_back_to_content_file(tmp_path, monkeypatch):
    calls = []
    res = client(tmp_path, monkeypatch, calls).syllabus("CS 350")
    assert res["title"] == "0_syllabus_overview" and res["path"].endswith("t9.pdf")
    assert ("download_file", {"courseId": 111, "topicId": 9, "downloadPath": str(tmp_path)}) in calls
    assert "Saved to" in r.fmt_syllabus(res)


def test_engine_switch(tmp_path, monkeypatch):
    monkeypatch.delenv("DONNA_BS_ENGINE", raising=False)
    monkeypatch.setattr(r, "data_root", lambda: str(tmp_path))
    assert r.engine() == ""
    (tmp_path / "brightspace_engine").write_text("mcp\n")
    assert r.engine() == "mcp"
    monkeypatch.setenv("DONNA_BS_ENGINE", "builtin")
    assert r.engine() == ""


class FakeMgr:
    def __init__(self, code):
        self.code, self.asked, self.said = code, [], []
        self.creds = type("C", (), {"get": lambda s, pid: ("u@example.edu", "pw"), "set": lambda *a: None})()

    def ask(self, flow, expect, key, **kw):
        self.asked.append(expect)
        return self.code

    def say(self, flow, key, **kw):
        self.said.append(key)


@pytest.mark.skipif(not shutil.which("node") and not os.path.exists("/opt/homebrew/bin/node"), reason="node missing")
@pytest.mark.parametrize("code,expect_ok", [("123456", True), ("999999", False)])
def test_runner_relays_texted_code(tmp_path, monkeypatch, code, expect_ok):
    home = tmp_path / "home"
    (home / "brightspace-mcp-server" / "build").mkdir(parents=True)
    # Fake auth CLI: asks for a code, waits for Donna to write it, accepts 123456.
    (home / "brightspace-mcp-server" / "build" / "auth-cli.js").write_text(textwrap.dedent("""
        const fs = require('fs'); const f = process.env.D2L_MFA_CODE_FILE;
        console.log('MFA_CODE_NEEDED');
        const t = setInterval(() => { if (fs.existsSync(f)) { clearInterval(t);
          process.exit(fs.readFileSync(f, 'utf8').trim() === '123456' ? 0 : 7); } }, 50);
    """))
    monkeypatch.setenv("DONNA_BS_HOME", str(home))
    monkeypatch.setattr(r, "data_root", lambda: str(tmp_path / "data"))
    mgr = FakeMgr(code)
    flow = type("F", (), {"person_id": "alex"})()
    got = r.run_brightspace_mcp(mgr, flow)
    assert mgr.asked == ["code"]
    assert (got is True) == expect_ok
    assert r.is_connected("alex") == expect_ok


def _fake_bridge_output(monkeypatch, reply: dict):
    import json
    import subprocess

    seen = {}

    def run(cmd, env=None, **_):
        seen["env"] = env
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(reply) + "\n", stderr="")
    monkeypatch.setattr(r.subprocess, "run", run)
    return seen


def test_bridge_survives_update_notice_after_json(monkeypatch):
    # Issue #44: the server glued "Update available ..." onto every result, the
    # bridge's JSON.parse failed, and Donna read that as "No active courses".
    courses = FAKE["get_my_courses"]
    import json
    text = json.dumps(courses) + "\nUpdate available: v3.7.2 to v3.7.4. Run: npm install -g ..."
    seen = _fake_bridge_output(monkeypatch, {"ok": True, "text": text, "structured": None})
    assert r._bridge("alex", "get_my_courses") == courses
    assert seen["env"]["D2L_NO_UPDATE_CHECK"] == "1"


def test_bridge_unreadable_success_is_an_error_not_empty(monkeypatch):
    _fake_bridge_output(monkeypatch, {"ok": True, "text": "Update available: v9", "structured": None})
    with pytest.raises(RuntimeError, match="unreadable reply"):
        r._bridge("alex", "get_my_courses")
