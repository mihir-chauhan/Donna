"""AJAP's autofill bridge, with a DevTools tab where the extension would be.

The deterministic engine (ajap.deterministic.AutofillAgent) only ever talks to
its bridge: `run_command(name, payload)` goes to the extension's content
script, and the content script asks the bridge to `plan` the fill. Here the
very same extension/content.js is injected into a headless tab and both
directions are carried over DevTools, so the engine, the planner
(ajap.fieldmap) and the page code are the shipping ones — only the transport
differs. `submit` is refused outright: this bridge cannot send an application.
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import time

from ajap import bridge as ajap_bridge
from ajap import fieldmap

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
CONTENT_JS = os.path.join(REPO, "extension", "content.js")

_EXPORT = """
window.__ajapHarness = { dispatch: async (name, payload) => {
  payload = payload || {};
  if (name === "read_form") return readForm();
  if (name === "fill_field") return await fillOne(payload.index, payload.value);
  if (name === "page_state") return pageState();
  if (name === "page_text") return pageText();
  if (name === "click_control") return clickControl(payload.label, payload);
  if (name === "navigate") return navigateTo(payload);
  if (name === "go_back") return goBack(payload);
  if (name === "autofill_now") return await run();
  if (name === "fill_login") return fillLogin(payload);
  if (name === "attach_file") return await attachFile(payload);
  if (name === "scroll") return scrollPage(payload);
  return { error: "unknown command " + name };
} };
"""

_STUB = """
const chrome = { runtime: { id: "fillbench", lastError: null, sendMessage(msg, cb) {
  const id = ++window.__ajapSeq;
  window.__ajapWaiting[id] = cb;
  window.__ajapSend(JSON.stringify({ id, msg }));
} } };
"""

_PRELUDE = """
window.__ajapSeq = window.__ajapSeq || 0;
window.__ajapWaiting = window.__ajapWaiting || {};
window.__ajapReply = (id, r) => { const cb = window.__ajapWaiting[id];
  delete window.__ajapWaiting[id]; if (cb) cb(r); };
"""


def injected_source() -> str:
    src = open(CONTENT_JS, encoding="utf-8").read()
    marker = "setTimeout(tick, 800);"
    at = src.rfind(marker)
    if at < 0:
        raise RuntimeError("content.js changed shape: no %r" % marker)
    src = src[:at] + _EXPORT + src[at + len(marker):]
    return "%s\n(function(){\n%s\n%s\n})();" % (_PRELUDE, _STUB, src)


class CDPBridge:
    """What AutofillAgent needs of a bridge, over one DevTools tab."""

    def __init__(self, chrome, store, profile: dict, resume_path: str,
                 closest_match: bool = True, checkbox_mode: str = "consent"):
        self.store = store
        self.profile = dict(profile)
        self.priority = [p.strip() for p in
                         (profile.get("school_options_priority") or "").split(",")
                         if p.strip()]
        self.resume_path = resume_path
        self.closest_match = closest_match
        self.checkbox_mode = checkbox_mode
        self.hits = {"job": 1, "plan": 0, "report": 0, "command": 0, "file": 0,
                     "match": 0}
        self.commands = []          # (name, seconds)
        self.unknown = []
        self._source = injected_source()
        self.cdp = chrome.connect(self._on_binding)
        self.cdp.send("Runtime.addBinding", {"name": "__ajapSend"})

    # ----------------------------------------------------- page -> "bridge"

    def _on_binding(self, name, payload):
        if name != "__ajapSend":
            return
        try:
            data = json.loads(payload)
            reply = self._answer(data.get("msg") or {})
        except Exception as e:
            data, reply = {"id": 0}, {"ok": False, "error": str(e)}
        try:
            self.cdp.evaluate("window.__ajapReply(%d, %s)"
                              % (int(data.get("id") or 0), json.dumps(reply)))
        except Exception:
            pass

    def _answer(self, msg: dict) -> dict:
        kind, data = msg.get("type"), msg.get("payload") or {}
        if kind == "plan":
            self.hits["plan"] += 1
            fields = data.get("fields") or []
            result = fieldmap.plan(fields, self.profile, school_priority=self.priority,
                                   resume_path=self.resume_path,
                                   closest_match=self.closest_match,
                                   checkbox_mode=self.checkbox_mode)
            result = ajap_bridge.enrich_plan(fields, result, qa_lookup=None)
            result["resume_url"] = "/file/resume" if self.resume_path else ""
            return {"ok": True, "data": result}
        if kind == "match":
            self.hits["match"] += 1
            option = fieldmap.match_option(
                data.get("value") or "", data.get("options") or [],
                data.get("priority") or [],
                allow_unique_substring=(data.get("mode") == "agent"))
            return {"ok": True, "data": {"option": option}}
        if kind == "file":
            self.hits["file"] += 1
            if data.get("kind") != "resume" or not self.resume_path:
                return {"ok": False}
            with open(self.resume_path, "rb") as fh:
                raw = fh.read()
            return {"ok": True, "data": {
                "data": base64.b64encode(raw).decode(),
                "name": os.path.basename(self.resume_path),
                "type": mimetypes.guess_type(self.resume_path)[0]
                or "application/octet-stream"}}
        if kind == "report":
            self.hits["report"] += 1
            return {"ok": True}
        self.unknown.append(kind)
        return {"ok": False}

    # ----------------------------------------------------- engine -> page

    def _ensure(self) -> bool:
        try:
            if self.cdp.evaluate("document.readyState") == "loading":
                return False
            if not self.cdp.evaluate("!!window.__ajapHarness"):
                self.cdp.evaluate(self._source)
            return bool(self.cdp.evaluate("!!window.__ajapHarness"))
        except Exception:
            return False

    def run_command(self, name, payload=None, timeout: float = 30.0):
        if name == "submit":
            return {"clicked": None, "error": "the benchmark never submits"}
        if name in ("screenshot", "marks", "unmark", "click_mark", "type_mark"):
            return None             # no pilot here: nothing looks at the screen
        started = time.time()
        self.hits["command"] += 1
        try:
            if not self._ensure():
                return None
            raw = self.cdp.evaluate(
                "window.__ajapHarness.dispatch(%s, %s).then(r => JSON.stringify(r === undefined ? null : r))"
                % (json.dumps(name), json.dumps(payload or {})),
                await_promise=True, timeout=timeout)
            return json.loads(raw) if raw else None
        except Exception:
            return None             # the page navigated under the command
        finally:
            self.commands.append((name, round(time.time() - started, 3)))

    def wait_for_report(self, timeout):
        time.sleep(timeout)         # no page-load report here: wait it out
        return None

    def set_job(self, *a, **kw):
        pass

    def clear_job(self):
        pass
