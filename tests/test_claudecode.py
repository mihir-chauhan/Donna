"""The Claude Code engine's launch contract, and the tab-matching rule.

Both bugs covered here were silent. A bad MCP `env` block made every tool
vanish, and Claude Code surfaced that only as `mcp_servers: [{status: failed}]`
— the model then reported, quite correctly, that the tools did not exist. The
tab matcher failed the same way: the extension simply never armed, and each
application fell back to screenshots at several times the cost.
"""
import json
import os
import re
import shutil
import subprocess

import pytest

from ajap import claudecode


# ------------------------------------------------------------ the MCP config

def test_server_command_is_an_absolute_interpreter(tmp_path):
    """`env` replaces the child's environment, so a bare "python3" is unfindable."""
    path = claudecode.write_mcp_config(str(tmp_path))
    server = json.load(open(path))["mcpServers"]["ajap"]
    assert os.path.isabs(server["command"]), server["command"]
    assert os.path.exists(server["command"])


def test_server_env_carries_a_usable_path(tmp_path):
    path = claudecode.write_mcp_config(str(tmp_path))
    env = json.load(open(path))["mcpServers"]["ajap"]["env"]
    assert env.get("PATH"), "no PATH means the server cannot resolve anything"
    assert env.get("AJAP_BRIDGE"), "the server reaches AJAP only over the bridge"


def test_server_can_import_the_package_from_any_cwd(tmp_path):
    """Claude Code runs in a temp dir; the server must still find `ajap`."""
    path = claudecode.write_mcp_config(str(tmp_path))
    server = json.load(open(path))["mcpServers"]["ajap"]
    env = dict(server["env"])
    proc = subprocess.run([server["command"], "-c", "import ajap.mcp_server"],
                          cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr


def test_the_api_key_is_stripped_so_the_run_bills_to_the_subscription():
    env = claudecode._env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env


# ------------------------------------------------- which tab is the job's tab

EXT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "extension", "content.js")


def _same_target(a, b):
    """Run content.js's sameTarget under node, so the shipped code is what's tested."""
    src = open(EXT).read()
    block = re.search(r"function siteKey[\s\S]*?function sameTarget[\s\S]*?\n  \}", src)
    assert block, "sameTarget moved; this test needs updating"
    body = re.sub(r"^  ", "", block.group(0), flags=re.M)
    script = body + "\nprocess.stdout.write(String(sameTarget(%s, %s)))" % (
        json.dumps(a), json.dumps(b))
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                         timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip() == "true"


pytestmark_node = pytest.mark.skipif(shutil.which("node") is None,
                                     reason="node not installed")


@pytestmark_node
@pytest.mark.parametrize("queued,landed", [
    # Greenhouse redirects the board host; this is the common case, and it was
    # broken for every single Greenhouse listing.
    ("https://boards.greenhouse.io/acme/jobs/5148079007",
     "https://job-boards.greenhouse.io/acme/jobs/5148079007"),
    # Pressing Apply extends the path.
    ("https://boards.greenhouse.io/acme/jobs/5148079007",
     "https://job-boards.greenhouse.io/acme/jobs/5148079007/application"),
    ("https://jobs.lever.co/acme/abc-123", "https://jobs.lever.co/acme/abc-123/apply"),
    # Trailing slash and www are noise.
    ("https://jobs.lever.co/acme/abc-123/", "https://www.jobs.lever.co/acme/abc-123"),
])
def test_the_job_tab_is_recognised_after_a_redirect(queued, landed):
    assert _same_target(queued, landed)


@pytestmark_node
@pytest.mark.parametrize("queued,other", [
    # A different posting on the same board must not be filled with this job's
    # answers — that would submit the wrong application.
    ("https://boards.greenhouse.io/acme/jobs/5148079007",
     "https://boards.greenhouse.io/acme/jobs/9999999999"),
    # Nor may a lookalike host claim the job.
    ("https://boards.greenhouse.io/acme/jobs/5148079007",
     "https://evil.example.com/acme/jobs/5148079007"),
    ("https://jobs.lever.co/acme/abc-123", "https://jobs.lever.co/other/xyz-987"),
])
def test_a_different_posting_is_not_mistaken_for_this_one(queued, other):
    assert not _same_target(queued, other)


# ---------------------------------------------- the tools the model reaches for

@pytest.fixture
def pressed(monkeypatch):
    """Capture what tool_key actually sends to the executor."""
    from ajap import mcp_server
    sent = []

    class Ex:
        def run(self, action, inp):
            sent.append((action, inp))
            return None

    monkeypatch.setattr(mcp_server, "_executor", lambda: Ex())
    monkeypatch.setattr(mcp_server, "wait_for_operator", lambda *a, **k: {})
    return sent


def test_the_models_preferred_argument_names_are_honoured(pressed):
    """Claude writes `key` and `text` at least as often as the declared `keys`.

    Reading only `keys` pressed the empty string and still replied "ok", so the
    model believed a field had been cleared and appended its value to the old
    contents.
    """
    from ajap import mcp_server
    for args in ({"keys": "end"}, {"key": "end"}, {"text": "end"}):
        pressed.clear()
        mcp_server.tool_key(args)
        assert pressed == [("key", {"text": "end"})], args


def test_an_empty_key_press_is_an_error_rather_than_a_cheerful_ok(pressed):
    from ajap import mcp_server
    content, is_error = mcp_server._normalize(mcp_server.tool_key({}))
    assert is_error, "silently pressing nothing is what wasted the turns"
    assert not pressed


def test_repeat_presses_the_key_that_many_times(pressed):
    from ajap import mcp_server
    mcp_server.tool_key({"keys": "backspace", "repeat": 3})
    assert pressed == [("key", {"text": "backspace backspace backspace"})]


def test_a_runaway_repeat_is_capped(pressed):
    from ajap import mcp_server
    mcp_server.tool_key({"keys": "backspace", "repeat": 100000})
    assert pressed[0][1]["text"].count("backspace") == 50


def test_a_nonsense_repeat_presses_once(pressed):
    from ajap import mcp_server
    mcp_server.tool_key({"keys": "enter", "repeat": "twice"})
    assert pressed == [("key", {"text": "enter"})]


@pytest.fixture
def page(monkeypatch):
    """Stand in for the extension: record page calls, answer read_form."""
    from ajap import mcp_server
    calls = []
    form = {"fields": [{"idx": 0, "label": "First Name *"},
                       {"idx": 1, "label": "Last name"},
                       {"idx": 2, "label": "School or University"}]}

    def fake_call(path, payload=None, timeout=30.0):
        calls.append((path, payload))
        if payload and payload.get("name") == "read_form":
            return form
        return {"applied": True, "detail": ""}

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    return calls


def _filled(calls):
    return [p["payload"] for _path, p in calls
            if p and p.get("name") == "fill_field"]


def test_a_field_can_be_named_instead_of_indexed(page):
    """The model reaches for the visible label, not an index carried across turns."""
    from ajap import mcp_server
    mcp_server.tool_fill_field({"label": "First Name", "value": "Alex"})
    assert _filled(page) == [{"index": 0, "value": "Alex"}]


def test_label_matching_ignores_the_required_marker_and_case(page):
    from ajap import mcp_server
    mcp_server.tool_fill_field({"label": "last name", "value": "Rivera"})
    assert _filled(page) == [{"index": 1, "value": "Rivera"}]


def test_a_partial_label_still_finds_the_field(page):
    from ajap import mcp_server
    mcp_server.tool_fill_field({"label": "School", "value": "University"})
    assert _filled(page) == [{"index": 2, "value": "University"}]


def test_an_index_is_used_as_given_without_a_form_read(page):
    from ajap import mcp_server
    mcp_server.tool_fill_field({"index": 2, "value": "University"})
    assert _filled(page) == [{"index": 2, "value": "University"}]
    assert not any(p.get("name") == "read_form" for _p, p in page if p)


def test_an_unknown_field_says_so_instead_of_filling_the_wrong_one(page):
    from ajap import mcp_server
    content, is_error = mcp_server._normalize(
        mcp_server.tool_fill_field({"label": "Blood Type", "value": "O"}))
    assert is_error
    assert not _filled(page), "guessing a field here would corrupt the form"


def test_index_zero_is_not_mistaken_for_a_missing_index(page):
    """`if not index` would send field 0 — the first name — down the label path."""
    from ajap import mcp_server
    mcp_server.tool_fill_field({"index": 0, "value": "Alex"})
    assert not any(p.get("name") == "read_form" for _p, p in page if p)


def _may_fill(claim):
    """Run content.js's mayFill under node, so the shipped code is what's tested."""
    src = open(EXT).read()
    block = re.search(r"function mayFill\(claim\) \{[\s\S]*?\n  \}", src)
    assert block, "mayFill moved; this test needs updating"
    body = re.sub(r"^  ", "", block.group(0), flags=re.M)
    script = body + "\nprocess.stdout.write(String(mayFill(%s)))" % json.dumps(claim)
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                         timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip() == "true"


@pytestmark_node
def test_the_owning_tab_fills():
    assert _may_fill({"ok": True, "data": {"owner": True}})


@pytestmark_node
def test_a_tab_that_lost_the_claim_stands_down():
    assert not _may_fill({"ok": True, "data": {"owner": False}})


@pytestmark_node
@pytest.mark.parametrize("claim", [
    {"ok": False, "error": "unknown message"},   # service worker predates claims
    {"ok": False, "error": "fetch failed"},      # AJAP is not running
    {"ok": True},                                # malformed reply
])
def test_an_unanswered_claim_falls_back_to_filling(claim):
    """Standing down here would mean no tab ever fills — an outage, not a fix.

    Chrome keeps serving a cached service worker until the extension is
    reloaded, so this exact case happens every time the message set changes.
    """
    assert _may_fill(claim)


# ---------------------------------------- malformed tool calls from the model

@pytest.fixture
def clicked(monkeypatch):
    from ajap import mcp_server
    sent = []

    class Ex:
        def run(self, action, inp):
            sent.append((action, inp))
            return None

    monkeypatch.setattr(mcp_server, "_executor", lambda: Ex())
    monkeypatch.setattr(mcp_server, "wait_for_operator", lambda *a, **k: {})
    return sent


def test_a_click_with_no_coordinate_is_refused_not_guessed(clicked):
    """Malformed tool calls really happen; a default point lands on a live form."""
    from ajap import mcp_server
    content, is_error = mcp_server._normalize(mcp_server.tool_click({}))
    assert is_error
    assert not clicked, "clicking anywhere here would touch a real application"


def test_a_click_names_its_point(clicked):
    from ajap import mcp_server
    mcp_server.tool_click({"x": 100, "y": 200})
    assert clicked == [("left_click", {"coordinate": [100, 200]})]


def test_a_coordinate_pair_is_accepted_too(clicked):
    from ajap import mcp_server
    mcp_server.tool_click({"coordinate": [10, 20]})
    assert clicked == [("left_click", {"coordinate": [10, 20]})]


def test_a_non_numeric_coordinate_is_refused(clicked):
    from ajap import mcp_server
    content, is_error = mcp_server._normalize(
        mcp_server.tool_click({"x": "left", "y": "top"}))
    assert is_error
    assert not clicked
