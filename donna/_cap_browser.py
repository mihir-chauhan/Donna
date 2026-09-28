"""Persistent per-person browser profiles (Playwright + installed Google Chrome).

    data/donna/<person>/browser/<service>/     Chrome user-data-dir

Headless by default. The ONLY visible browser is the one the user starts
explicitly with `python -m donna login <service> --person <id>` to sign
in (university SSO / Duo). Cookies persist in the profile; afterwards everything
runs headless. Each profile is guarded by a lock so two calls never open the
same user-data-dir at once. Work runs in sync Playwright inside a worker
thread (asyncio.to_thread), so it is safe to call from any event loop.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager

def brightspace_url() -> str:
    """The school's Brightspace (D2L) base URL, e.g.
    https://school.brightspace.com: env DONNA_BRIGHTSPACE_URL, else
    settings.brightspace_url ("" when not set up)."""
    url = os.environ.get("DONNA_BRIGHTSPACE_URL") or ""
    if not url:
        try:
            from . import settings
            url = settings.Settings.load().brightspace_url or ""
        except Exception:
            url = ""
    return url.strip().rstrip("/")


def sso_user(person_id: str) -> str:
    """This person's school SSO username: env DONNA_SSO_USER, else
    settings.sso_users[person_id] ("" when not set up)."""
    user = os.environ.get("DONNA_SSO_USER") or ""
    if not user:
        try:
            from . import settings
            user = (settings.Settings.load().sso_users or {}).get(person_id, "")
        except Exception:
            user = ""
    return str(user or "").strip()


def _bs_ok(u: str) -> bool:
    base = brightspace_url()
    return bool(base) and u.startswith(base + "/d2l/") and "/login" not in u


class _Brightspace(dict):
    """SERVICES["brightspace"]: the URL is read from the settings on use."""

    def __getitem__(self, k):
        if k == "url":
            return (brightspace_url() or "https://brightspace.invalid") + \
                "/d2l/home"
        return super().__getitem__(k)

    def get(self, k, default=None):
        return self[k] if k == "url" or k in self else default


SERVICES = {
    "outlook": {"url": "https://outlook.office.com/mail/",
                "ok": lambda u: u.startswith("https://outlook.office.com/mail") or
                u.startswith("https://outlook.office365.com/mail")},
    "brightspace": _Brightspace(ok=_bs_ok),
    "google": {"url": "https://calendar.google.com/calendar/r",
               "ok": lambda u: u.startswith("https://calendar.google.com/calendar/")},
}

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class NeedsLogin(RuntimeError):
    def __init__(self, service: str, person_id: str):
        super().__init__(f"Not signed in to {service} for {person_id}. Run once on the Mac: "
                         f"python -m donna login {service} --person {person_id}")
        self.service, self.person_id = service, person_id


def data_root() -> str:
    try:
        from . import settings
        return settings.data_root()
    except Exception:
        return os.environ.get("DONNA_DATA_DIR") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "donna")


def profile_dir(person_id: str, service: str) -> str:
    d = os.path.join(data_root(), person_id, "browser", service)
    os.makedirs(d, exist_ok=True)
    return d


def has_profile(person_id: str, service: str) -> bool:
    """True once the person completed the one-time login for this service."""
    d = os.path.join(data_root(), person_id, "browser", service)
    return os.path.exists(os.path.join(d, ".donna_login_ok"))


def _mark_login(person_id: str, service: str, ok: bool):
    m = os.path.join(profile_dir(person_id, service), ".donna_login_ok")
    if ok:
        with open(m, "w") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M"))
        with open(os.path.join(os.path.dirname(m), ".donna_ever_ok"), "w") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M"))
    elif os.path.exists(m):
        os.remove(m)


def _user_agent() -> str | None:
    """A normal (non-'HeadlessChrome') UA matching the installed Chrome."""
    import plistlib
    try:
        with open("/Applications/Google Chrome.app/Contents/Info.plist", "rb") as f:
            ver = plistlib.load(f)["CFBundleShortVersionString"]
    except Exception:
        return None
    major = ver.split(".")[0]
    return (f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
            f"Chrome/{major}.0.0.0 Safari/537.36")


def _lock(path: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(path, threading.Lock())


def _chrome_channel() -> str | None:
    return "chrome" if os.path.exists("/Applications/Google Chrome.app") else None


@contextmanager
def open_context(person_id: str, service: str, headless: bool = True, timeout: float = 120):
    """Yield a Playwright persistent BrowserContext for (person, service)."""
    from playwright.sync_api import sync_playwright
    d = profile_dir(person_id, service)
    lk = _lock(d)
    if not lk.acquire(timeout=timeout):
        raise TimeoutError(f"{service} browser for {person_id} is busy")
    try:
        with sync_playwright() as p:
            kw = dict(user_data_dir=d, headless=headless, viewport={"width": 1280, "height": 900},
                      ignore_default_args=["--enable-automation"],
                      args=["--no-first-run", "--no-default-browser-check",
                            "--disable-blink-features=AutomationControlled"])
            ch = _chrome_channel()
            if ch:
                kw["channel"] = ch
                ua = _user_agent() if headless else None
                if ua:
                    kw["user_agent"] = ua
            ctx = p.chromium.launch_persistent_context(**kw)
            try:
                yield ctx
            finally:
                ctx.close()
    finally:
        lk.release()


def interactive_login(person_id: str, service: str, wait_seconds: int = 600) -> bool:
    """VISIBLE browser - only for the explicit one-time login command."""
    spec = SERVICES[service]
    with open_context(person_id, service, headless=False) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(spec["url"])
        print(f"Sign in to {service} in the browser window (university SSO / Duo). "
              f"It closes by itself once you're in (or after {wait_seconds // 60} min).")
        end = time.time() + wait_seconds
        stable = 0
        while time.time() < end:
            try:
                if page.is_closed():
                    break
                if spec["ok"](page.url):
                    stable += 1
                    if stable >= 4:     # stay on the app for a few seconds so cookies settle
                        break
                else:
                    stable = 0
            except Exception:
                break
            time.sleep(1.5)
        ok = not page.is_closed() and spec["ok"](page.url)
    _mark_login(person_id, service, ok)
    print("Signed in." if ok else "Login not confirmed - run the command again if needed.")
    return ok


def check_login(person_id: str, service: str) -> bool:
    """Headless check: does the saved profile land inside the app?"""
    if not has_profile(person_id, service):
        return False
    spec = SERVICES[service]
    with open_context(person_id, service) as ctx:
        page = ctx.new_page()
        page.goto(spec["url"], wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        ok = spec["ok"](page.url)
    if not ok:
        _mark_login(person_id, service, False)
    return ok
