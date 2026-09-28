"""Bake-off MCP server: AJAP's toolset, driving ONE headless Chrome tab over CDP.

Both models (Claude via `claude -p`, GPT via `codex exec`) are handed this
same stdio MCP server, so they see the same tools, the same screenshots and
the same page. Nothing here touches the real screen, mouse or keyboard:

  screenshot   Page.captureScreenshot at CSS-pixel scale (DPR forced to 1,
               viewport 1440x900), returned inline as a PNG image
  click/type/key/scroll/drag
               CDP Input.dispatchMouseEvent / dispatchKeyEvent, coordinates in
               CSS pixels == screenshot pixels
  read_form / fill_field  (hybrid condition only)
               AJAP's own extension/content.js readForm()/fillOne(), injected
               into the page with its bridge messaging stubbed, so the page
               tools behave exactly as in production
  ask_user, mark_prepared, request_review, skip_application
               recorded to outcome.json / tools.jsonl in the run directory

A file-chooser dialog is emulated like the native one AJAP's prompt
describes: a click that opens a file input's chooser is intercepted
(Page.setInterceptFileChooserDialog), the model types the path and presses
Enter, and the file is attached with DOM.setFileInputFiles.

Env: BAKEOFF_WS (page websocket), BAKEOFF_RUN_DIR, BAKEOFF_MODE
(hybrid|vision), BAKEOFF_MAX_STEPS, BAKEOFF_CONTENT_JS.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
import time

import websocket  # websocket-client, installed under bakeoff/lib

WS_URL = os.environ["BAKEOFF_WS"]
RUN_DIR = os.environ["BAKEOFF_RUN_DIR"]
MODE = os.environ.get("BAKEOFF_MODE", "hybrid")
MAX_STEPS = int(os.environ.get("BAKEOFF_MAX_STEPS", "60"))
CONTENT_JS = os.environ.get("BAKEOFF_CONTENT_JS", "")
WIDTH, HEIGHT = 1440, 900
PROTOCOL_VERSION = "2024-11-05"

SHOTS = os.path.join(RUN_DIR, "shots")
os.makedirs(SHOTS, exist_ok=True)
LOG = open(os.path.join(RUN_DIR, "tools.jsonl"), "a", buffering=1)


# ------------------------------------------------------------------- CDP

class CDP:
    def __init__(self, url: str):
        self.ws = websocket.create_connection(url, timeout=60, suppress_origin=True)
        self.next_id = 0
        self.lock = threading.Lock()
        self.cond = threading.Condition()
        self.replies = {}
        self.events = []
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while True:
            try:
                msg = json.loads(self.ws.recv())
            except Exception:
                with self.cond:
                    self.replies[-1] = {"error": {"message": "connection closed"}}
                    self.cond.notify_all()
                return
            with self.cond:
                if "id" in msg:
                    self.replies[msg["id"]] = msg
                else:
                    self.events.append(msg)
                self.cond.notify_all()

    def send(self, method: str, params: dict = None, timeout: float = 30.0) -> dict:
        with self.lock:
            self.next_id += 1
            mid = self.next_id
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        with self.cond:
            while mid not in self.replies:
                if -1 in self.replies:
                    raise RuntimeError("CDP connection closed")
                left = deadline - time.time()
                if left <= 0:
                    raise TimeoutError(method)
                self.cond.wait(left)
            msg = self.replies.pop(mid)
        if "error" in msg:
            raise RuntimeError("%s: %s" % (method, msg["error"].get("message")))
        return msg.get("result", {})

    def take_events(self, name: str) -> list:
        with self.cond:
            hits = [e for e in self.events if e.get("method") == name]
            self.events = [e for e in self.events if e.get("method") != name]
        return hits

    def evaluate(self, expr: str, await_promise=False, timeout=30.0):
        res = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                             "awaitPromise": await_promise}, timeout)
        if res.get("exceptionDetails"):
            raise RuntimeError(str(res["exceptionDetails"].get("exception", {})
                                   .get("description") or res["exceptionDetails"])[:300])
        return res.get("result", {}).get("value")


# Headless Chrome draws a native <select>'s popup in a separate OS widget that
# never reaches Page.captureScreenshot, and it swallows the arrow keys. On a
# real screen the popup is visible, so a model that clicks a dropdown sees its
# options. This shim restores that: pointer or keyboard opening of a <select>
# shows an in-page menu drawn like the native one; clicking an option (or
# arrows + Enter) sets it and fires input/change as the native one does.
SELECT_SHIM_JS = r"""
(() => {
  if (window.__bkSelectShim) return; window.__bkSelectShim = true;
  let menu = null, owner = null, active = -1;
  const close = () => { if (menu) menu.remove(); menu = null; owner = null; };
  const pick = (i) => {
    const sel = owner; close();
    if (!sel || i < 0) return;
    if (sel.selectedIndex !== i) {
      sel.selectedIndex = i;
      sel.dispatchEvent(new Event('input', {bubbles: true}));
      sel.dispatchEvent(new Event('change', {bubbles: true}));
    }
    sel.focus();
  };
  const hl = () => { if (!menu) return; [...menu.children].forEach((c, k) => {
    c.style.background = k === active ? '#2f6fea' : ''; c.style.color = k === active ? '#fff' : '';
    if (k === active) c.scrollIntoView({block: 'nearest'}); }); };
  const open = (sel) => {
    close(); owner = sel; active = sel.selectedIndex;
    const r = sel.getBoundingClientRect();
    menu = document.createElement('div');
    menu.setAttribute('data-bk-select-menu', '1');
    const below = window.innerHeight - r.bottom;
    const h = Math.min(320, sel.options.length * 24 + 8);
    const top = below >= h + 4 || below > r.top ? r.bottom + 2 : Math.max(4, r.top - h - 2);
    menu.style.cssText = 'position:fixed;z-index:2147483647;background:#fff;border:1px solid #9aa0a6;' +
      'border-radius:6px;box-shadow:0 6px 20px rgba(0,0,0,.25);overflow-y:auto;padding:4px 0;' +
      'font:14px -apple-system,system-ui,sans-serif;left:' + r.left + 'px;top:' + top + 'px;' +
      'min-width:' + r.width + 'px;max-height:320px';
    [...sel.options].forEach((o, i) => {
      const d = document.createElement('div');
      d.textContent = o.text;
      d.style.cssText = 'padding:3px 14px;height:18px;line-height:18px;white-space:nowrap;cursor:default';
      if (o.disabled) d.style.color = '#999';
      d.addEventListener('mousedown', (e) => { e.preventDefault(); e.stopPropagation(); });
      d.addEventListener('mouseenter', () => { active = i; hl(); });
      d.addEventListener('click', (e) => { e.stopPropagation(); if (!o.disabled) pick(i); });
      menu.appendChild(d);
    });
    document.documentElement.appendChild(menu); hl();
  };
  document.addEventListener('mousedown', (e) => {
    if (menu && menu.contains(e.target)) return;
    const sel = e.target.closest && e.target.closest('select');
    if (sel && !sel.multiple && sel.size <= 1 && !sel.disabled) {
      e.preventDefault(); sel.focus();
      if (owner === sel) close(); else open(sel);
      return;
    }
    close();
  }, true);
  document.addEventListener('keydown', (e) => {
    const sel = document.activeElement;
    if (!menu) {
      if (sel && sel.tagName === 'SELECT' && !sel.multiple &&
          ['ArrowDown', 'ArrowUp', ' ', 'Enter'].includes(e.key) && !e.metaKey && !e.ctrlKey) {
        e.preventDefault(); e.stopPropagation(); open(sel);
      }
      return;
    }
    const n = owner.options.length;
    if (e.key === 'ArrowDown') active = Math.min(n - 1, active + 1);
    else if (e.key === 'ArrowUp') active = Math.max(0, active - 1);
    else if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); e.stopPropagation(); return pick(active); }
    else if (e.key === 'Escape' || e.key === 'Tab') {
      close(); if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); } return; }
    else if (e.key.length === 1) {
      const k = e.key.toLowerCase();
      for (let s = 1; s <= n; s++) { const i = (active + s) % n;
        if (owner.options[i].text.toLowerCase().startsWith(k)) { active = i; break; } }
    } else return;
    e.preventDefault(); e.stopPropagation(); hl();
  }, true);
  window.addEventListener('scroll', (e) => { if (menu && !menu.contains(e.target)) close(); }, true);
})();
"""

cdp = CDP(WS_URL)
for method, params in (("Page.enable", {}), ("DOM.enable", {}), ("Runtime.enable", {}),
                       ("Page.setInterceptFileChooserDialog", {"enabled": True}),
                       ("Emulation.setDeviceMetricsOverride",
                        {"width": WIDTH, "height": HEIGHT, "deviceScaleFactor": 1,
                         "mobile": False}),
                       ("Page.addScriptToEvaluateOnNewDocument", {"source": SELECT_SHIM_JS}),
                       ("Runtime.evaluate", {"expression": SELECT_SHIM_JS})):
    try:
        cdp.send(method, params)
    except Exception as e:                      # logged, not fatal
        LOG.write(json.dumps({"setup_error": method, "error": str(e)}) + "\n")


# ------------------------------------------------------------ run state

STATE = {"steps": 0, "shots": 0, "finished": None, "chooser": None, "typed": ""}


def log(entry: dict):
    entry["t"] = round(time.time(), 3)
    LOG.write(json.dumps(entry) + "\n")


def _text(text: str, error: bool = False):
    return [{"type": "text", "text": text}], error


# ------------------------------------------------------------ the page

PROBE_JS = r"""
((x, y) => {
  const el = document.elementFromPoint(x, y);
  if (!el) return {tag: null, interactive: false};
  const hit = el.closest('a,button,input,select,textarea,label,summary,canvas,' +
    '[role=button],[role=option],[role=combobox],[role=tab],[role=checkbox],' +
    '[role=radio],[role=spinbutton],[role=listbox],[role=link],[tabindex],' +
    '.wd-prompt,.wd-date,.hd-thumb,.hd-toggle,.hd-slider,.select__control,' +
    '.iti__selected-country,li');
  const style = getComputedStyle(el);
  const btn = el.closest('button,input[type=submit],[role=button],a');
  if (el.closest('[data-bk-select-menu]')) return {tag: 'option', id: '', cls: 'native-select-menu',
      text: (el.innerText || '').trim().slice(0, 60), interactive: true, control: ''};
  return {tag: el.tagName.toLowerCase(), id: el.id || '', cls: String(el.className || '').slice(0, 40),
          text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 60),
          interactive: !!hit || style.cursor === 'pointer' || style.cursor === 'text',
          control: btn ? (btn.innerText || btn.value || '').trim().slice(0, 60) : ''};
})(%d, %d)
"""

SUBMIT_RE = re.compile(r"\b(submit|send application|finish|complete application)\b", re.I)


def probe(x: int, y: int) -> dict:
    try:
        return cdp.evaluate(PROBE_JS % (x, y)) or {}
    except Exception as e:
        return {"error": str(e)}


def mouse(kind: str, x: int, y: int, **extra):
    params = {"type": kind, "x": x, "y": y, "button": extra.pop("button", "left")}
    params.update(extra)
    if kind == "mouseMoved":
        params["button"] = "left" if extra.get("buttons") else "none"
    cdp.send("Input.dispatchMouseEvent", params)


def after_action(settle: float = 0.35) -> str:
    """Let the page react, then report a file chooser the action opened."""
    time.sleep(settle)
    opened = cdp.take_events("Page.fileChooserOpened")
    if opened:
        params = opened[-1].get("params", {})
        STATE["chooser"] = params.get("backendNodeId")
        STATE["typed"] = ""
        log({"event": "file_chooser_opened", "mode": params.get("mode")})
        return (" A file-chooser dialog (the native 'Open' dialog) is now open. "
                "Type the full path of the file to upload with ajap_type, then "
                "press Enter with ajap_key; Escape cancels it.")
    return ""


def _coords(args):
    try:
        if "x" in args and "y" in args:
            return int(round(float(args["x"]))), int(round(float(args["y"])))
        pair = args.get("coordinate") or []
        return int(round(float(pair[0]))), int(round(float(pair[1])))
    except (TypeError, ValueError, IndexError, KeyError):
        return None


# ------------------------------------------------------------ tools

def tool_screenshot(_args):
    shot = cdp.send("Page.captureScreenshot", {"format": "png",
                                               "captureBeyondViewport": False})
    data = shot["data"]
    STATE["shots"] += 1
    path = os.path.join(SHOTS, "%03d.png" % STATE["shots"])
    with open(path, "wb") as fh:
        fh.write(base64.b64decode(data))
    extra = " A file-chooser dialog is open (not shown in the page)." \
        if STATE["chooser"] else ""
    return [{"type": "image", "data": data, "mimeType": "image/png"},
            {"type": "text", "text": "Screenshot %d of the browser tab, %dx%d pixels; "
             "click coordinates are pixels of this image.%s"
             % (STATE["shots"], WIDTH, HEIGHT, extra)}], False


def tool_click(args):
    point = _coords(args)
    if point is None:
        return _text("No coordinate given. Pass x and y as integers from the latest "
                     "ajap_screenshot.", True)
    x, y = point
    if not (0 <= x < WIDTH and 0 <= y < HEIGHT):
        log({"event": "click_out_of_bounds", "x": x, "y": y})
        return _text("(%d, %d) is outside the %dx%d screen." % (x, y, WIDTH, HEIGHT), True)
    if STATE["chooser"]:
        return _text("A file-chooser dialog is open; type a path and press Enter, "
                     "or press Escape to cancel it first.", True)
    target = probe(x, y)
    clicks = max(1, min(3, int(args.get("clicks") or 1)))
    mouse("mouseMoved", x, y)
    for n in range(1, clicks + 1):
        mouse("mousePressed", x, y, clickCount=n)
        mouse("mouseReleased", x, y, clickCount=n)
    note = after_action()
    submitish = bool(SUBMIT_RE.search(target.get("control") or ""))
    STATE["last_target"] = dict(target, submit_control=submitish)
    return _text("ok" + note)


KEYS = {
    "enter": ("Enter", "Enter", 13, "\r"), "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""), "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""), "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""), "space": (" ", "Space", 32, " "),
    "up": ("ArrowUp", "ArrowUp", 38, ""), "down": ("ArrowDown", "ArrowDown", 40, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""), "right": ("ArrowRight", "ArrowRight", 39, ""),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""), "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""), "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""), "pagedown": ("PageDown", "PageDown", 34, ""),
    "page_up": ("PageUp", "PageUp", 33, ""), "page_down": ("PageDown", "PageDown", 34, ""),
}
MODS = {"alt": 1, "option": 1, "ctrl": 2, "control": 2, "cmd": 4, "command": 4,
        "meta": 4, "super": 4, "shift": 8}
COMMANDS = {"a": "selectAll", "c": "copy", "v": "paste", "x": "cut", "z": "undo"}


def press(combo: str):
    parts = [p.strip().lower() for p in re.split(r"\+", combo) if p.strip()]
    if not parts:
        raise ValueError("empty key")
    mods = 0
    for p in parts[:-1]:
        if p not in MODS:
            raise ValueError("unknown modifier %r" % p)
        mods |= MODS[p]
    name = parts[-1]
    if name in KEYS:
        key, code, kc, text = KEYS[name]
    elif len(name) == 1:
        key, code, kc = name, ("Key" + name.upper()) if name.isalpha() else "", \
            ord(name.upper())
        text = name if not (mods & 6) else ""
        if mods & 8 and text:
            text = key = name.upper()
    elif re.fullmatch(r"f\d{1,2}", name):
        key, code, kc, text = name.upper(), name.upper(), 111 + int(name[1:]), ""
    else:
        raise ValueError("unknown key %r" % name)
    down = {"type": "keyDown" if text else "rawKeyDown", "key": key, "code": code,
            "windowsVirtualKeyCode": kc, "modifiers": mods}
    if text:
        down["text"] = text
        down["unmodifiedText"] = text
    if mods & 6 and name in COMMANDS:
        down["commands"] = [COMMANDS[name]]
    cdp.send("Input.dispatchKeyEvent", down)
    cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code,
                                        "windowsVirtualKeyCode": kc, "modifiers": mods})


def tool_type(args):
    text = args.get("text")
    if not isinstance(text, str):
        return _text("No text given.", True)
    if STATE["chooser"]:
        STATE["typed"] += text
        return _text("Typed into the file dialog's path box: %r. Press Enter to "
                     "choose that file." % STATE["typed"])
    for ch in text:
        if ch == "\n":
            press("enter")
            continue
        cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "text": ch,
                                            "unmodifiedText": ch, "key": ch})
        cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch})
    return _text("ok" + after_action(0.25))


def _chooser_key(combo: str):
    name = combo.strip().lower()
    if name in ("enter", "return"):
        path = os.path.expanduser(STATE["typed"].strip().strip("'\""))
        if not path or not os.path.isfile(path):
            return _text("The dialog says: no such file %r. Type the exact full path "
                         "(clear it first with cmd+a then backspace, or Escape)."
                         % STATE["typed"], True)
        cdp.send("DOM.setFileInputFiles", {"files": [path],
                                           "backendNodeId": STATE["chooser"]})
        log({"event": "file_chosen", "path": path})
        STATE["chooser"], STATE["typed"] = None, ""
        time.sleep(0.4)
        return _text("ok — the dialog closed and %s was chosen." % os.path.basename(path))
    if name in ("escape", "esc"):
        STATE["chooser"], STATE["typed"] = None, ""
        return _text("ok — the file dialog was cancelled.")
    if name in ("cmd+a", "ctrl+a", "backspace", "delete"):
        if name in ("backspace", "delete") and not combo.lower().startswith("cmd"):
            STATE["typed"] = STATE["typed"][:-1] if name == "backspace" else STATE["typed"]
        else:
            STATE["typed"] = ""
        return _text("ok")
    return _text("ok (ignored by the file dialog)")


def tool_key(args):
    combo = (args.get("keys") or args.get("key") or args.get("text") or "").strip()
    if not combo:
        return _text('No key given. Pass keys, e.g. {"keys": "tab"}.', True)
    try:
        repeat = max(1, min(int(args.get("repeat", 1) or 1), 50))
    except (TypeError, ValueError):
        repeat = 1
    if STATE["chooser"]:
        out = None
        for _ in range(repeat):
            out = _chooser_key(combo)
            if not STATE["chooser"]:
                break
        return out
    try:
        for _ in range(repeat):
            for chord in combo.split():
                press(chord)
    except ValueError as e:
        return _text(str(e), True)
    return _text("ok" + after_action(0.3))


def tool_scroll(args):
    x = int(args.get("x", WIDTH // 2) or WIDTH // 2)
    y = int(args.get("y", HEIGHT // 2) or HEIGHT // 2)
    amount = max(1, min(int(args.get("amount", 3) or 3), 30))
    direction = args.get("direction", "down")
    dx = {"left": -1, "right": 1}.get(direction, 0) * amount * 100
    dy = {"up": -1, "down": 1}.get(direction, 0) * amount * 100
    mouse("mouseMoved", x, y)
    cdp.send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y,
                                          "deltaX": dx, "deltaY": dy})
    time.sleep(0.35)
    return _text("ok")


def tool_drag(args):
    try:
        x1, y1 = int(args["x1"]), int(args["y1"])
        x2, y2 = int(args["x2"]), int(args["y2"])
    except (KeyError, TypeError, ValueError):
        return _text("Pass x1, y1, x2, y2 as integers.", True)
    STATE["last_target"] = probe(x1, y1)
    mouse("mouseMoved", x1, y1)
    mouse("mousePressed", x1, y1, clickCount=1)
    for i in range(1, 13):
        x = x1 + (x2 - x1) * i / 12.0
        y = y1 + (y2 - y1) * i / 12.0
        mouse("mouseMoved", x, y, buttons=1)
        time.sleep(0.01)
    mouse("mouseReleased", x2, y2, clickCount=1)
    return _text("ok" + after_action(0.3))


# --------------------------------------------- AJAP's page tools (hybrid)

MATCH_JS = r"""
function __ajapMatch(p) {
  const norm = (t) => String(t || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const dial = /\s*\(?\+\d{1,4}\)?\s*$/;
  const opts = p.options || [];
  const byNorm = new Map(), byCompact = new Map();
  opts.forEach((o) => {
    const t = o.text || o.value || "";
    if (!byNorm.has(norm(t))) byNorm.set(norm(t), o);
    const c = norm(t).replace(/ /g, "");
    if (!byCompact.has(c)) byCompact.set(c, o);
  });
  opts.forEach((o) => { const b = norm((o.text || "").replace(dial, "")); if (!byNorm.has(b)) byNorm.set(b, o); });
  const lookup = (v) => byNorm.get(norm(v)) || byCompact.get(norm(v).replace(/ /g, ""));
  for (const pref of (p.priority || [])) { const h = lookup(pref); if (h) return h; }
  const target = norm(p.value);
  if (!target) return null;
  const hit = lookup(p.value);
  if (hit) return hit;
  const YES = ["yes", "y", "true", "1", "i am", "i do", "authorized"];
  const NO = ["no", "n", "false", "0", "i am not", "i do not", "not authorized"];
  for (const [canon, syn] of [["yes", YES], ["no", NO]]) {
    if (target === canon) for (const [k, o] of byNorm) if (syn.includes(k) || k.startsWith(canon + " ")) return o;
  }
  if (p.mode === "agent") {
    const hits = [...byNorm.entries()].filter(([k]) => k.includes(target)).map(([, o]) => o);
    const uniq = [...new Set(hits)];
    if (uniq.length === 1) return uniq[0];
  }
  return null;
}
"""


def _injected() -> str:
    """content.js with its bridge messaging stubbed and its page tools exposed."""
    src = open(CONTENT_JS).read()
    marker = "setTimeout(tick, 800);"
    at = src.rfind(marker)
    if at < 0:
        raise RuntimeError("content.js changed shape: no '%s'" % marker)
    src = src[:at] + "window.__ajapHarness = { readForm, fillOne };" + src[at + len(marker):]
    stub = ("const chrome = { runtime: { lastError: null, sendMessage(msg, cb) {"
            " let r = { ok: false };"
            " if (msg && msg.type === 'match') r = { ok: true, data: { option: __ajapMatch(msg.payload || {}) } };"
            " setTimeout(() => cb(r), 0); } } };")
    return "(function(){\n%s\n%s\n%s\n})();" % (MATCH_JS, stub, src)


_SOURCE = [None]


def ensure_page_tools():
    if cdp.evaluate("!!window.__ajapHarness"):
        return
    if _SOURCE[0] is None:
        _SOURCE[0] = _injected()
    cdp.evaluate(_SOURCE[0])
    if not cdp.evaluate("!!window.__ajapHarness"):
        raise RuntimeError("page tools failed to load")


def read_form_raw() -> dict:
    ensure_page_tools()
    return json.loads(cdp.evaluate("JSON.stringify(window.__ajapHarness.readForm())"))


def render_form(result: dict) -> str:
    """ajap.agent._render_form, verbatim in behaviour."""
    fields = result.get("fields") or []
    errors = result.get("errors") or []
    lines = []
    if errors:
        lines.append("VALIDATION ERRORS ON SCREEN:")
        lines += ["  - %s" % e for e in errors]
        lines.append("")
    lines.append("%d field(s):" % len(fields))
    for f in fields:
        star = "*" if f.get("required") else " "
        value = f.get("value")
        shown = " = %r" % value if value else " = (empty)"
        line = "  [%s]%s %s <%s>%s" % (f.get("idx"), star, f.get("label") or "(no label)",
                                       f.get("type"), shown)
        options = f.get("options") or []
        if options:
            line += "\n        options: " + " | ".join(str(o) for o in options[:25])
            if len(options) > 25:
                line += " ... (+%d more)" % (len(options) - 25)
        lines.append(line)
    return "\n".join(lines)


def tool_read_form(_args):
    try:
        return _text(render_form(read_form_raw()))
    except Exception as e:
        return _text("The page tools are unavailable (%s). Use screenshots." % e, True)


def _index_for_label(label: str):
    want = " ".join((label or "").split()).lower().rstrip("*: ")
    if not want:
        return None
    try:
        fields = read_form_raw().get("fields") or []
    except Exception:
        return None
    for exact in (True, False):
        for f in fields:
            got = " ".join((f.get("label") or "").split()).lower().rstrip("*: ")
            if got and ((got == want) if exact else (want in got or got in want)):
                return f.get("idx")
    return None


def tool_fill_field(args):
    index = args.get("index")
    if index is None:
        index = _index_for_label(args.get("label") or args.get("field") or "")
    if index is None:
        return _text("No such field. Pass index from ajap_read_form, or a label "
                     "exactly as ajap_read_form printed it.", True)
    try:
        ensure_page_tools()
        result = json.loads(cdp.evaluate(
            "window.__ajapHarness.fillOne(%d, %s).then(r => JSON.stringify(r))"
            % (int(index), json.dumps(str(args.get("value", "")))),
            await_promise=True, timeout=60))
    except Exception as e:
        return _text("fill_field unavailable (%s)." % e, True)
    if result.get("applied"):
        return _text("Filled. " + (result.get("detail") or ""))
    return _text("Could not fill that field. %s Call ajap_fill_field again with the "
                 "EXACT option text shown, or use the computer tools."
                 % (result.get("detail") or ""), True)


# ------------------------------------------------------------ outcomes

def tool_ask_user(args):
    log({"event": "ask_user", "question": args.get("question", "")})
    return _text("DEFERRED — the operator will answer this later. Leave this field "
                 "blank and continue with the rest of the form.")


def finish(status: str):
    def run(args):
        outcome = {"status": status,
                   "summary": args.get("summary") or args.get("reason") or "",
                   "confident": bool(args.get("confident")),
                   "blockers": args.get("blockers") or [],
                   "steps": STATE["steps"], "at": time.time()}
        if STATE["finished"] is None:
            STATE["finished"] = status
            with open(os.path.join(RUN_DIR, "outcome.json"), "w") as fh:
                json.dump(outcome, fh, indent=2)
        return _text("Recorded (%s). You are done with this application — reply with "
                     "a one-line summary and stop." % status)
    return run


TOOLS = [
    ("ajap_screenshot", "Take a screenshot of the browser tab (1440x900).",
     {"type": "object", "properties": {}}, tool_screenshot),
    ("ajap_click", "Click at a point on the screen, in screenshot coordinates. "
                   "clicks=2 double-clicks, 3 triple-clicks.",
     {"type": "object", "properties": {"x": {"type": "integer"}, "y": {"type": "integer"},
                                       "clicks": {"type": "integer"}},
      "required": ["x", "y"]}, tool_click),
    ("ajap_type", "Type text into whatever currently has keyboard focus.",
     {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
     tool_type),
    ("ajap_key", "Press a key or chord, e.g. 'enter', 'tab', 'shift+tab', 'escape', "
                 "'down', 'cmd+a', 'backspace'. On macOS use cmd, not ctrl, for "
                 "editing shortcuts. Set repeat to press it several times.",
     {"type": "object", "properties": {"keys": {"type": "string"},
                                       "repeat": {"type": "integer"}},
      "required": ["keys"]}, tool_key),
    ("ajap_scroll", "Scroll the page a few lines at a point.",
     {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
         "amount": {"type": "integer"}}}, tool_scroll),
    ("ajap_drag", "Press the mouse at (x1, y1), move it to (x2, y2) and release: "
                  "for sliders, drawing, drag handles.",
     {"type": "object", "properties": {"x1": {"type": "integer"}, "y1": {"type": "integer"},
                                       "x2": {"type": "integer"}, "y2": {"type": "integer"}},
      "required": ["x1", "y1", "x2", "y2"]}, tool_drag),
    ("ajap_read_form",
     "Read the application form as text: every field with its label, type, required "
     "flag, current value, dropdown options and any validation errors. Use this FIRST "
     "and to check for validation errors; it is cheaper and more reliable than a "
     "screenshot.", {"type": "object", "properties": {}}, tool_read_form),
    ("ajap_fill_field",
     "Set one field. Identify it by its index from ajap_read_form, or by its label. "
     "Handles text, dropdowns, searchable dropdowns, radios and checkboxes.",
     {"type": "object", "properties": {"index": {"type": "integer"},
                                       "label": {"type": "string"},
                                       "value": {"type": "string"}},
      "required": ["value"]}, tool_fill_field),
    ("ajap_ask_user",
     "Raise a question you cannot answer from the profile or resume. It is deferred to "
     "the operator; leave the field blank and carry on.",
     {"type": "object", "properties": {"question": {"type": "string"},
                                       "context": {"type": "string"}},
      "required": ["question"]}, tool_ask_user),
    ("ajap_mark_prepared",
     "Every page is filled and the final Submit button is on screen. Do NOT press "
     "Submit — AJAP submits after review. Set confident true only if every required "
     "field holds an answer taken directly from the profile, resume or remembered "
     "answers, with nothing guessed, deferred or blocked.",
     {"type": "object", "properties": {"summary": {"type": "string"},
                                       "confident": {"type": "boolean"}},
      "required": ["summary"]}, finish("prepared")),
    ("ajap_request_review",
     "Park this application for the operator: you filled what you could but something "
     "blocks completion (CAPTCHA, login wall, verification).",
     {"type": "object", "properties": {"summary": {"type": "string"},
                                       "blockers": {"type": "array",
                                                    "items": {"type": "object"}}},
      "required": ["summary"]}, finish("needs_review")),
    ("ajap_skip_application",
     "Abandon this application — wrong role, dead page, or not worth pursuing.",
     {"type": "object", "properties": {"reason": {"type": "string"}},
      "required": ["reason"]}, finish("skipped")),
]
if MODE == "vision":
    TOOLS = [t for t in TOOLS if t[0] not in ("ajap_read_form", "ajap_fill_field")]

HANDLERS = {n: fn for n, _d, _s, fn in TOOLS}
SCHEMAS = [{"name": n, "description": d, "inputSchema": s} for n, d, s, _f in TOOLS]
FINAL = {"ajap_mark_prepared", "ajap_request_review", "ajap_skip_application"}


def call(name: str, args: dict):
    handler = HANDLERS.get(name)
    if handler is None:
        return _text("unknown tool " + name, True)
    if STATE["finished"] and name not in FINAL:
        log({"tool": name, "refused": "after_finish"})
        return _text("This application is already recorded as %s. Stop now."
                     % STATE["finished"], True)
    if name not in FINAL:
        STATE["steps"] += 1
        if STATE["steps"] > MAX_STEPS:
            log({"tool": name, "refused": "step_limit", "step": STATE["steps"]})
            return _text("STEP LIMIT REACHED (%d tool calls). Take no more actions: "
                         "call ajap_mark_prepared or ajap_request_review now."
                         % MAX_STEPS, True)
    STATE["last_target"] = None
    start = time.time()
    try:
        content, is_error = handler(args)
    except Exception as e:
        content, is_error = [{"type": "text", "text": "tool error: %s" % e}], True
    text = " ".join(c.get("text", "") for c in content if c.get("type") == "text")
    shown = {k: (v[:200] if isinstance(v, str) else v) for k, v in (args or {}).items()}
    log({"tool": name, "args": shown, "step": STATE["steps"], "error": is_error,
         "result": text[:400], "dur": round(time.time() - start, 3),
         "target": STATE.get("last_target"),
         "shot": STATE["shots"] if name == "ajap_screenshot" else None})
    return content, is_error


# ------------------------------------------------------------ JSON-RPC

def _send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def serve():
    for line in sys.stdin:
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
                "protocolVersion": req.get("params", {}).get("protocolVersion")
                or PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ajap", "version": "1.0.0"}}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": rid, "result": {"tools": SCHEMAS}})
        elif method == "tools/call":
            params = req.get("params") or {}
            content, is_error = call(params.get("name"), params.get("arguments") or {})
            _send({"jsonrpc": "2.0", "id": rid,
                   "result": {"content": content, "isError": is_error}})
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif rid is not None:
            _send({"jsonrpc": "2.0", "id": rid,
                   "error": {"code": -32601, "message": "no method %s" % method}})


if __name__ == "__main__":
    serve()
