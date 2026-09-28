"""The interlock: AJAP must not be able to send an application.

Defence in depth, because the click gate in ajap/flow.py only covers clicks that
flow.decide asked for. This covers the rest — a stray Enter key, a site script
reacting to a filled field, a model with a submit tool, and code not yet written.

Layers, from outermost in:
  1. `never_submit` config, on by default.
  2. The bridge tells the extension, on every /job poll.
  3. The extension blocks any submission not downstream of a real human event.
  4. The model engines have no submit tool at all; they stop at the final
     Submit and the controller presses it after approval.

Layer 3 lives in JavaScript and cannot run under pytest; what is checked here is
that its load-bearing pieces are still present in the file, which is the
realistic regression (someone edits content.js and drops the guard).
"""
import os
import re

from ajap import controller as controller_mod
from ajap.agent import ApplicationAgent
from ajap.bridge import BridgeState
from ajap.config import AppConfig
from ajap.controller import Controller

from .test_deterministic import _listing

CONTENT_JS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "extension", "content.js")


# ------------------------------------------------------------ layer 1: config

def test_never_submit_is_on_by_default():
    """A guard you have to switch on is off in exactly the situation you did
    not think about."""
    assert AppConfig().never_submit is True


# ------------------------------------------------------------ layer 2: bridge

def test_the_bridge_defaults_to_forbidding_submission():
    assert BridgeState().never_submit is True


def test_arming_a_job_carries_the_flag():
    state = BridgeState()
    state.set_job("https://x.com/1", {}, never_submit=True)
    assert state.never_submit is True
    state.set_job("https://x.com/1", {}, never_submit=False)
    assert state.never_submit is False


def test_a_job_armed_without_saying_is_still_guarded():
    state = BridgeState()
    state.set_job("https://x.com/1", {})
    assert state.never_submit is True


class _RecordingBridge:
    def __init__(self):
        self.armed = {}

    def set_job(self, url, profile, **kw):
        self.armed = dict(kw, url=url)

    def clear_job(self):
        pass

    def wait_for_report(self, timeout):
        return {"filled": [], "unfilled": []}


def test_the_controller_arms_the_guard(monkeypatch, store):
    monkeypatch.setattr(controller_mod.browser, "open_url", lambda *a, **k: True)
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    bridge = _RecordingBridge()
    cfg = AppConfig(engine="autofill", enable_autofill_bridge=False,
                    walk_pages=False, window_per_job=False)
    ctl = Controller(client_factory=lambda: None, executor_factory=lambda: None,
                     cfg=cfg, bridge=bridge)
    store.upsert_listing(_listing(), "queued")
    ctl._apply_one(store, _listing())
    assert bridge.armed["never_submit"] is True


# ------------------------------------------------------- layer 4: model tools

def _tool_names(cfg):
    agent = ApplicationAgent(None, None, None, cfg)
    return {t["name"] for t in agent._custom_tools()}


def test_the_api_engine_has_no_submit_tool_in_any_configuration():
    """Structural, not prompted: a tool that is not in the list cannot be called
    however the model is talked into it — whatever never_submit says."""
    for guard in (True, False):
        names = _tool_names(AppConfig(never_submit=guard,
                                      enable_autofill_bridge=False))
        assert "mark_submitted" not in names
        assert "mark_prepared" in names      # it still needs a way to finish


def test_the_claude_code_engine_has_no_submit_tool_at_all():
    from ajap.claudecode import ALL_TOOLS
    assert not [t for t in ALL_TOOLS if "submit" in t]


# ------------------------------------------------- layer 3: the DOM interlock

def _content_js() -> str:
    with open(CONTENT_JS, encoding="utf-8") as fh:
        return fh.read()


def test_the_page_blocks_submit_events_it_did_not_get_from_a_human():
    src = _content_js()
    assert "guardArmed" in src
    assert re.search(r'addEventListener\("submit"', src)
    assert "preventDefault()" in src
    assert "isTrusted" in src


def test_the_programmatic_submit_entry_points_are_patched():
    """form.submit() fires no submit event, so the listener alone is not enough."""
    src = _content_js()
    assert "HTMLFormElement.prototype.submit =" in src
    assert "HTMLFormElement.prototype.requestSubmit =" in src


def test_the_guard_is_armed_before_any_fill_runs():
    """An interlock that switches on after the action it was meant to stop is
    not an interlock.

    Scoped to tick(), which is the only path that reaches a fill from a cold
    page (startFill() runs the page-load fill). The other `run()` call lives
    in the command handler, which is only reachable from commandLoop(), which
    tick() starts after arming.
    """
    src = _content_js()
    tick = src[src.index("async function tick()"):]
    armed_at = tick.index("guardArmed = job.data.never_submit")
    ran_at = tick.index("startFill();")
    assert armed_at < ran_at, "tick() fills before arming the interlock"


def test_the_fill_command_is_only_reachable_after_arming():
    """The other run() call. Reachable only from commandLoop, which tick starts
    once the guard is on — so it inherits the guarantee rather than bypassing it."""
    src = _content_js()
    handler_at = src.index('cmd.name === "autofill_now"')
    loop_at = src.index("async function commandLoop()")
    assert loop_at < handler_at          # the handler is inside commandLoop
    tick = src[src.index("async function tick()"):]
    assert tick.index("guardArmed") < tick.index("commandLoop()")


def test_the_click_helper_refuses_submit_labels_independently():
    src = _content_js()
    assert "JS_STOP_RE" in src
    assert "refused: submit-like label" in src


def test_tabs_are_reported_but_never_a_submit_in_the_extension():
    """An "Application" tab (Ashby) is a control the walk may press, so the
    extension must list and find it; but no tab is ever the submit label."""
    src = _content_js()
    sel = re.search(r"const CONTROL_SEL = ([^;]+);", src).group(1)
    assert "[role=tab]" in sel
    assert 'type: tab ? "tab"' in src
    assert 'getAttribute("aria-selected") === "true"' in src
    submit = src[src.index("function submitLabel"):]
    assert 'c.type !== "tab" && JS_STOP_RE' in submit[:submit.index("}")]


def test_the_extension_version_matches_the_manifest():
    """A stale EXT_VERSION makes the self-reload check lie about what is loaded."""
    import json
    manifest = json.load(open(os.path.join(os.path.dirname(CONTENT_JS),
                                           "manifest.json")))
    found = re.search(r'EXT_VERSION\s*=\s*"([^"]+)"', _content_js()).group(1)
    assert found == manifest["version"]


# ------------------------------- a missing extension is a setup error, not a job

def test_no_extension_at_all_halts_rather_than_parking_every_job(store):
    """It fails every listing identically, so parking them one at a time walks
    the whole queue into needs_review for a reason about none of them."""
    import pytest

    from ajap.deterministic import AutofillAgent
    from .test_deterministic import FakeBridge

    bridge = FakeBridge(None, hits={})          # nothing ever contacted us
    agent = AutofillAgent(store, AppConfig(enable_autofill_bridge=False,
                                           walk_pages=False,
                                           autofill_wait_secs=1), bridge)
    with pytest.raises(RuntimeError, match="not loaded"):
        agent.apply(_listing())


def test_that_error_is_a_halting_one():
    from ajap.controller import _is_halting
    assert _is_halting(RuntimeError("the AJAP extension is not loaded")) is True


def test_a_live_extension_parks_the_single_job_instead(store):
    """Extension present, this page silent — that really is about this posting."""
    from ajap.deterministic import AutofillAgent
    from .test_deterministic import FakeBridge

    bridge = FakeBridge(None, hits={"job": 12, "plan": 3})
    result = AutofillAgent(store, AppConfig(enable_autofill_bridge=False,
                                            walk_pages=False,
                                            autofill_wait_secs=1),
                           bridge).apply(_listing())
    assert result.status == "needs_review"
    assert "loaded but this page never reported" in result.reason


# ------------------------------------------- the page's own submit entry points

EXT_DIR = os.path.dirname(CONTENT_JS)


def _ext(name) -> str:
    with open(os.path.join(EXT_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def test_the_page_world_guard_is_registered_before_the_page_runs():
    """content.js lives in an isolated world with its own prototypes; the site's
    own form.submit() is only reachable from the MAIN world, at document_start."""
    import json
    manifest = json.loads(_ext("manifest.json"))
    main = [cs for cs in manifest["content_scripts"] if cs.get("world") == "MAIN"]
    assert main and main[0]["js"] == ["guard_main.js"]
    assert main[0]["run_at"] == "document_start"
    assert main[0]["all_frames"] is True


def test_the_page_world_guard_patches_both_entry_points():
    src = _ext("guard_main.js")
    assert "proto.submit = function" in src
    assert "proto.requestSubmit = function" in src
    assert "data-ajap-guard" in src and "data-ajap-pass" in src


def test_both_halves_share_the_guard_state():
    src = _content_js()
    assert 'setAttribute("data-ajap-guard"' in src
    assert 'setAttribute("data-ajap-pass"' in src
    assert '"ajap:blocked"' in src


def test_the_submit_command_needs_the_bridges_authorization():
    src = _content_js()
    body = src[src.index("function submitApplication("):]
    body = body[:body.index("\n  }\n")]
    assert "payload.authorized !== true" in body
    assert body.index("payload.authorized") < body.index("grantPass()")


def test_command_results_echo_their_id():
    src = _content_js()
    assert 'send("command_result", { id: cmd.id' in src
    assert 'send("command", { token: TAB_TOKEN })' in src


def test_the_js_stop_words_match_flow_py():
    """Two independent refusals are only worth having if they agree on what a
    submit button looks like."""
    from ajap import flow
    found = re.search(r"const JS_STOP_RE =\s*/(.+)/i;", _content_js()).group(1)
    js = re.compile(found, re.I)
    group = re.search(r"\((.*)\)", flow.STOP_RE.pattern).group(1)
    for alternative in group.split("|"):
        label = alternative.replace(r"\s+", " ").replace("\\", "")
        assert flow.STOP_RE.search(label), label       # the phrase is sane
        assert js.search(label), f"content.js would press {label!r}"


def test_polling_slows_down_instead_of_stopping():
    """A tab parked for review must still answer when you resume it."""
    src = _content_js()
    assert "SLOW_POLL_MS" in src
    assert "MAX_POLLS" not in src


def test_the_extension_finds_the_bridge_port_itself():
    import json
    manifest = json.loads(_ext("manifest.json"))
    assert "http://127.0.0.1/*" in manifest["host_permissions"]
    assert "scripting" in manifest["permissions"]
    bg = _ext("background.js")
    assert 'getURL("bridge_port.json")' in bg
    assert "127.0.0.1:8765" not in bg


# ------------------------------------------ JavaScript, where node is present

def _node():
    import shutil
    return shutil.which("node")


def test_every_extension_script_parses():
    import subprocess

    import pytest
    if not _node():
        pytest.skip("node is not installed")
    for name in ("content.js", "background.js", "guard_main.js"):
        out = subprocess.run([_node(), "--check", os.path.join(EXT_DIR, name)],
                             capture_output=True, text=True)
        assert out.returncode == 0, f"{name}: {out.stderr}"


_GUARD_HARNESS = r"""
const vm = require("vm");
const attrs = {};
const events = [];
const listeners = {};
const root = { getAttribute: (k) => (k in attrs ? attrs[k] : null),
               setAttribute: (k, v) => { attrs[k] = String(v); } };
function HTMLFormElement() {}
let sent = 0;
HTMLFormElement.prototype.submit = function () { sent++; };
HTMLFormElement.prototype.requestSubmit = function () { sent++; };
const document = {
  documentElement: root,
  addEventListener: (t, fn) => { listeners[t] = fn; },
  dispatchEvent: (e) => events.push(e.detail),
};
class CustomEvent { constructor(t, o) { this.type = t; this.detail = o.detail; } }
const ctx = { window: {}, document, HTMLFormElement, CustomEvent, Date, Number,
              String, Math };
vm.createContext(ctx);
vm.runInContext(require("fs").readFileSync(process.argv[2], "utf8"), ctx);
const form = new HTMLFormElement();
const out = {};
form.submit(); out.unarmed = sent;                       // guard off: passes
attrs["data-ajap-guard"] = "1";
form.submit(); out.armed = sent;                         // blocked
attrs["data-ajap-pass"] = String(Date.now() + 5000);
form.requestSubmit(); out.pass = sent;                   // authorized: passes
out.tail = Number(attrs["data-ajap-pass"]) - Date.now() <= 400;
attrs["data-ajap-pass"] = String(Date.now() - 1);
form.submit(); out.lapsed = sent;                        // re-armed: blocked
listeners.click({ isTrusted: true });
form.submit(); out.human = sent;                         // a real click: passes
out.blocked = events;
console.log(JSON.stringify(out));
"""


def test_the_page_world_guard_blocks_until_authorized(tmp_path):
    import json
    import subprocess

    import pytest
    if not _node():
        pytest.skip("node is not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(_GUARD_HARNESS)
    out = subprocess.run([_node(), str(harness), os.path.join(EXT_DIR, "guard_main.js")],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout)
    assert result["unarmed"] == 1
    assert result["armed"] == 1          # blocked
    assert result["pass"] == 2           # the authorized one went through
    assert result["tail"] is True        # ...and closed the pass behind it
    assert result["lapsed"] == 2         # blocked again
    assert result["human"] == 3          # a person is never blocked
    assert result["blocked"] == ["page form.submit()", "page form.submit()"]
