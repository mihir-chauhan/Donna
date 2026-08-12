"""AJAP's toolset, exposed over MCP so Claude Code can drive an application.

Run as `python3 -m ajap.mcp_server`; Claude Code spawns it and speaks JSON-RPC
over stdio. Hand-rolled rather than using the `mcp` package because this machine
is on Python 3.8 and both the MCP SDK and claude-agent-sdk require 3.10+.

It runs as a CHILD of Claude Code, not inside AJAP, so everything it needs —
which job is being applied to, the profile, whether the operator has grabbed the
mouse, and where to send the final outcome — travels over the localhost bridge
the Chrome extension already uses. That keeps a single writer on the database
and a single owner of the control flags.
"""
from __future__ import annotations


import json
import os
import re
import sys
import time
import urllib.request

def _default_bridge() -> str:
    """The configured bridge, for a server started without AJAP_BRIDGE:
    person AJAP_PERSON's (default person 1's) bridge port."""
    from .config import AppConfig
    try:
        from . import people
        port = people.effective_config(
            os.environ.get("AJAP_PERSON") or None).autofill_port
    except Exception:                   # unreadable config: the default port
        port = AppConfig.autofill_port
    return f"http://127.0.0.1:{port}"


BRIDGE = os.environ.get("AJAP_BRIDGE") or _default_bridge()
PROTOCOL_VERSION = "2024-11-05"


# --------------------------------------------------------------- bridge calls

def _call(path: str, payload=None, timeout: float = 30.0):
    url = BRIDGE + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
    return json.loads(body) if body else {}


def context() -> dict:
    try:
        return _call("/agent/context")
    except Exception:
        return {}


def control() -> dict:
    try:
        return _call("/control")
    except Exception:
        return {"paused": False, "stopped": False, "human": False, "skip": False}


def wait_for_operator(max_wait: float = 180.0):
    """Block while the operator has the mouse or the run is paused.

    The whole point of the takeover feature is that a queued click never lands
    on whatever is now under the pointer, so this is checked before every action
    that touches the screen — not just between turns.
    """
    waited = 0.0
    while waited < max_wait:
        state = control()
        if state.get("stopped") or state.get("skip"):
            return state
        if not (state.get("human") or state.get("paused")):
            return state
        time.sleep(0.3)
        waited += 0.3
    return control()


# ---------------------------------------------------------------- the toolset

def _screen():
    from .screen import Screen
    screen = Screen()
    screen.follow()
    return screen


def _executor():
    from .executor import PyAutoGuiExecutor
    return PyAutoGuiExecutor(_screen())


# How a screenshot reaches the model. "image" returns it inline as MCP image
# content (what Claude Code and Codex both read). "file" saves a PNG and
# returns its path, for a client whose model only sees images through a
# file-viewing tool of its own (Codex's view_image). "both" does both.
SCREENSHOT_MODE = os.environ.get("AJAP_MCP_SCREENSHOTS", "image")
SHOT_DIR = os.environ.get("AJAP_MCP_SHOT_DIR", "")
_shots = [0]


def tool_screenshot(_args):
    data = _screen().grab()
    content = []
    if SCREENSHOT_MODE in ("file", "both"):
        import base64
        import tempfile
        folder = SHOT_DIR or tempfile.gettempdir()
        os.makedirs(folder, exist_ok=True)
        _shots[0] += 1
        path = os.path.join(folder, "screen-%03d.png" % _shots[0])
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(data))
        content.append({"type": "text", "text": (
            "Screenshot saved to %s. Open it with view_image to see the "
            "screen; ajap_click takes coordinates in that image's pixels."
            % path)})
    if SCREENSHOT_MODE != "file":
        content.append({"type": "image", "data": data, "mimeType": "image/png"})
    return content


def _computer(action: str, args: dict):
    state = wait_for_operator()
    if state.get("stopped"):
        return _text("The operator stopped the run. Stop what you are doing and "
                     "call ajap_request_review or simply finish.")
    if state.get("skip"):
        return _text("The operator skipped this job. Call ajap_skip_application.")
    ex = _executor()
    # Built rather than mutated: popping from `args` after copying left both
    # x/y and coordinate in the payload, and edited the caller's dict besides.
    payload = {k: v for k, v in args.items() if k not in ("x", "y")}
    if "x" in args and "y" in args:
        payload["coordinate"] = [args["x"], args["y"]]
    if isinstance(payload.get("text"), str):
        payload["text"] = _reveal(payload["text"])
    _pointer("start")
    try:
        problem = ex.run(action, payload)
    finally:
        _pointer("end", _position(ex))
    return _text(problem or "ok")


def _position(ex):
    try:
        return list(ex._g.position())
    except Exception:
        return None


def _pointer(phase: str, position=None):
    """Tell AJAP this process is moving the pointer, so its takeover monitor
    does not read our own click as the operator grabbing the mouse.
    Only when the launching engine asked for it (AJAP_MCP_REPORT_POINTER)."""
    if not os.environ.get("AJAP_MCP_REPORT_POINTER"):
        return
    try:
        _call("/agent/pointer", {"phase": phase, "position": position},
              timeout=2.0)
    except Exception:
        pass


# ------------------------------------------------------------------- secrets

# Placeholder -> real value, for this server's life (one application). The
# model only ever sees {{EMAIL}} / {{PASSWORD}}; the real values are swapped
# in at the keystroke, exactly as the api engine does, so a password never
# enters the model's context, its transcript, or the JSON event log.
_SECRETS = {}
PLACEHOLDER_RE = re.compile(r"\{\{[A-Z_]+\}\}")


def _reveal(text: str) -> str:
    if not _SECRETS or not PLACEHOLDER_RE.search(text or ""):
        return text
    for placeholder, real in _SECRETS.items():
        text = text.replace(placeholder, real)
    return text


def _coords(args):
    """(x, y) or None. Tolerates a `coordinate` pair as well as x/y."""
    if "x" in args and "y" in args:
        pair = (args.get("x"), args.get("y"))
    else:
        pair = tuple(args.get("coordinate") or ())[:2]
    if len(pair) != 2:
        return None
    try:
        return int(pair[0]), int(pair[1])
    except (TypeError, ValueError):
        return None


def tool_click(args):
    """Click a point, refusing rather than guessing when the point is missing.

    A malformed tool call arrives here as {}, and reaching straight for
    args["coordinate"] surfaced a bare KeyError the model could not act on.
    Clicking a default point would be worse: it lands somewhere real on a live
    application form.
    """
    point = _coords(args)
    if point is None:
        return _text("No coordinate given. Pass x and y as integers from the "
                     "latest ajap_screenshot.", error=True)
    return _computer("left_click", {"x": point[0], "y": point[1]})


def tool_type(args):
    return _computer("type", {"text": args.get("text", "")})


def tool_key(args):
    """Press a chord, tolerating the argument names the model actually uses.

    Claude reaches for `key`, `text` and `repeat` as often as the declared
    `keys`. Reading only `keys` meant an unrecognised call pressed the empty
    string and still answered "ok", so the model believed it had cleared a field
    and typed its value onto the end of the old one. Silence is the worst
    possible reply here: say what was missing instead.
    """
    combo = (args.get("keys") or args.get("key") or args.get("text") or "").strip()
    if not combo:
        return _text("No key given. Pass keys, e.g. {\"keys\": \"cmd+a\"}.",
                     error=True)
    try:
        repeat = int(args.get("repeat", 1) or 1)
    except (TypeError, ValueError):
        repeat = 1
    repeat = max(1, min(repeat, 50))          # a typo must not hold a key down
    return _computer("key", {"text": " ".join([combo] * repeat)})


def tool_scroll(args):
    return _computer("scroll", {
        "coordinate": [args.get("x", 700), args.get("y", 450)],
        "scroll_direction": args.get("direction", "down"),
        "scroll_amount": args.get("amount", 3)})


def tool_read_form(_args):
    try:
        result = _call("/agent/page", {"name": "read_form", "payload": {}},
                       timeout=60)
    except Exception as e:
        return _text("The page tools are unavailable (%s). Use screenshots." % e,
                     error=True)
    if result.get("error"):
        return _text(str(result["error"]), error=True)
    from . import agent as agent_mod
    return _text(agent_mod._render_form(result))


def _index_for_label(label: str):
    """Resolve a field label to the index the extension addresses fields by.

    The model reaches for the label it can see far more readily than for an
    index it has to carry across turns, and an index of None was rejected with
    a message it could not act on — so it abandoned the page tools and went back
    to clicking pixels, which is the expensive path this whole design avoids.
    """
    want = " ".join((label or "").split()).lower().rstrip("*: ")
    if not want:
        return None
    try:
        form = _call("/agent/page", {"name": "read_form", "payload": {}},
                     timeout=60)
    except Exception:
        return None
    fields = form.get("fields") or []
    for exact in (True, False):
        for field in fields:
            got = " ".join((field.get("label") or "").split()).lower().rstrip("*: ")
            if not got:
                continue
            if (got == want) if exact else (want in got or got in want):
                return field.get("idx")
    return None


def tool_fill_field(args):
    index = args.get("index")
    if index is None:
        index = _index_for_label(args.get("label") or args.get("field") or "")
    if index is None:
        return _text("No such field. Pass index from ajap_read_form, or a label "
                     "exactly as ajap_read_form printed it.", error=True)
    try:
        result = _call("/agent/page", {
            "name": "fill_field",
            "payload": {"index": index,
                        "value": _reveal(str(args.get("value", "")))}},
                       timeout=60)
    except Exception as e:
        return _text("fill_field unavailable (%s)." % e, error=True)
    if result.get("applied"):
        return _text("Filled. " + (result.get("detail") or ""))
    return _text("Could not fill that field. %s Call ajap_fill_field again with "
                 "the EXACT option text shown, or use the computer tools."
                 % (result.get("detail") or ""), error=True)


def tool_ask_user(args):
    question = args.get("question", "")
    try:
        answer = _call("/agent/qa", {"question": question}).get("answer")
    except Exception:
        answer = None
    if answer:
        return _text(answer)
    try:
        _call("/agent/outcome", {"status": "deferred_question",
                                 "question": question,
                                 "context": args.get("context", "")})
    except Exception:
        pass
    return _text("DEFERRED — the operator will answer this later. Leave this "
                 "field blank and continue with the rest of the form.")


def tool_get_credentials(args):
    try:
        creds = _call("/agent/credentials", {
            "site": args.get("site", ""),
            "new_password": bool(args.get("new_password"))})
    except Exception as e:
        return _text("credentials unavailable (%s)" % e, error=True)
    _SECRETS["{{EMAIL}}"] = creds.get("email", "")
    _SECRETS["{{PASSWORD}}"] = creds.get("password", "")
    return _text("Type {{EMAIL}} into the email field and {{PASSWORD}} into the "
                 "password field, literally, with ajap_type or ajap_fill_field. "
                 "These are placeholders; the real values are typed for you.")


def _finish(status: str, args: dict):
    payload = {"status": status,
               "summary": args.get("summary") or args.get("reason") or "",
               "blockers": args.get("blockers") or [],
               "confident": bool(args.get("confident"))}
    try:
        _call("/agent/outcome", payload)
    except Exception:
        pass
    return _text("Recorded (%s). You are done with this application — reply with "
                 "a one-line summary and stop." % status)


TOOLS = [
    ("ajap_screenshot", "Take a screenshot of the operator's screen.",
     {"type": "object", "properties": {}}, tool_screenshot),
    ("ajap_click", "Click at a point on the screen, in screenshot coordinates.",
     {"type": "object",
      "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}},
      "required": ["x", "y"]}, tool_click),
    ("ajap_type", "Type text into whatever currently has keyboard focus.",
     {"type": "object", "properties": {"text": {"type": "string"}},
      "required": ["text"]}, tool_type),
    ("ajap_key",
     "Press a key or chord, e.g. 'enter', 'tab', 'cmd+a'. On macOS use cmd, not "
     "ctrl, for editing shortcuts. Set repeat to press it several times.",
     {"type": "object",
      "properties": {"keys": {"type": "string"},
                     "repeat": {"type": "integer"}},
      "required": ["keys"]}, tool_key),
    ("ajap_scroll", "Scroll the page a few lines at a point.",
     {"type": "object",
      "properties": {"x": {"type": "integer"}, "y": {"type": "integer"},
                     "direction": {"type": "string",
                                   "enum": ["up", "down", "left", "right"]},
                     "amount": {"type": "integer"}}}, tool_scroll),
    ("ajap_read_form",
     "Read the application form as text: every field with its label, type, "
     "required flag, current value, dropdown options and any validation errors. "
     "Use this FIRST and to check for validation errors; it is cheaper and "
     "more reliable than a screenshot.",
     {"type": "object", "properties": {}}, tool_read_form),
    ("ajap_fill_field",
     "Set one field. Identify it by its index from ajap_read_form, or by its "
     "label. Handles text, dropdowns, searchable dropdowns, radios and "
     "checkboxes.",
     {"type": "object",
      "properties": {"index": {"type": "integer"},
                     "label": {"type": "string"},
                     "value": {"type": "string"}},
      "required": ["value"]}, tool_fill_field),
    ("ajap_ask_user",
     "Raise a question you cannot answer from the profile or resume. It is "
     "deferred to the operator; leave the field blank and carry on.",
     {"type": "object",
      "properties": {"question": {"type": "string"},
                     "context": {"type": "string"}},
      "required": ["question"]}, tool_ask_user),
    ("ajap_get_credentials",
     "Get the login for this site, creating or rotating one as needed. "
     "Returns the placeholders {{EMAIL}} and {{PASSWORD}}: type them literally "
     "and the real values are substituted as they are typed. Set new_password "
     "true when running a password reset.",
     {"type": "object",
      "properties": {"site": {"type": "string"},
                     "new_password": {"type": "boolean"}},
      "required": ["site"]}, tool_get_credentials),
    ("ajap_mark_prepared",
     "Every page is filled and the final Submit button is on screen. Do NOT "
     "press Submit — AJAP submits after review. Set confident true only if "
     "every required field holds an answer taken directly from the profile, "
     "resume or remembered answers, with nothing guessed, deferred or blocked.",
     {"type": "object",
      "properties": {"summary": {"type": "string"},
                     "confident": {"type": "boolean"}},
      "required": ["summary"]}, lambda a: _finish("prepared", a)),
    ("ajap_request_review",
     "Park this application for the operator: you filled what you could but "
     "something blocks completion (CAPTCHA, login wall, verification).",
     {"type": "object",
      "properties": {"summary": {"type": "string"},
                     "blockers": {"type": "array", "items": {"type": "object"}}},
      "required": ["summary"]}, lambda a: _finish("needs_review", a)),
    ("ajap_skip_application",
     "Abandon this application — wrong role, dead page, or not worth pursuing.",
     {"type": "object", "properties": {"reason": {"type": "string"}},
      "required": ["reason"]}, lambda a: _finish("skipped", a)),
]

HANDLERS = {name: fn for name, _d, _s, fn in TOOLS}
SCHEMAS = [{"name": n, "description": d, "inputSchema": s} for n, d, s, _f in TOOLS]


def _text(text: str, error: bool = False):
    return [{"type": "text", "text": text}], error


def _normalize(result):
    """Handlers may return content, or (content, is_error)."""
    if isinstance(result, tuple):
        return result[0], bool(result[1])
    return result, False


# ------------------------------------------------------------------ JSON-RPC

def _send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def serve(stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        method, rid = req.get("method"), req.get("id")
        if method == "initialize":
            _send({"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ajap", "version": "1.0.0"}}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": SCHEMAS}})
        elif method == "tools/call":
            name = req["params"]["name"]
            args = req["params"].get("arguments") or {}
            handler = HANDLERS.get(name)
            if handler is None:
                _send({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": "unknown tool " + name}],
                    "isError": True}})
                continue
            try:
                content, is_error = _normalize(handler(args))
            except Exception as e:                 # a tool fault is not fatal
                content, is_error = [{"type": "text",
                                      "text": "tool error: %s" % e}], True
            _send({"jsonrpc": "2.0", "id": rid,
                   "result": {"content": content, "isError": is_error}})
        elif rid is not None:
            _send({"jsonrpc": "2.0", "id": rid,
                   "error": {"code": -32601, "message": "no method %s" % method}})


if __name__ == "__main__":
    serve()
