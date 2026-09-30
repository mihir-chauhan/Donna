#!/usr/bin/env python3
"""Dry-run the autofill walk against a REAL posting, in a throwaway headless
Chromium, and print what it found. Nothing is ever submitted.

    .venv/bin/python scripts/live_walk.py URL [URL ...] [--person me]
                                          [--ai] [--shots DIR] [--accounts]
                                          [--chrome] [--no-pilot] [--hidden]
                                          [--after "click_control:Create Account"]
                                          [--saved-accounts] [--block-writes REGEX]

--chrome runs full Chromium in its new headless mode with an ordinary user
agent instead of Playwright's headless shell, which bot walls (DataDome on
SmartRecruiters) turn away more readily. --after runs bridge commands on the tab the walk
ended on (NAME or NAME:LABEL), e.g. to press a sign-up button with the fields
left empty and read the page's errors, without creating anything. The walk's
trail (every step, and the pilot's choices) is printed with the result.

--hidden makes every page behave as a HIDDEN tab does (no animation frames, no
intersection/resize callbacks, document.hidden true): how the job's tab really
runs, in a window behind yours or on a Mac with its lid shut. Headless Chromium
keeps tabs "visible", so tests/fixtures/hidden_tab/ emulates it; the
extension's awake_main.js is what has to get the page drawn anyway.

Why: the mock ATS proves the rules; only a real site proves the walk gets
from a posting to its form (an Apply / Register interest button, a redirect
to another domain, a new tab, an ATS iframe) and reads every field there.

Safety. The walk engine has no submit (flow.py), the extension's never-submit
guard is armed, and this script never calls authorize_submit. The browser is
Playwright's headless Chromium on a temp profile with a copy of extension/ —
never the person's own Chrome — and it is closed at the end. The person's
database is only READ (their profile and resume path) and copied into a temp
store; nothing is written back. Accounts are off unless --accounts: a password
made up here would live only in the temp store. --saved-accounts (with
--accounts) copies the person's saved site accounts into the temp store, so
an account a dry run creates gets the password the real queue already holds
and can sign in with later; the statuses this run reached are printed (never
a password) and nothing is written back. --block-writes REGEX aborts every
non-GET request to a matching URL and prints it with the password blanked: a
sign-up can be filled and pressed for real with nothing reaching the site.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


BLOCK_WRITES_JS = """(() => {
  const re = new RegExp(%s);
  const log = (window.__ajapBlocked = window.__ajapBlocked || []);
  const hit = (method, url) => (method || 'GET').toUpperCase() !== 'GET' &&
    re.test(String(url)) && !/^https?:\\/\\/(127\\.0\\.0\\.1|localhost)/.test(String(url));
  const note = (method, url, body) => log.push(
    {method, url: String(url).slice(0, 200), body: String(body || '').slice(0, 4000)});
  const realFetch = window.fetch;
  window.fetch = function (input, init) {
    const url = (input && input.url) || input, method = (init && init.method) ||
      (input && input.method) || 'GET';
    if (hit(method, new URL(url, location.href).href)) {
      note(method, new URL(url, location.href).href, init && init.body);
      return Promise.reject(new TypeError('blocked by the dry run'));
    }
    return realFetch.apply(this, arguments);
  };
  const open = XMLHttpRequest.prototype.open, send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__ajap = [method, new URL(url, location.href).href];
    return open.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function (body) {
    if (this.__ajap && hit(this.__ajap[0], this.__ajap[1])) {
      note(this.__ajap[0], this.__ajap[1], body);
      this.abort();
      return;
    }
    return send.apply(this, arguments);
  };
  document.addEventListener('submit', (e) => {
    const f = e.target;
    if (f && hit(f.method, f.action || location.href)) {
      note(f.method, f.action || location.href, '(form post)');
      e.preventDefault(); e.stopImmediatePropagation();
    }
  }, true);
})();"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def hide_tabs(ext: str) -> None:
    """Add the hidden-tab emulation to this (temp) copy of the extension:
    ahead of awake_main.js in the page, ahead of content.js in its world."""
    fixtures = os.path.join(ROOT, "tests", "fixtures", "hidden_tab")
    for name in ("hidden_emul_main.js", "hidden_emul_isolated.js"):
        shutil.copy(os.path.join(fixtures, name), os.path.join(ext, name))
    path = os.path.join(ext, "manifest.json")
    with open(path) as fh:
        manifest = json.load(fh)
    for entry in manifest["content_scripts"]:
        if "awake_main.js" in entry["js"]:
            entry["js"].insert(0, "hidden_emul_main.js")
        if "content.js" in entry["js"]:
            entry["js"].insert(0, "hidden_emul_isolated.js")
    with open(path, "w") as fh:
        json.dump(manifest, fh, indent=2)


def _prod() -> str:
    """The main checkout (prod) of this repo; this one when it is."""
    from donna.settings import prod_repo
    return prod_repo()


def person_db(person: str, base: str = "") -> str:
    base = base or os.path.join(ROOT, "data")
    if not os.path.exists(os.path.join(base, "ajap.db")):
        base = os.path.join(_prod(), "data")            # a worktree: use prod's
    if person in ("", "me"):
        return os.path.join(base, "ajap.db")
    return os.path.join(base, "people", person, "ajap.db")


def blocked_writes(ctx, store, secrets) -> list:
    """What --block-writes refused, passwords blanked."""
    from urllib.parse import quote
    hide = [s for s in secrets + [c["password"] for c in
                                  store.all_credentials(with_passwords=True)] if s]
    out = []
    for pg in ctx.pages:
        try:
            rows = pg.evaluate("() => window.__ajapBlocked || []")
        except Exception:
            continue
        for row in rows:
            body = row.get("body") or ""
            for secret in hide:
                body = body.replace(secret, "***").replace(quote(secret, safe=""), "***")
            out.append(dict(row, body=body[:300]))      # cut after blanking
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("urls", nargs="+")
    ap.add_argument("--person", default="me")
    ap.add_argument("--ai", action="store_true", help="let Claude answer leftovers")
    ap.add_argument("--accounts", action="store_true")
    ap.add_argument("--shots", default="")
    ap.add_argument("--pages", type=int, default=8)
    ap.add_argument("--headful", action="store_true")
    ap.add_argument("--chrome", action="store_true")
    ap.add_argument("--no-pilot", action="store_true")
    ap.add_argument("--hidden", action="store_true",
                    help="behave as a hidden tab (a window behind yours, lid shut)")
    ap.add_argument("--after", action="append", default=[])
    ap.add_argument("--title", default="", help="the job, for the navigator/pilot")
    ap.add_argument("--company", default="")
    ap.add_argument("--data", default="", help="data folder to read (only "
                    "read): default this checkout's, else the prod checkout's data/")
    ap.add_argument("--saved-accounts", action="store_true")
    ap.add_argument("--block-writes", default="",
                    help="regex of URLs whose non-GET requests are aborted")
    ap.add_argument("--auth-secs", type=int, default=25)
    args = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="ajap-live-")
    port = free_port()
    data, asset, ext = (os.path.join(tmp, d) for d in ("data", "asset", "extension"))
    os.makedirs(data), os.makedirs(asset)
    os.environ["AJAP_DATA_DIR"] = data
    os.environ["AJAP_ASSET_DIR"] = asset
    shutil.copytree(os.path.join(ROOT, "extension"), ext,
                    ignore=shutil.ignore_patterns("bridge_port.json"))
    with open(os.path.join(ext, "bridge_port.json"), "w") as fh:
        json.dump({"port": port}, fh)
    if args.hidden:
        hide_tabs(ext)

    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    from ajap import bridge as bridge_mod, config
    from ajap.db import Store
    from ajap.deterministic import AutofillAgent

    src = sqlite3.connect(f"file:{person_db(args.person, args.data)}?mode=ro",
                          uri=True)
    profile = dict(src.execute("SELECT key, value FROM profile").fetchall())
    docs = src.execute("SELECT kind, label, path FROM docs").fetchall()
    saved = src.execute("SELECT site, email, password, status, login_url "
                        "FROM credentials").fetchall() \
        if args.saved_accounts else []
    src.close()
    store = Store()
    store.profile_set_many(profile)
    for kind, label, path in docs:
        if path and not os.path.isabs(path):
            path = os.path.join(_prod(), path)
        store.add_doc(kind, label, path)

    secrets = []
    for site, email, password, status, login_url in saved:
        store.get_or_create_credentials(site, email)
        store.update_credentials(site, email=email, password=password,
                                 status=status or "", login_url=login_url or "")
        secrets.append(password)

    cfg = config.AppConfig()
    for key, value in dict(engine="autofill", use_local_ai=args.ai,
                           cover_letter_engine="off", auto_accounts=args.accounts,
                           walk_pages=True, never_submit=True, page_load_secs=4,
                           autofill_wait_secs=20, use_pilot=not args.no_pilot,
                           auth_result_secs=args.auth_secs,
                           max_pages_per_application=args.pages).items():
        setattr(cfg, key, value)

    bridge = bridge_mod.Bridge(port=port)
    bridge_mod.PORT_FILE = os.path.join(ext, "bridge_port.json")
    assert bridge.start(), bridge.bind_error

    from playwright.sync_api import sync_playwright
    results = []
    with sync_playwright() as p:
        extra = {}
        launch_args = [f"--disable-extensions-except={ext}", f"--load-extension={ext}"]
        if args.chrome:
            # Full Chromium in its new headless mode (no window), not the
            # headless shell; branded Chrome ignores --load-extension.
            launch_args += ["--headless=new",
                            "--disable-blink-features=AutomationControlled"]
            extra["user_agent"] = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/140.0.0.0 Safari/537.36")
        ctx = p.chromium.launch_persistent_context(
            os.path.join(tmp, "profile"), channel="chromium",
            headless=not args.headful and not args.chrome,
            args=launch_args, viewport={"width": 1280, "height": 900}, **extra)
        blocked = []
        if args.block_writes:
            # In the page rather than on the wire: routing every request
            # through Playwright stalls a heavy single-page app (Workday)
            # past the walk's patience. fetch, XHR and form posts to a
            # matching URL are refused where the page makes them.
            ctx.add_init_script(BLOCK_WRITES_JS % json.dumps(args.block_writes))
        try:
            for n, url in enumerate(args.urls, 1):
                listing = {"id": f"live:{n}", "url": url, "company": args.company,
                           "title": args.title}
                docs_map = {d["kind"]: d["path"] for d in store.docs()}
                bridge.set_job(url, store.profile_all(),
                               resume_path=docs_map.get("resume", ""),
                               never_submit=True, checkbox_mode="consent")
                page = ctx.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                started = time.time()
                agent = AutofillAgent(store, cfg, bridge)
                result = agent.apply(listing)
                took = time.time() - started
                shot = ""
                if args.shots:
                    os.makedirs(args.shots, exist_ok=True)
                    live = [pg for pg in ctx.pages if not pg.is_closed()]
                    for i, pg in enumerate(live):
                        shot = os.path.join(args.shots, f"walk{n}-tab{i}.png")
                        try:
                            pg.screenshot(path=shot, full_page=True)
                        except Exception:
                            pass
                after = []
                for spec in args.after:
                    name, _, label = spec.partition(":")
                    payload = {"label": label} if label else {}
                    out = bridge.run_command(name, payload, timeout=30.0)
                    time.sleep(3)
                    after.append({"cmd": spec, "result": out})
                    if name.startswith("click"):
                        after.append({"cmd": "page_state (after)",
                                      "result": bridge.run_command(
                                          "page_state", {}, timeout=15.0)})
                tabs = [pg.url for pg in ctx.pages if not pg.is_closed()]
                items = store.review_items(listing["id"])
                from ajap import trail
                steps = [f"{st['n']}. {st['action']}"
                         + (f" — {st['why']}" if st.get("why") else "")
                         for st in trail.load(listing["id"])]
                results.append({"url": url, "status": result.status,
                                "reason": result.reason, "secs": round(took),
                                "at_submit": result.at_submit, "tabs": tabs,
                                "answers": [(a["label"], str(a["value"])[:60],
                                             a["source"]) for a in result.answers],
                                "review": [(i["kind"], i["question"][:90])
                                           for i in items],
                                "trail": steps, "after": after,
                                "accounts": [(c["site"], c["status"]) for c in
                                             store.all_credentials()],
                                "blocked_writes": blocked_writes(
                                    ctx, store, secrets) if args.block_writes else [],
                                "screenshots": sum(1 for st in trail.load(listing["id"])
                                                   if st.get("shot_path"))})
                bridge.clear_job()
                for pg in list(ctx.pages):
                    try:
                        pg.close()
                    except Exception:
                        pass
        finally:
            ctx.close()
            bridge.stop()
            # The temp store may hold saved passwords (--saved-accounts).
            shutil.rmtree(tmp, ignore_errors=True)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
