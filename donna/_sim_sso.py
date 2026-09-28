"""A local stand-in for university SSO + Duo + Brightspace, for the closed-loop
simulator (and a real headless-browser check of signin.BrowserDriver).

    srv = MockSSO(user="samp", password="hunter2!", code="482913").start()
    srv.base            http://127.0.0.1:<port>
    srv.services()      a SERVICES-shaped dict pointing "brightspace" here

Pages: /d2l/home (needs the session cookie, else -> /idp/login), the login
form, a Duo-style "we texted you a verification code / enter a passcode" page
(wrong code -> "Incorrect passcode"), and "Is this your device?" (trust).
Only ever binds 127.0.0.1.
"""
from __future__ import annotations

import html
import http.server
import threading
import urllib.parse

PAGE = """<!doctype html><html><head><title>{title}</title></head><body>
<main style="font-family: sans-serif; max-width: 420px; margin: 40px auto">
{body}</main></body></html>"""


class MockSSO:
    def __init__(self, user="samp", password="hunter2!", code="482913"):
        self.user, self.password, self.code = user, password, code
        self.events = []            # ("login", ok) / ("code", ok) / ("trust",)
        self.sessions = set()
        self._srv = None

    # ------------------------------------------------------------ server
    def start(self) -> "MockSSO":
        mock = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body="", headers=None):
                data = body.encode()
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                if body:
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _page(self, title, body):
                self._send(200, PAGE.format(title=title, body=body))

            def _redirect(self, to, cookie=None):
                h = {"Location": to}
                if cookie:
                    h["Set-Cookie"] = cookie
                self._send(302, "", h)

            def _cookie(self):
                c = self.headers.get("Cookie") or ""
                for part in c.split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "d2lSession":
                        return v
                return ""

            def _form(self):
                n = int(self.headers.get("Content-Length") or 0)
                q = urllib.parse.parse_qs(self.rfile.read(n).decode())
                return {k: v[0] for k, v in q.items()}

            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                if path.startswith("/d2l/"):
                    if self._cookie() in mock.sessions:
                        return self._page("Homepage - University Brightspace",
                                          "<h1>Brightspace</h1><p>My Courses"
                                          "</p>")
                    return self._redirect("/idp/login")
                if path == "/idp/login":
                    return self._page("University Login", mock.login_form())
                if path == "/duo":
                    return self._page("Duo Security", mock.code_form())
                if path == "/duo/trust":
                    return self._page("Duo Security", mock.trust_form())
                return self._send(404, "not found")

            def do_POST(self):
                path = urllib.parse.urlparse(self.path).path
                f = self._form()
                if path == "/idp/login":
                    ok = (f.get("username"), f.get("password")) == \
                        (mock.user, mock.password)
                    mock.events.append(("login", ok))
                    if ok:
                        return self._redirect("/duo")
                    return self._page("University Login", mock.login_form(
                        "Incorrect username or password."))
                if path == "/duo":
                    ok = (f.get("passcode") or "").strip() == mock.code
                    mock.events.append(("code", ok))
                    if ok:
                        return self._redirect("/duo/trust")
                    return self._page("Duo Security", mock.code_form(
                        "Incorrect passcode. Try again."))
                if path == "/duo/trust":
                    mock.events.append(("trust", f.get("trust") == "yes"))
                    sid = f"s{len(mock.sessions) + 1}"
                    mock.sessions.add(sid)
                    return self._redirect("/d2l/home",
                                          f"d2lSession={sid}; Path=/")
                return self._send(404, "not found")

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self._srv.serve_forever, daemon=True,
                         name="mock-sso").start()
        return self

    def stop(self) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_port}"

    def services(self) -> dict:
        base = self.base
        return {"brightspace": {
            "url": base + "/d2l/home",
            "ok": lambda u: u.startswith(base + "/d2l/")}}

    # ------------------------------------------------------------ pages
    @staticmethod
    def login_form(error: str = "") -> str:
        err = f'<p role="alert" style="color:#b00">{html.escape(error)}</p>' \
            if error else ""
        return f"""<h1>University Login</h1>{err}
<form method="post" action="/idp/login">
  <label for="username">Career account alias</label>
  <input id="username" name="username" type="text" autocomplete="username">
  <label for="password">Password</label>
  <input id="password" name="password" type="password">
  <button type="submit">Log In</button>
</form>"""

    @staticmethod
    def code_form(error: str = "") -> str:
        err = f'<p role="alert" style="color:#b00">{html.escape(error)}</p>' \
            if error else ""
        return f"""<h1>Verify it's you</h1>
<p>We texted a verification code to your phone ending in 12.</p>{err}
<form method="post" action="/duo">
  <label for="passcode">Enter a passcode</label>
  <input id="passcode" name="passcode" type="text" autocomplete="one-time-code">
  <button type="submit">Verify</button>
</form>"""

    @staticmethod
    def trust_form() -> str:
        return """<h1>Is this your device?</h1>
<p>Trust this browser to skip verification next time.</p>
<form method="post" action="/duo/trust"><input type="hidden" name="trust" value="yes">
  <button type="submit">Yes, this is my device</button></form>
<form method="post" action="/duo/trust"><input type="hidden" name="trust" value="no">
  <button type="submit">No, other people use this device</button></form>"""
