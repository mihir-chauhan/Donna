#!/usr/bin/env python3
"""Real end-to-end run against a LOCAL test form — the honest full-stack check.

This is the only test that exercises the actual mouse/keyboard path plus the
real model. It serves a local application form, opens it in Chrome, runs the
real ApplicationAgent against it, and verifies the server actually received a
submission with the expected fields. No real employer is touched.

  python3 scripts/run_local_form.py

Requires: a display, `pip install openai pyautogui mss pillow`, and an
OPENAI_API_KEY (the GPT-6 Astra computer-use engine). On macOS grant your
terminal Accessibility + Screen Recording in System Settings first.

Kill switch: slam the mouse into a screen corner (pyautogui FAILSAFE).
"""
from __future__ import annotations

import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FORM = os.path.join(os.path.dirname(__file__), "..", "tests", "fixtures",
                    "test_form.html")
RECEIVED: dict = {}
REF = "LOCAL-73218"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def do_GET(self):
        with open(FORM, "rb") as f:
            body = f.read()
        self._send(200, body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        data = parse_qs(self.rfile.read(length).decode())
        RECEIVED.update({k: v[0] for k, v in data.items()})
        page = (f"<!doctype html><body style='font-family:system-ui;"
                f"max-width:640px;margin:60px auto'>"
                f"<h1>Application received</h1>"
                f"<p>Thank you, {RECEIVED.get('full_name','applicant')}. "
                f"Your application to Acme Robotics has been submitted.</p>"
                f"<p><b>Confirmation number: {REF}</b></p></body>").encode()
        self._send(200, page)

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    try:
        import openai  # noqa
        from ajap.executor import PyAutoGuiExecutor
        from ajap.screen import Screen
    except Exception as e:
        print(f"Missing dependency for a real run: {e}")
        print("Install: pip install openai pyautogui mss pillow")
        sys.exit(2)
    if not os.environ.get("OPENAI_API_KEY"):
        print("No credentials. Set OPENAI_API_KEY for the GPT-6 Astra engine.")
        sys.exit(2)

    from ajap import browser, config
    from ajap.agent import ApplicationAgent
    from ajap.db import Store

    server = HTTPServer(("127.0.0.1", 8731), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:8731/"
    print(f"Serving test form at {url}")

    # Isolated store seeded with a profile so the agent has real answers.
    os.environ.setdefault("AJAP_DATA_DIR", "/tmp/ajap_local_form")
    store = Store()
    for k, v in {
        "full_name": "Jordan Lee", "email": "jordan.lee@example.com",
        "phone": "555-0100", "school": "State University",
        "grad_date": "May 2027", "work_authorization": "Yes",
        "needs_sponsorship": "No",
    }.items():
        store.profile_set(k, v)
    store.qa_save("Why do you want to work at Acme Robotics?",
                  "I'm excited to work on real-world robotics systems and "
                  "contribute to Acme's autonomy stack as an intern.")

    listing = {"company": "Acme Robotics", "title": "Software Engineer Intern",
               "url": url}

    print("Opening Chrome and starting the agent in 4 seconds — "
          "switch to the Chrome window. Slam mouse to a corner to abort.")
    browser.open_url(url, settle_secs=4)

    agent = ApplicationAgent(openai.OpenAI(),
                             PyAutoGuiExecutor(Screen()), store,
                             config.AppConfig.load())
    result = agent.apply(listing)

    time.sleep(1)
    print("\n" + "=" * 60)
    print("Agent result:", result)
    print("Server received fields:", list(RECEIVED.keys()) or "NONE")
    ok = (result.status == "applied"
          and RECEIVED.get("full_name") == "Jordan Lee"
          and "@" in RECEIVED.get("email", "")
          and RECEIVED.get("work_auth") == "Yes"
          and len(RECEIVED.get("why", "")) > 10)
    print("VERDICT:", "PASS — real submission received and correct" if ok
          else "FAIL — see fields above")
    print("=" * 60)
    server.shutdown()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
