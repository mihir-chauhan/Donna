#!/usr/bin/env python3
"""Headless smoke test of AJAP hosted by Donna (donna/ajap_host.py), against
the local mock ATS (tests/mock_ats) — where submitting is harmless.

    PLAYWRIGHT_BROWSERS_PATH=<dir> .venv/bin/python scripts/smoke_donna_host.py
        [--chrome "/path/to/Google Chrome for Testing"] [--keep]

What it drives is the real stack the daemon runs: AjapHost -> ajap.crew.Crew
-> HostedController, a real Bridge on a free port, the real extension (a
copy) in a real Chrome for Testing — headless (--headless=new), on a
throwaway profile — and the mock ATS. It proves, by text-command:

  1. "apply to 1" (host.start(pid, limit=1)) fills a mock Greenhouse form in
     a background window and parks it for approval (manual submit mode);
  2. the run stops itself on the target and Donna is told (hub.event);
  3. an "A<n> approve" (Controller.approve, what replies.py does) is
     submitted by the review service — no run needed — and the mock ATS
     receives exactly one submission.

Isolation: AJAP_DATA_DIR / AJAP_ASSET_DIR / DONNA_DATA_DIR point into a temp
dir before anything is imported; the person is not person 1, so their
extension copy and its bridge_port.json live in that temp dir (the repo's
extension/ is never written); notifications are off (no Messages, no email,
no sound; imessage.send_* are replaced by a guard that fails the run if
called); the browser is never AppleScripted — tabs are opened and closed over
its DevTools port. Needs Chrome for Testing (`python -m playwright install
chromium`); your own Chrome is never touched.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))


def find_chrome(given: str = "") -> str:
    if given:
        return given
    base = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.expanduser(
        "~/Library/Caches/ms-playwright")
    hits = glob.glob(os.path.join(base, "chromium-*", "chrome-mac*",
                                  "Google Chrome for Testing.app", "Contents",
                                  "MacOS", "Google Chrome for Testing"))
    if not hits:
        raise SystemExit("no Chrome for Testing found: run `python -m "
                         "playwright install chromium` (set "
                         "PLAYWRIGHT_BROWSERS_PATH to keep it out of ~)")
    return sorted(hits)[-1]


class Headless:
    """One headless Chrome for Testing with the extension; tabs over CDP."""

    def __init__(self, binary: str, ext: str, profile: str, port: int):
        self.binary, self.ext, self.profile, self.port = (binary, ext,
                                                          profile, port)
        self.proc = None
        self.opened = []

    def _get(self, path, method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     method=method)
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read()

    def pages(self, needle=""):
        try:
            return [t for t in json.loads(self._get("/json/list"))
                    if t.get("type") == "page" and needle in t.get("url", "")]
        except (OSError, ValueError):
            return []

    def open(self, url, **kw):
        self.opened.append((url, kw))
        urls = [url] if isinstance(url, str) else list(url)
        if self.proc is None:
            self.proc = subprocess.Popen(
                [self.binary, "--headless=new", f"--user-data-dir={self.profile}",
                 f"--load-extension={self.ext}",
                 f"--disable-extensions-except={self.ext}",
                 f"--remote-debugging-port={self.port}", "--no-first-run",
                 "--no-default-browser-check", "--disable-gpu",
                 "--disable-background-timer-throttling",
                 "--disable-renderer-backgrounding",
                 "--disable-features=DisableLoadExtensionCommandLineSwitch",
                 *urls],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.time() + 30
            while time.time() < deadline and not self.pages():
                time.sleep(0.3)
        else:
            from urllib.parse import quote
            for u in urls:
                self._get("/json/new?" + quote(u, safe=""), method="PUT")
        time.sleep(float(kw.get("settle_secs") or 1.0))
        return True

    def close_matching(self, needle, app=None, cfg=None):
        n = 0
        for tab in self.pages(needle):
            try:
                self._get(f"/json/close/{tab['id']}")
                n += 1
            except OSError:
                pass
        return n

    def quit(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chrome", default="")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir")
    ap.add_argument("--timeout", type=float, default=240)
    args = ap.parse_args(argv)
    chrome = find_chrome(args.chrome)

    tmp = tempfile.mkdtemp(prefix="donna-host-smoke-")
    bridge_port, devtools_port = free_port(), free_port()
    from e2e_browser import isolate           # sets AJAP_* env; no ajap yet
    paths = isolate(tmp, bridge_port)
    os.environ["DONNA_DATA_DIR"] = os.path.join(tmp, "donna")
    os.environ["DONNA_WORKSPACE_ROOT"] = os.path.join(tmp, "ws")

    import logging
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s: %(message)s",
                        filename=os.path.join(tmp, "smoke.log"))
    from ajap import (browser, config, controller as controller_mod, imessage,
                      people, profile_file)
    from ajap.bridge import Bridge
    from tests.mock_ats import MockATS, forms
    from donna import ajap_host, kb as kbmod

    def refuse(*a, **k):
        raise AssertionError("the smoke test tried to send a Message")
    imessage.send_text = imessage.send_file = refuse

    person = people.Person(
        "smoke", name="Smoke Test", data_dir=os.path.join(tmp, "person"),
        bridge_port=bridge_port, browser_app="Google Chrome",
        chrome_profile="Profile 9", notify_channel="email",
        email_enabled=False)
    ext = person.extension_dir                       # inside tmp
    # The person's own copy of the extension (the bridge writes its port
    # file there); the app makes it when a person is added.
    shutil.copytree(paths["extension"], ext, dirs_exist_ok=True)
    shared = config.AppConfig()
    for key, value in dict(
            engine="autofill", submit_mode="manual", hold_tab_for_review=True,
            max_per_hour=0, max_per_day=0, auto_accounts=True,
            cover_letter_engine="off", use_local_ai=False,
            email_enabled=False, review_enabled=False, auto_poll=False,
            notify_on_ready=False, page_load_secs=3, autofill_wait_secs=20,
            enable_autofill_bridge=True, walk_pages=True, window_per_job=True,
            watch_mode=False, checkbox_mode="consent", never_submit=True,
            keep_awake=False, approval_warmup_count=0).items():
        if hasattr(shared, key):
            setattr(shared, key, value)
    household = people.Household([person], path=os.path.join(tmp, "p.json"),
                                  explicit=True, shared=shared)
    from e2e_browser import USER_ANSWERS
    with _closing(person.store()) as st:
        profile_file.apply_to_store(st, path=paths["profile_json"])
        # What they answered once before (Q&A memory), as in e2e_browser.
        for spec in forms.schema("gh"):
            if spec["name"] in USER_ANSWERS:
                st.qa_save(spec["label"], USER_ANSWERS[spec["name"]])

    head = Headless(chrome, ext, os.path.join(tmp, "chrome-profile"),
                    devtools_port)
    browser.app_exists = lambda app: True
    browser.open_window = lambda url, **kw: head.open(url, **kw)
    browser.open_url = lambda url, **kw: head.open(url, **kw)
    browser.close_windows_for = head.close_matching
    browser.focus_tab = lambda needle, app=None, cfg=None: bool(
        head.pages(needle))
    controller_mod.browser = browser

    class Hub:
        def __init__(self):
            self.kbs, self.events = {}, []

        def kb(self, pid):
            if pid not in self.kbs:
                self.kbs[pid] = kbmod.KnowledgeBase(pid)
            return self.kbs[pid]

        def event(self, pid, event, fallback):
            self.events.append((pid, fallback))

    hub = Hub()
    ats = MockATS().start()
    host = ajap_host.AjapHost(
        hub, household=household, review_page=False, discovery=False,
        bridge_factory=lambda cfg, p: Bridge.for_config(cfg,
                                                        db_path=p.db_path))
    results = []

    def check(name, ok, detail=""):
        results.append(bool(ok))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
              + (f": {detail}" if detail else ""))

    def status(lid):
        with _closing(person.store()) as st:
            return (st.get_listing(lid) or {}).get("status"), \
                st.application(lid) or {}

    try:
        host.start_services()
        check("bridge up on its own port", host.crew.bridge("smoke")
              is not None and host.crew.bridge("smoke").port == bridge_port)
        company, title, _ = forms.FLAVORS["gh"]
        url = ats.job_url("gh", 70001)
        lid = "smoke-gh-70001"
        with _closing(person.store()) as st:
            st.upsert_listing({"id": lid, "source": "e2e", "company": company,
                               "title": title, "url": url,
                               "season": "Summer 2027", "location": "Remote",
                               "job_type": "internship"}, "queued")
        line = host.start("smoke", limit=1)
        print("  ajap_start ->", line)
        check("started by text", line.startswith("Started (target 1"), line)
        deadline = time.time() + args.timeout
        while time.time() < deadline and status(lid)[0] in ("queued",
                                                             "applying"):
            time.sleep(1)
        st_, app = status(lid)
        check("filled and parked for approval", st_ == "awaiting_approval",
              f"{st_}; {len(app.get('answers') or [])} answers")
        check("background window", head.opened and
              head.opened[0][1].get("background") is True)
        end = time.time() + 20
        while time.time() < end and host.is_running("smoke"):
            time.sleep(0.5)
        check("run stopped itself on the target", not host.is_running("smoke"),
              host.status("smoke").splitlines()[0])
        end = time.time() + 10
        while time.time() < end and not hub.events:
            time.sleep(0.2)
        check("Donna told about it", hub.events, hub.events[:1])
        check("nothing submitted yet", ats.submissions(job=70001) == [])

        host.controller("smoke").approve(lid)       # "A<n> approve"
        deadline = time.time() + args.timeout
        while time.time() < deadline and status(lid)[0] != "applied":
            time.sleep(1)
        subs = ats.submissions(job=70001)
        check("approval submitted by the review service",
              status(lid)[0] == "applied", status(lid)[0])
        check("the employer got exactly one submission", len(subs) == 1,
              len(subs))
        check("repo extension untouched",
              not os.path.exists(os.path.join(ROOT, "extension",
                                              "bridge_port.json"))
              or json.load(open(os.path.join(ROOT, "extension",
                                             "bridge_port.json")))
              .get("port") != bridge_port)
    finally:
        host.shutdown()
        head.quit()
        ats.stop()
        for k in hub.kbs.values():
            k.close()
    ok = all(results)
    print(("PASS" if ok else "FAIL") + f" ({sum(results)}/{len(results)}); "
          f"log: {os.path.join(tmp, 'smoke.log')}")
    if ok and not args.keep:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok else 1


def _closing(x):
    from contextlib import closing
    return closing(x)


if __name__ == "__main__":
    sys.exit(main())
