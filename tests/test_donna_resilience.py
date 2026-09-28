"""Donna survives what broke live turns: oversized tool results (buffer,
long text, big images), a failed turn (retried, then the person is told),
transport errors; and the launchd jobs she set up are listed and a failing
one is reported to its owner once."""
import asyncio
import os
import plistlib
import shutil
import struct
import time
import types
import zlib

import pytest

from donna import _ajap_tools, agents, brain, daemon, llm, tools

from .test_donna import FakeLLM, donna, fake_llm, root  # noqa: F401


@pytest.fixture(autouse=True)
def _live_texts(monkeypatch):
    """These tests cover the texting path (task_updates = "live"); the
    default quiet routing to Donna's inbox is in test_donna_supervise.py."""
    from donna import supervise
    monkeypatch.setattr(supervise, "mode", lambda s=None: "live")


def test_every_sdk_session_has_a_big_buffer():
    assert llm.MAX_BUFFER >= 32 * 1024 * 1024
    import inspect
    from donna import tasks
    assert "max_buffer_size=MAX_BUFFER" in inspect.getsource(llm._run_once)   # run_async builds options there
    assert "max_buffer_size=MAX_BUFFER" in inspect.getsource(tasks)


def test_long_tool_text_is_cut():
    for mod in (tools, _ajap_tools):
        out = mod._ok("x" * (mod.MAX_TOOL_TEXT + 5000))["content"][0]["text"]
        assert len(out) < mod.MAX_TOOL_TEXT + 200 and "(cut:" in out
        assert mod._ok("short")["content"][0]["text"] == "short"


def _png(path, w=64, h=64):
    raw = b"".join(b"\x00" + bytes((x * 7 + y) % 256 for x in range(w * 3))
                   for y in range(h))
    def chunk(t, d):
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff))
    with open(path, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n"
                 + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                 + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


@pytest.mark.skipif(not shutil.which("sips"), reason="macOS sips")
def test_a_big_image_is_read_as_a_downscaled_copy(tmp_path, monkeypatch):
    img = tmp_path / "photo.png"
    _png(str(img))
    hook = brain.make_image_hook()
    call = {"tool_name": "Read", "tool_input": {"file_path": str(img)}}
    assert asyncio.run(hook(call, "t", None)) == {}        # small: as is
    monkeypatch.setattr(brain, "IMAGE_MAX_BYTES", 10)
    out = asyncio.run(hook(call, "t", None))["hookSpecificOutput"]
    small = out["updatedInput"]["file_path"]
    assert small.endswith(".jpg") and os.path.exists(small)
    text = tmp_path / "notes.txt"
    text.write_text("x" * 100)
    assert asyncio.run(hook({"tool_input": {"file_path": str(text)}},
                            "t", None)) == {}


def test_a_transport_error_is_a_result_not_a_crash(monkeypatch):
    import claude_agent_sdk

    async def boom(prompt, options):
        assert options.max_buffer_size == llm.MAX_BUFFER
        raise RuntimeError("JSON message exceeded maximum buffer size")
        yield  # pragma: no cover
    monkeypatch.setattr(claude_agent_sdk, "query", boom)
    res = llm.run("hi", "sys", model="m")
    assert "exceeded maximum buffer size" in res.error


def test_a_failed_turn_is_retried_once(donna, fake_llm):
    calls = []

    def reply(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise RuntimeError("JSON message exceeded maximum buffer size")
        return "here you go"
    fake_llm.reply = reply
    donna.io.say("me", "what's in that pdf")
    donna.poll_person("me")
    assert donna.io.texts("me") == ["here you go"]
    assert "first try at this turn failed" in calls[1]


def test_when_the_retry_fails_too_they_are_told(donna, fake_llm):
    fake_llm.error = "boom"
    donna.io.say("alex", "Status.")
    donna.poll_person("alex")
    assert donna.io.texts("alex") == [daemon.FALLBACK]
    assert len(fake_llm.runs) == 2                  # the turn and its retry
    donna.io.say("alex", "Again.")
    donna.poll_person("alex")
    assert donna.io.texts("alex") == [daemon.FALLBACK], "not spammed"


# ------------------------------------------------------------ own jobs

def _agent_plist(folder, label, workspace):
    path = os.path.join(folder, label + ".plist")
    with open(path, "wb") as fh:
        plistlib.dump({"Label": label,
                       "ProgramArguments": ["/usr/bin/node",
                                            f"{workspace}/job/refresh.mjs"],
                       "StandardErrorPath": f"{workspace}/job/refresh.log"},
                      fh)
    return path


def test_donnas_jobs_are_listed_with_owner_and_exit(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    ws = str(tmp_path / "ws" / "Alex")
    _agent_plist(str(tmp_path), "com.donna.refresh", ws)
    _agent_plist(str(tmp_path), "com.other.thing", ws)
    info = {"com.donna.refresh": '{\n\t"LastExitStatus" = 1024;\n};'}
    got = agents.list_agents(str(tmp_path), launchctl=lambda l: info.get(l, ""))
    assert [a["label"] for a in got] == ["com.donna.refresh"]
    a = got[0]
    assert a["person"] == "alex" and a["last_exit"] == 4 and a["loaded"]
    assert agents.describe(a).startswith(
        "com.donna.refresh (Alex): last exit 4")
    assert agents.failing(got) == got


def test_a_failing_job_is_reported_to_its_owner_once(donna, fake_llm):
    fake_llm.reply = "your brightspace refresher keeps crashing — want me to fix it?"
    job = {"label": "com.donna.refresh", "person": "alex", "last_exit": 4,
           "pid": None, "loaded": True, "program": "node refresh.mjs",
           "log": ""}
    told = donna.agents_tick(now=1e10, list_agents=lambda: [job])
    assert told == [("alex", "com.donna.refresh")]
    for _ in range(100):
        if donna.io.texts("alex"):
            break
        time.sleep(0.02)
    assert "exit code 4" in fake_llm.runs[-1]["prompt"]
    assert donna.agents_tick(now=2e10, list_agents=lambda: [job]) == []
    job["last_exit"] = 1                               # a new failure
    n = len(donna.io.texts("alex"))
    assert donna.agents_tick(now=3e10, list_agents=lambda: [job])
    for _ in range(100):                     # let its text land before teardown
        if len(donna.io.texts("alex")) > n:
            break
        time.sleep(0.02)
    assert len(donna.io.texts("alex")) == n + 1
