"""Shared fixtures for the AJAP test suite.

AJAP_DATA_DIR must be set BEFORE any `ajap` module is imported, because
ajap.config computes DATA_DIR/DB_PATH at import time. conftest.py is imported
by pytest before the test modules, so doing it at module level here is safe.
"""
import os
import tempfile

_DATA_DIR = tempfile.mkdtemp(prefix="ajap-test-data-")
os.environ["AJAP_DATA_DIR"] = _DATA_DIR
# The applied-jobs ledger lives in asset/, outside data/, and is the operator's
# real record of what not to apply to again. A test that writes to the real one
# permanently removes a live posting from the queue.
os.environ["AJAP_ASSET_DIR"] = tempfile.mkdtemp(prefix="ajap-test-asset-")
# The JobFinder source reads a real database by default; point it nowhere.
os.environ["AJAP_JOBFINDER_DB"] = os.path.join(_DATA_DIR, "no-jobfinder.db")
# Donna's data and workspaces: never the real data/donna or ~/Donna.
os.environ["DONNA_DATA_DIR"] = os.path.join(_DATA_DIR, "donna")
os.environ["DONNA_WORKSPACE_ROOT"] = os.path.join(_DATA_DIR, "donna-ws")
# Files texted as attachments (review packets) are staged here, not ~/Pictures.
os.environ["AJAP_ATTACH_DIR"] = os.path.join(_DATA_DIR, "attachments")
# The Claude budget reads Claude Code's transcripts: never the real ones.
os.environ["DONNA_CLAUDE_PROJECTS"] = os.path.join(_DATA_DIR, "claude-projects")
# Never read the real Find My app (a person's live location) from tests.
os.environ["DONNA_FINDMY"] = "0"
# Who Donna works for: two fictional people (owner "alex" = Alex Rivera on
# Outlook, "me" = Sam Lee on Google). Tests of people.json itself unset this.
os.environ["DONNA_PEOPLE_FILE"] = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures", "people.json")
# A fictional school and home base for the Brightspace / local-info tests.
os.environ["DONNA_BRIGHTSPACE_URL"] = "https://school.brightspace.com"
os.environ["DONNA_HOME_LOCATION"] = "State University, Springfield, IL;39.7990;-89.6440"
# Never write or load real launch agents from tests.
os.environ["DONNA_LAUNCHAGENTS_DIR"] = os.path.join(_DATA_DIR, "LaunchAgents")
os.environ["DONNA_AGENTS_NO_LOAD"] = "1"
# The Claude plan -> API key switch (donna/claude_auth.py): never the real
# key.
os.environ.pop("ANTHROPIC_FALLBACK_API_KEY", None)
os.environ["DONNA_CLAUDE_KEY_FILE"] = os.path.join(_DATA_DIR, "no-claude-fallback.env")

import pytest  # noqa: E402

from ajap.config import AppConfig  # noqa: E402
from ajap.db import Store  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_codex(monkeypatch, tmp_path):
    """Nor the real `codex` CLI (Donna's GPT failover, donna/codex_engine.py),
    and a fresh Claude/Codex engine flag per test (donna/engine.py). Tests
    that want Codex point DONNA_CODEX_BIN at a fake and clear the switch."""
    monkeypatch.setenv("DONNA_CODEX_DISABLE", "1")
    monkeypatch.setenv("DONNA_ENGINE_DIR", str(tmp_path / "engine"))
    monkeypatch.setenv("DONNA_ENGINE_NO_TEXT", "1")


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    """No test may run the real `claude` CLI.

    AI answers and cover letters are on by default and both go through
    `claude -p`, so without this any test that exercises the autofill engine
    would spend the user's Claude plan: slow, non-deterministic, and billed.
    With the CLI "missing", run_text raises (the question is left for the
    human, the letter is not written) and auth_status is empty. Tests that
    want Claude patch `claudecode.run_text` (or `available` plus
    `subprocess.run`) back deliberately.
    """
    from ajap import claudecode
    monkeypatch.setattr(claudecode, "available", lambda: False)
    # Nor the real `grok` CLI: on a host where AJAP_LLM=grok is exported, which
    # would route run_text to grokbot. Tests that want grok set it back.
    # The host marker (~/.config/ajap/grok-only) is the same lock. Point it
    # at a file that is not there so the suite stays on the Claude code paths.
    monkeypatch.delenv("AJAP_LLM", raising=False)
    monkeypatch.setenv("AJAP_GROK_ONLY_FILE", os.path.join(_DATA_DIR, "no-grok-only"))


@pytest.fixture(autouse=True)
def fresh_claude_auth(monkeypatch, tmp_path_factory):
    """Each test starts on the plan with an empty API ledger."""
    monkeypatch.setenv("DONNA_CLAUDE_AUTH_DIR", str(tmp_path_factory.mktemp("claude-auth")))
    monkeypatch.setenv("AJAP_CLAUDE_LOG", str(tmp_path_factory.mktemp("claude-log") / "claude_calls.jsonl"))


@pytest.fixture(autouse=True)
def no_real_call_guard(monkeypatch):
    """No test may touch this Mac through donna.callguard: no IOKit power
    call, no audio probe, no pop-up read or pressed, no lid hold (the
    periodic hold only runs "on the charger"). daemon._call_pass runs the
    guard on every pass; its own tests patch these back deliberately."""
    from donna import callguard
    monkeypatch.setattr(callguard, "_clamshell_bit", lambda disable: True)
    monkeypatch.setattr(callguard, "audio_stuck", lambda *a, **k: False)
    monkeypatch.setattr(callguard, "prompts", lambda: [])
    monkeypatch.setattr(callguard, "on_ac", lambda: False)
    monkeypatch.setattr(callguard, "_state",
                        {"lid_at": 0.0, "lid_wait": callguard.LID_EVERY,
                         "audio_at": 0.0, "audio_misses": 0,
                         "orphan": None, "denied": []})


@pytest.fixture(autouse=True)
def no_real_messages(monkeypatch):
    """No test may run osascript for Messages or Contacts: a real iMessage
    would go to a real person. Every call is recorded and fails; tests of the
    Messages channel patch _run_osascript themselves."""
    from ajap import imessage
    calls = []

    def blocked(script, args, timeout):
        calls.append((script, list(args)))
        return False, "osascript is blocked in tests"
    monkeypatch.setattr(imessage, "_run_osascript", blocked)
    imessage.clear_cache()
    yield calls
    imessage.clear_cache()


@pytest.fixture(autouse=True)
def no_quiet_hours(monkeypatch):
    """Donna's quiet hours (midnight-8am) are off in tests, so the suite
    behaves the same whenever it runs; test_donna_quiet turns them on with a
    clock of its own. AJAP's hold hook never outlives a test."""
    from ajap import imessage
    from donna import quiet
    monkeypatch.setattr(quiet, "in_window", lambda settings, now=None: False)
    yield
    imessage.set_hold_hook(None)


@pytest.fixture(autouse=True)
def no_real_ears_folder(monkeypatch, tmp_path_factory):
    """The Ears helper's folder (~/Library/Application Support/Donna) is one
    per Mac user and may belong to a running Donna: tests use a temp one."""
    from donna import ears
    d = tmp_path_factory.mktemp("ears-app")
    app = d / "Donna Ears.app"
    for k, v in {"APP_DIR": d, "OWNER": d / "owner", "APP": app,
                 "BINARY": app / "Contents" / "MacOS" / "donna-ears",
                 "HASH_FILE": d / "Donna Ears.sha256",
                 "SOCKET": d / "ears.sock"}.items():
        monkeypatch.setattr(ears, k, str(v))
    yield


@pytest.fixture(autouse=True)
def no_real_chat_db(monkeypatch, tmp_path_factory):
    """No test may open the real ~/Library/Messages/chat.db: it is pointed at
    a path that does not exist, and the reply thread never starts on its own
    (tests of replies.py build their own chat.db and call it directly)."""
    from ajap import chatdb, replies
    missing = tmp_path_factory.mktemp("no-messages") / "chat.db"
    monkeypatch.setenv("AJAP_CHAT_DB", str(missing))
    monkeypatch.setattr(replies, "AUTO_START", False)
    chatdb.clear_cache()
    replies._recent.clear()
    replies._access_seen.clear()
    replies._send_failed.clear()
    yield
    chatdb.clear_cache()


@pytest.fixture
def store(tmp_path):
    s = Store(db_path=str(tmp_path / "t.db"))
    yield s
    s.close()


@pytest.fixture
def cfg():
    """A config pinned to the screen-driving engine, for the tests built on it.

    Anything testing the default autofill engine passes engine="autofill"
    explicitly.
    """
    # Never bind the autofill bridge's real port from a test run.
    return AppConfig(engine="api", enable_autofill_bridge=False)

# The desktop UI tests need a working Tk (python-tk); skip them where it
# isn't installed instead of failing collection.
try:
    import tkinter  # noqa: F401
    _TK_OK = True
except Exception:       # not installed, or a broken python-tk / tcl-tk pair
    _TK_OK = False
    collect_ignore = ["test_ui.py", "test_ui_people.py", "test_remote_auth_ui.py"]

_TK_TESTS = {"test_every_setting_is_reachable_with_a_human_label",
             "test_every_personal_setting_is_marked_in_settings",
             "test_tk9_wheel_deltas_scroll_a_few_lines_not_forty",
             "test_touchpad_deltas_unpack_like_tk",
             "test_disabled_colours_are_distinct_in_both_palettes"}


def pytest_collection_modifyitems(config, items):
    if _TK_OK:
        return
    skip = pytest.mark.skip(reason="needs a working tkinter")
    for item in items:
        if item.name in _TK_TESTS:
            item.add_marker(skip)
