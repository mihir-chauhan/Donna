"""The Codex engine: GPT via `codex exec`, billed to the ChatGPT plan.

Every subprocess is faked here; nothing reaches OpenAI. What is pinned down:
the launch contract (no API key, ChatGPT login forced, no shell, read-only
sandbox, AJAP's MCP server launched with an absolute interpreter), how the
JSONL event stream is read, and that the engine keeps the api engine's safety
rules — placeholders for credentials, no submit, a step cap, stop/skip, and
the outcome taken from the bridge rather than from the model's last words.
"""
import io
import json
import os
import subprocess
import threading

import pytest

from ajap import codexcli, config
from ajap.controller import make_agent, needs_desktop


def _cfg(**kw):
    cfg = config.AppConfig()
    cfg.engine = "codex"
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    path = tmp_path / "codex"
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    monkeypatch.setattr(codexcli, "CANDIDATES", ())
    monkeypatch.setattr(codexcli.shutil, "which", lambda name: None)
    return str(path)


# ------------------------------------------------------------ the launch

def _overrides(cmd):
    out = {}
    for i, arg in enumerate(cmd):
        if arg == "-c":
            key, _, value = cmd[i + 1].partition("=")
            out[key] = value
    return out


def test_command_never_prompts_and_has_no_shell(tmp_path):
    cmd = codexcli.build_command(_cfg(), str(tmp_path), 38701,
                                 codex="/x/codex")
    assert cmd[:2] == ["/x/codex", "exec"]
    assert "--json" in cmd and cmd[-1] == "-"        # prompt on stdin
    assert cmd[cmd.index("--sandbox") + 1] == "read-only"
    disabled = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--disable"]
    assert "shell_tool" in disabled and "unified_exec" in disabled
    assert "computer_use" in disabled and "browser_use" in disabled
    assert "view_image" in disabled          # inline screenshots by default
    o = _overrides(cmd)
    assert o["approval_policy"] == '"never"'
    assert o["forced_login_method"] == '"chatgpt"'
    assert o["mcp_servers.ajap.default_tools_approval_mode"] == '"approve"'
    assert "--ignore-user-config" in cmd and "--ephemeral" in cmd


def test_mcp_server_is_launched_with_an_absolute_interpreter(tmp_path):
    o = _overrides(codexcli.build_command(_cfg(), str(tmp_path), 40001,
                                          codex="/x/codex"))
    command = json.loads(o["mcp_servers.ajap.command"])
    assert os.path.isabs(command) and os.path.exists(command)
    assert json.loads(o["mcp_servers.ajap.args"]) == ["-m", "ajap.mcp_server"]
    assert json.loads(o["mcp_servers.ajap.env.AJAP_BRIDGE"]) == \
        "http://127.0.0.1:40001"
    assert json.loads(o["mcp_servers.ajap.env.PATH"])
    assert json.loads(o["mcp_servers.ajap.env.AJAP_MCP_REPORT_POINTER"]) == "1"


def test_the_server_config_can_import_ajap_from_anywhere(tmp_path):
    server = codexcli.server_config(38701, str(tmp_path))
    proc = subprocess.run([server["command"], "-c", "import ajap.mcp_server"],
                          cwd=str(tmp_path), env=dict(server["env"]),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr


def test_model_effort_and_screenshot_mode_are_passed(tmp_path):
    cmd = codexcli.build_command(
        _cfg(codex_model="gpt-5-codex", effort="max", codex_screenshots="file"),
        str(tmp_path), 38701, codex="/x/codex")
    assert cmd[cmd.index("--model") + 1] == "gpt-5-codex"
    o = _overrides(cmd)
    assert o["model_reasoning_effort"] == '"xhigh"'
    assert json.loads(o["mcp_servers.ajap.env.AJAP_MCP_SCREENSHOTS"]) == "file"
    assert "view_image" not in cmd           # file mode needs it


def test_blank_model_leaves_codex_on_its_default(tmp_path):
    cmd = codexcli.build_command(_cfg(codex_model=""), str(tmp_path), 38701,
                                 codex="/x/codex")
    assert "--model" not in cmd


def test_api_keys_are_stripped_so_the_run_bills_the_plan(monkeypatch):
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.setenv(key, "sk-test")
    # A Finder-launched app's PATH, without Homebrew on it.
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = codexcli._env("/opt/homebrew/bin/codex")
    assert not {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"} & set(env)
    assert env["PATH"].split(os.pathsep)[0] == "/opt/homebrew/bin"


# ------------------------------------------------------------ login status

@pytest.mark.parametrize("out,state", [
    ("Logged in using ChatGPT\n", "chatgpt"),
    ("Logged in using an API key - sk-proj-***abcd\n", "api_key"),
    ("Not logged in\n", "none"),
])
def test_login_status_is_read(fake_codex, monkeypatch, out, state):
    def run(cmd, **kw):
        assert cmd[1:] == ["login", "status"]
        assert "OPENAI_API_KEY" not in kw["env"]
        return subprocess.CompletedProcess(cmd, 0 if state != "none" else 1,
                                           stdout=out, stderr="")
    monkeypatch.setattr(codexcli.subprocess, "run", run)
    cfg = _cfg(codex_path=fake_codex)
    assert codexcli.login_status(cfg)[0] == state


def test_missing_cli_is_reported(monkeypatch):
    monkeypatch.setattr(codexcli, "CANDIDATES", ())
    monkeypatch.setattr(codexcli.shutil, "which", lambda name: None)
    assert codexcli.login_status(_cfg())[0] == "missing"
    assert codexcli.binary(_cfg()) is None


# ------------------------------------------------------- the event stream

class FakeProc:
    def __init__(self, events, returncode=0, stderr=""):
        self.stdout = io.StringIO("".join(json.dumps(e) + "\n" for e in events))
        self.stderr = io.StringIO(stderr)
        self.stdin = io.StringIO()
        self.returncode = returncode
        self.terminated = False
        self.prompt = None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True

    def wait(self, timeout=None):
        return self.returncode


def _popen(proc, seen=None):
    def popen(cmd, **kw):
        if seen is not None:
            seen["cmd"], seen["env"] = cmd, kw["env"]
        # capture what was written before close()
        buf = proc.stdin
        closed = []
        buf.close = lambda: closed.append(buf.getvalue())
        if seen is not None:
            seen["stdin"] = closed
        return proc
    return popen


def _tool(tool, args=None, text="ok", started=True):
    item = {"type": "mcp_tool_call", "server": "ajap", "tool": tool,
            "arguments": args or {}, "status": "completed",
            "result": {"content": [{"type": "text", "text": text}]}}
    events = []
    if started:
        events.append({"type": "item.started", "item": dict(item,
                                                            status="in_progress",
                                                            result=None)})
    events.append({"type": "item.completed", "item": item})
    return events


STREAM = ([{"type": "thread.started", "thread_id": "t"},
           {"type": "turn.started"},
           {"type": "error", "message": "Reconnecting... 1/5 (blip)"}]
          + _tool("ajap_read_form")
          + _tool("ajap_mark_prepared", {"summary": "done", "confident": True},
                  "Recorded (prepared).")
          + [{"type": "item.completed",
              "item": {"type": "agent_message", "text": "All filled."}},
             {"type": "turn.completed",
              "usage": {"input_tokens": 1000, "cached_input_tokens": 600,
                        "output_tokens": 50}}])


def test_a_run_is_read_from_the_json_stream(fake_codex):
    seen, events = {}, []
    proc = FakeProc(STREAM)
    out = codexcli.run_application("THE PROMPT", _cfg(codex_path=fake_codex),
                                   on_event=events.append,
                                   popen=_popen(proc, seen))
    assert out["ok"], out
    assert out["tool_calls"] == 2 and out["turns"] == 1
    assert out["text"] == "All filled."
    assert out["usage"]["cached_input_tokens"] == 600
    assert seen["stdin"] == ["THE PROMPT"]
    assert "OPENAI_API_KEY" not in seen["env"]
    assert {"type": "page_tool", "name": "ajap_read_form", "input": {}} in events


def test_a_failed_turn_is_an_error(fake_codex):
    proc = FakeProc([{"type": "turn.started"},
                     {"type": "turn.failed",
                      "error": {"message": "You've hit your usage limit."}}],
                    returncode=1)
    out = codexcli.run_application("p", _cfg(codex_path=fake_codex),
                                   popen=_popen(proc))
    assert not out["ok"] and "usage limit" in out["error"]


def test_the_step_cap_stops_a_runaway(fake_codex):
    events = [{"type": "turn.started"}]
    for _ in range(10):
        events += _tool("ajap_screenshot")
    proc = FakeProc(events)
    out = codexcli.run_application(
        "p", _cfg(codex_path=fake_codex, max_turns_per_application=3),
        popen=_popen(proc))
    assert proc.terminated and "step limit" in out["error"]


def test_stop_terminates_the_child(fake_codex):
    from ajap.controller import Control
    control = Control()
    control.stopped.set()
    proc = FakeProc(STREAM)
    out = codexcli.run_application("p", _cfg(codex_path=fake_codex),
                                   control=control, popen=_popen(proc))
    assert proc.terminated and not out["ok"]


# ------------------------------------------------------------ the engine

class FakeBridge:
    def __init__(self, outcome=None, form=None):
        self.outcome = outcome
        self.form = form or {"fields": [{"idx": 0, "label": "Name",
                                         "type": "text"}]}
        self.context = None
        self.hook = "unset"

    def run_command(self, name, payload, timeout=0):
        assert name == "read_form"
        return self.form

    def set_agent_context(self, context, control=None, pointer_hook=None):
        self.context, self.hook = context, pointer_hook

    def take_outcome(self, timeout=0.0):
        return self.outcome


class FakeStore:
    db_path = ":memory:"

    def __init__(self):
        self.items = []

    def profile_all(self):
        return {"first_name": "Alex", "email": "a@example.com"}

    def docs(self):
        return []

    def add_review_item(self, listing_id, question, context="", kind="question"):
        self.items.append((listing_id, question, kind))


LISTING = {"id": "L1", "company": "Acme", "title": "Intern",
           "url": "https://boards.example.com/acme/jobs/1"}


def _agent(outcome, result=None, login="chatgpt", tools=(), **kw):
    captured = {}

    def runner(prompt, cfg, on_event=None, control=None, on_tool=None):
        captured["prompt"] = prompt
        for item in tools:
            on_tool(item)
        return result or {"ok": True, "error": None, "turns": 1,
                          "tool_calls": 4, "usage": {}, "text": "bye"}
    store = FakeStore()
    agent = codexcli.CodexAgent(store, _cfg(), FakeBridge(outcome),
                                runner=runner,
                                login=lambda cfg: (login, "Logged in"), **kw)
    agent.captured, agent.fake_store = captured, store
    return agent


@pytest.fixture(autouse=True)
def _installed(monkeypatch):
    monkeypatch.setattr(codexcli, "available", lambda cfg=None: True)


def test_prepared_outcome_stops_at_submit():
    agent = _agent({"status": "prepared", "summary": "filled",
                    "confident": True})
    result = agent.apply(LISTING)
    assert result.status == "prepared" and result.at_submit and result.confident
    assert agent.bridge.context["site"] == "boards.example.com"
    assert "ajap_mark_prepared" in agent.captured["prompt"]
    assert "Acme" in agent.captured["prompt"]
    assert "Name" in agent.captured["prompt"]    # the pre-read form


def test_a_deferred_question_is_recorded_and_blocks_confidence():
    item = {"tool": "ajap_ask_user", "arguments": {"question": "Visa?"},
            "result": {"content": [{"type": "text",
                                    "text": "DEFERRED — the operator ..."}]}}
    agent = _agent({"status": "prepared", "summary": "s", "confident": True},
                   tools=[item])
    result = agent.apply(LISTING)
    assert result.status == "prepared" and not result.confident
    assert ("L1", "Visa?", "question") in agent.fake_store.items


def test_review_blockers_become_review_items():
    agent = _agent({"status": "needs_review", "summary": "captcha",
                    "blockers": [{"kind": "captcha", "detail": "hcaptcha"}]})
    result = agent.apply(LISTING)
    assert result.status == "needs_review"
    assert ("L1", "captcha: hcaptcha", "captcha") in agent.fake_store.items


def test_no_outcome_is_a_review_case_not_a_success():
    result = _agent(None).apply(LISTING)
    assert result.status == "needs_review"


def test_skip_outcome():
    assert _agent({"status": "skipped", "summary": "wrong term"}).apply(
        LISTING).status == "skipped"


def test_a_lost_login_halts_the_run_instead_of_failing_every_job():
    from ajap.controller import _is_halting
    with pytest.raises(RuntimeError) as exc:
        _agent({"status": "prepared"}, login="api_key").apply(LISTING)
    assert _is_halting(exc.value)


def test_a_plan_usage_limit_halts_the_run():
    from ajap.controller import _is_halting
    agent = _agent(None, result={"ok": False, "error": "You've hit your "
                                 "usage limit.", "usage": {}})
    with pytest.raises(RuntimeError) as exc:
        agent.apply(LISTING)
    assert _is_halting(exc.value)


def test_usage_is_split_into_fresh_and_cached_input():
    agent = _agent({"status": "skipped"}, result={
        "ok": True, "tool_calls": 2, "text": "",
        "usage": {"input_tokens": 1000, "cached_input_tokens": 600,
                  "output_tokens": 50}})
    agent.apply(LISTING)
    assert agent.usage == {"input": 400, "output": 50, "cache_read": 600,
                           "cache_write": 0}
    assert agent.metered is False


def test_pointer_moves_reach_the_takeover_monitor():
    class Takeover:
        def agent_acting(self, phase, position=None):
            pass

    class Ex:
        takeover = Takeover()
    agent = _agent({"status": "skipped"}, executor=Ex())
    agent.apply(LISTING)
    assert agent.bridge.hook == Ex.takeover.agent_acting


def test_make_agent_builds_the_codex_engine():
    agent = make_agent(None, "EXEC", FakeStore(), _cfg(), bridge=FakeBridge())
    assert isinstance(agent, codexcli.CodexAgent)
    assert agent.executor == "EXEC"
    assert needs_desktop(_cfg())


def test_the_codex_toolset_has_no_submit_tool():
    from ajap import mcp_server
    names = [name for name, *_ in mcp_server.TOOLS]
    assert sorted(names) == sorted(codexcli.ALL_TOOLS)
    assert not [n for n in names if "submit" in n]


# ------------------------------------------- MCP server: safety it now owns

@pytest.fixture
def mcp(monkeypatch):
    from ajap import mcp_server
    typed, calls = [], []

    class Ex:
        def run(self, action, payload):
            typed.append((action, payload))

    def fake_call(path, payload=None, timeout=30.0):
        calls.append((path, payload))
        if path == "/agent/credentials":
            return {"email": "real@example.com", "password": "S3cret!pw"}
        if path == "/agent/page":
            return {"applied": True}
        return {}
    monkeypatch.setattr(mcp_server, "_executor", lambda: Ex())
    monkeypatch.setattr(mcp_server, "wait_for_operator", lambda *a, **k: {})
    monkeypatch.setattr(mcp_server, "_call", fake_call)
    monkeypatch.setattr(mcp_server, "_SECRETS", {})
    mcp_server.typed, mcp_server.calls = typed, calls
    return mcp_server


def test_credentials_come_back_as_placeholders(mcp):
    content, err = mcp._normalize(mcp.tool_get_credentials({"site": "x.com"}))
    text = content[0]["text"]
    assert "{{PASSWORD}}" in text and "S3cret!pw" not in text
    assert "real@example.com" not in text


def test_placeholders_are_typed_as_the_real_values(mcp):
    mcp.tool_get_credentials({"site": "x.com"})
    mcp.tool_type({"text": "{{PASSWORD}}"})
    assert mcp.typed[-1] == ("type", {"text": "S3cret!pw"})
    mcp.tool_fill_field({"index": 3, "value": "{{EMAIL}}"})
    assert mcp.calls[-1][1]["payload"]["value"] == "real@example.com"


def test_pointer_is_reported_around_each_action(mcp, monkeypatch):
    monkeypatch.setenv("AJAP_MCP_REPORT_POINTER", "1")
    mcp.tool_click({"x": 5, "y": 6})
    phases = [p["phase"] for path, p in mcp.calls if path == "/agent/pointer"]
    assert phases == ["start", "end"]


def test_pointer_is_not_reported_unless_asked(mcp, monkeypatch):
    monkeypatch.delenv("AJAP_MCP_REPORT_POINTER", raising=False)
    mcp.tool_click({"x": 5, "y": 6})
    assert not [c for c in mcp.calls if c[0] == "/agent/pointer"]


def test_screenshot_file_mode_saves_a_png_path(mcp, monkeypatch, tmp_path):
    import base64
    png = base64.b64encode(b"\x89PNG fake").decode()

    class Screen:
        def grab(self):
            return png
    monkeypatch.setattr(mcp, "_screen", lambda: Screen())
    monkeypatch.setattr(mcp, "SCREENSHOT_MODE", "file")
    monkeypatch.setattr(mcp, "SHOT_DIR", str(tmp_path))
    content = mcp.tool_screenshot({})
    assert [c["type"] for c in content] == ["text"]
    saved = list(tmp_path.iterdir())
    assert len(saved) == 1 and str(saved[0]) in content[0]["text"]
    monkeypatch.setattr(mcp, "SCREENSHOT_MODE", "image")
    assert [c["type"] for c in mcp.tool_screenshot({})] == ["image"]


# ------------------------------------------------ takeover and the bridge

def test_takeover_ignores_moves_made_by_an_out_of_process_agent():
    from ajap.controller import Control
    from ajap.takeover import TakeoverMonitor

    class G:
        pos = (100, 100)

        def position(self):
            return self.pos
    g, control = G(), Control()
    mon = TakeoverMonitor(control, pyautogui=g)
    mon.note_agent_position()
    mon.agent_acting("start")
    g.pos = (500, 500)                 # the child clicked somewhere else
    assert not mon.tick(now=1000.0)
    mon.agent_acting("end", [500, 500])
    assert not mon.tick(now=1000.5) and not control.human.is_set()
    g.pos = (900, 100)                 # now a real operator move
    assert mon.tick(now=1001.0) and control.human.is_set()


def test_bridge_forwards_pointer_reports_to_the_hook():
    import urllib.request
    from ajap.bridge import Bridge
    seen = []
    bridge = Bridge(port=0)
    try:
        bridge.start()
    except Exception as e:                        # pragma: no cover
        pytest.skip("bridge could not start: %s" % e)
    try:
        bridge.set_agent_context({}, pointer_hook=lambda p, pos: seen.append(
            (p, pos)))
        port = bridge.port
        req = urllib.request.Request(
            "http://127.0.0.1:%d/agent/pointer" % port,
            data=json.dumps({"phase": "end", "position": [1, 2]}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    finally:
        bridge.stop()
    assert seen == [("end", [1, 2])]


# ------------------------------------------------------------- the doctor

def test_doctor_checks_the_codex_login(monkeypatch, fake_codex):
    from ajap import doctor
    monkeypatch.setattr(codexcli, "login_status",
                        lambda cfg=None: ("api_key", "Logged in using an API key"))
    rep = doctor.Report()
    doctor._check_codex(rep, _cfg(codex_path=fake_codex))
    rows = {r[1]: r for r in rep.rows}
    assert rows["codex login"][0] == doctor.FAIL
    monkeypatch.setattr(codexcli, "login_status",
                        lambda cfg=None: ("chatgpt", "Logged in using ChatGPT"))
    rep = doctor.Report()
    doctor._check_codex(rep, _cfg(codex_path=fake_codex))
    assert {r[1]: r for r in rep.rows}["codex login"][0] == doctor.OK
