"""One headless Chrome and one DevTools connection, both owned by the benchmark.

Headless only, its own --user-data-dir, its own port; started and stopped here
and nowhere else. Nothing in this file can reach a browser it did not start.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
WIDTH, HEIGHT = 1440, 900


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class CDP:
    """A DevTools session with a reader thread. `on_binding(name, payload)` is
    called (on its own thread) for every Runtime.bindingCalled."""

    def __init__(self, url: str, on_binding=None):
        import websocket            # websocket-client: the bench venv only
        self.ws = websocket.create_connection(url, timeout=120, suppress_origin=True)
        self.next_id = 0
        self.lock = threading.Lock()
        self.cond = threading.Condition()
        self.replies = {}
        self.on_binding = on_binding
        self.calls = 0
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
            if "id" in msg:
                with self.cond:
                    self.replies[msg["id"]] = msg
                    self.cond.notify_all()
            elif msg.get("method") == "Runtime.bindingCalled" and self.on_binding:
                p = msg.get("params") or {}
                threading.Thread(target=self.on_binding,
                                 args=(p.get("name"), p.get("payload")),
                                 daemon=True).start()

    def send(self, method: str, params: dict = None, timeout: float = 30.0) -> dict:
        with self.lock:
            self.next_id += 1
            mid = self.next_id
            self.calls += 1
            self.ws.send(json.dumps({"id": mid, "method": method,
                                     "params": params or {}}))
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

    def evaluate(self, expr: str, await_promise=False, timeout=30.0):
        res = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                             "awaitPromise": await_promise}, timeout)
        if res.get("exceptionDetails"):
            raise RuntimeError(str(res["exceptionDetails"].get("exception", {})
                                   .get("description") or res["exceptionDetails"])[:300])
        return res.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


class Chrome:
    """A headless Chrome for one run. `who` goes into the User-Agent so the
    mock ATS keeps this run's drafts and submissions apart."""

    def __init__(self, who: str):
        self.port = free_port()
        self.profile = tempfile.mkdtemp(prefix="fillbench-chrome-")
        ua = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 AJAPE2E/" + who)
        self.proc = subprocess.Popen(
            [CHROME, "--headless=new", "--remote-debugging-port=%d" % self.port,
             "--user-data-dir=" + self.profile, "--window-size=%d,%d" % (WIDTH, HEIGHT),
             "--force-device-scale-factor=1", "--no-first-run",
             "--no-default-browser-check", "--disable-extensions", "--disable-sync",
             "--disable-background-networking", "--disable-component-update",
             "--password-store=basic", "--use-mock-keychain",
             "--user-agent=" + ua, "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        self.ws_url = None
        for _ in range(100):
            try:
                pages = json.loads(urllib.request.urlopen(
                    "http://127.0.0.1:%d/json/list" % self.port, timeout=2).read())
                pages = [p for p in pages if p.get("type") == "page"]
                if pages:
                    self.ws_url = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.1)
        if not self.ws_url:
            self.stop()
            raise RuntimeError("headless Chrome did not start")

    def connect(self, on_binding=None) -> CDP:
        cdp = CDP(self.ws_url, on_binding)
        for method, params in (
                ("Page.enable", {}), ("Runtime.enable", {}),
                ("Emulation.setDeviceMetricsOverride",
                 {"width": WIDTH, "height": HEIGHT, "deviceScaleFactor": 1,
                  "mobile": False}),
                ("Emulation.setFocusEmulationEnabled", {"enabled": True})):
            cdp.send(method, params)
        return cdp

    def stop(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(5)
            except Exception:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        shutil.rmtree(self.profile, ignore_errors=True)


def navigate(cdp: CDP, url: str, timeout: float = 20.0):
    cdp.send("Page.navigate", {"url": url})
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if cdp.evaluate("document.readyState") == "complete":
                return
        except Exception:
            pass
        time.sleep(0.05)
    raise TimeoutError("page did not load: " + url)


READBACK_JS = r"""
(() => {
  const form = document.querySelector('#application');
  const out = {};
  if (form) for (const el of form.elements) {
    if (!el.name || ['submit', 'button', 'reset'].includes(el.type)) continue;
    if (el.type === 'checkbox') { (out[el.name] = out[el.name] || []); if (el.checked) out[el.name].push(el.value); }
    else if (el.type === 'radio') { if (el.checked) out[el.name] = el.value; else if (!(el.name in out)) out[el.name] = ''; }
    else if (el.type === 'file') { const f = el.files && el.files[0]; out[el.name] = f ? {filename: f.name, size: f.size} : null; }
    else out[el.name] = el.value;
  }
  const step = document.querySelector('.wd-step:not([hidden])');
  const visibleSubmit = [...document.querySelectorAll('button')].some(b =>
      /^\s*submit/i.test(b.innerText || '') && b.offsetParent !== null &&
      b.getBoundingClientRect().height > 0);
  return JSON.stringify({values: out, url: location.href,
    wd_step: step ? Number(step.dataset.step) : null, submit_visible: visibleSubmit,
    confirmation: /thank you for applying|application received/i.test(document.body.innerText)});
})()
"""
