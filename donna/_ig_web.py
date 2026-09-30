"""Donna's Instagram web session (@donna.example), driven like a person.

One headless Chrome (Playwright, the installed Google Chrome) with its own
persistent profile at <data>/instagram/browser. No private mobile API client
(instagrapi & co.): to Instagram this is an ordinary logged-in browser, the
lowest ban risk for a brand-new account.

  read DMs   the web client's own GraphQL DM queries (Instagram dropped the
             /api/v1/direct_v2/ REST reads on web in Oct 2026): the page's
             own request for each query is recorded once (gql_templates)
             and replayed inside the page with new variables, then turned
             into the old thread/item shape (slide_thread, slide_item)
  send       typed into the thread's composer and sent with Enter (the old
             REST send is gone on web; POSTing it logs the session out)
  requests   /direct/requests/, accepting only the threads we're told to,
             after the thread's own data confirms who it is from
  account    private-account switch, followers and follow requests are read
             (never approved) so instagram.py can check the lockdown
  feed       pages (home, profiles, topic/hashtag search) are scrolled; every JSON response the page
             loads is scanned for posts (media_from), so a schema change in
             one query doesn't blind it
  engage     like / save good posts, "Not interested" on off-topic ones
             (a few per session), so the feed turns tech-only
  reels      yt-dlp with this session's cookies

Everything here must run on the one thread that created the IgWeb (sync
Playwright). instagram.py owns that thread.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import time
import urllib.parse

log = logging.getLogger("donna.ig_web")

BASE = "https://www.instagram.com"
APP_ID = "936619743392459"          # the web client's X-IG-App-ID
_FETCH_JS = """async (u) => {
  const csrf = (document.cookie.match(/csrftoken=([^;]+)/) || [])[1] || "";
  const r = await fetch(u, {credentials: "include", headers: {
      "X-IG-App-ID": "%s", "X-CSRFToken": csrf,
      "X-Requested-With": "XMLHttpRequest"}});
  return [r.status, await r.text()];
}""" % APP_ID
COMPOSER = "div[role=textbox][contenteditable=true]"
# The web client's DM queries (GraphQL "friendly names") that Donna replays.
GQL_INBOX = "PolarisDirectInboxQuery"
GQL_THREAD = "IGDThreadDetailQuery"
GQL_OLDER = "IGDMessageListOffMsysQuery"
GQL_DM = (GQL_INBOX, GQL_THREAD, GQL_OLDER)
_GQL_JS = """async ([u, body, hdr]) => {
  const r = await fetch(u, {method: "POST", credentials: "include",
                            headers: hdr, body});
  return [r.status, await r.text()];
}"""
PRIME_RETRY_SECS = 15 * 60     # a query the page won't make: retry this late
# query name -> when priming it last failed. Module-level on purpose: the
# daemon builds a fresh IgWeb after every failed poll, and the backoff has
# to outlive that.
_PRIMED_AT = {}
_GQL_HEADERS = ("content-type", "x-asbd-id", "x-csrftoken", "x-fb-lsd",
                "x-ig-app-id", "x-fb-friendly-name", "x-ig-max-touch-points")


class IgError(RuntimeError):
    pass


class LoggedOut(IgError):
    pass


def media_from(obj, out: dict = None) -> dict:
    """Every post-like dict in a JSON blob -> {code: post}. A post has a
    shortcode, a taken_at and an owner; what we keep is what the brain needs
    to judge it."""
    out = {} if out is None else out
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            code, user = o.get("code"), o.get("user") or o.get("owner")
            if isinstance(code, str) and "taken_at" in o and \
                    isinstance(user, dict) and user.get("username"):
                cap = o.get("caption")
                text = cap.get("text") if isinstance(cap, dict) else \
                    (cap if isinstance(cap, str) else "")
                ptype = str(o.get("product_type") or o.get("media_type") or "")
                out.setdefault(code, {
                    "code": code, "user": user["username"],
                    "type": ptype, "caption": str(text or ""),
                    "taken_at": int(o.get("taken_at") or 0),
                    "likes": int(o.get("like_count") or 0),
                    "url": f"{BASE}/{'reel' if ptype == 'clips' else 'p'}/"
                           f"{code}/"})
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)
    return out


def write_cookies(cookies: list, path: str) -> str:
    """Playwright cookies -> a Netscape cookies.txt for yt-dlp (0600)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# Netscape HTTP Cookie File\n")
        for c in cookies:
            dom = c.get("domain") or ""
            exp = c.get("expires") or 0
            f.write("\t".join([
                dom, "TRUE" if dom.startswith(".") else "FALSE",
                c.get("path") or "/", "TRUE" if c.get("secure") else "FALSE",
                str(int(exp) if exp and exp > 0 else 0),
                c.get("name") or "", c.get("value") or ""]) + "\n")
    return path


def _pause(lo: float = 0.6, hi: float = 1.6) -> None:
    time.sleep(random.uniform(lo, hi))


class IgWeb:
    def __init__(self, profile_dir: str, username: str = "",
                 password: str = "", headless: bool = True):
        self.profile_dir = profile_dir
        self.username, self.password = username, password
        self.headless = headless
        self._pw = self._ctx = self.page = None
        self.viewer_id = ""
        self.started_at = 0.0
        self.gql_templates = {}     # friendly name -> {url, post, headers}
        self._url_ids = {}          # thread_id -> the id in /direct/t/<id>/
        self._threads = {}          # thread_fbid -> (last activity, thread)
        self._primed_at = _PRIMED_AT

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._ctx is not None:
            return
        from playwright.sync_api import sync_playwright
        from ._cap_browser import _chrome_channel, _user_agent
        os.makedirs(self.profile_dir, exist_ok=True)
        self._pw = sync_playwright().start()
        kw = dict(user_data_dir=self.profile_dir, headless=self.headless,
                  viewport={"width": 1280, "height": 900},
                  ignore_default_args=["--enable-automation"],
                  args=["--no-first-run", "--no-default-browser-check",
                        "--disable-blink-features=AutomationControlled"])
        if _chrome_channel():
            kw["channel"] = _chrome_channel()
            ua = _user_agent()
            if ua:
                kw["user_agent"] = ua
        try:
            self._ctx = self._pw.chromium.launch_persistent_context(**kw)
        except Exception:
            self._pw.stop()
            self._pw = None
            raise
        self.page = self._ctx.pages[0] if self._ctx.pages \
            else self._ctx.new_page()
        self.page.set_default_timeout(30000)
        self.page.on("request", self._record_gql)
        self.started_at = time.time()
        self.home()

    def close(self) -> None:
        for fn in (lambda: self._ctx and self._ctx.close(),
                   lambda: self._pw and self._pw.stop()):
            try:
                fn()
            except Exception:
                pass
        self._ctx = self._pw = self.page = None

    def home(self) -> None:
        self.goto(BASE + "/")

    def goto(self, url: str, settle: float = 3.0) -> None:
        self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        self.page.wait_for_timeout(int(settle * 1000))
        self._dismiss()

    def _dismiss(self) -> None:
        """'Turn on notifications' / 'Save login info' style popups."""
        for name in ("Not Now", "Not now"):
            try:
                b = self.page.get_by_role("button", name=name, exact=True)
                if b.count() and b.first.is_visible():
                    b.first.click()
                    self.page.wait_for_timeout(700)
            except Exception:
                pass

    # ------------------------------------------------------------ session
    def logged_in(self) -> bool:
        names = {c["name"] for c in self._ctx.cookies(BASE)}
        return "sessionid" in names and "ds_user_id" in names

    def ensure_login(self) -> None:
        if self.logged_in() and "/accounts/login" not in self.page.url:
            return
        if not self.password:
            raise LoggedOut("Instagram session expired and no password saved")
        self.login()

    def login(self) -> None:
        """Log in with the saved password. The 'continue as' card, the full
        form and 'save your login info' are handled; a checkpoint (code,
        CAPTCHA) raises LoggedOut with what the page says."""
        log.info("logging in to Instagram as %s", self.username)
        self.goto(BASE + "/accounts/login/", settle=4)
        p = self.page
        if not p.query_selector("input[name=pass], input[name=password]"):
            card = p.get_by_label(f"Continue {self.username}")
            if card.count():
                card.first.click()
                p.wait_for_timeout(2500)
        user = p.query_selector("input[name=email], input[name=username]")
        if user and user.is_visible() and not user.input_value():
            user.click()
            p.keyboard.type(self.username, delay=random.randint(70, 130))
            _pause()
        pw = p.query_selector("input[name=pass], input[name=password]")
        if not pw:
            raise LoggedOut("Instagram login form not found")
        pw.click()
        p.keyboard.type(self.password, delay=random.randint(70, 130))
        _pause()
        p.keyboard.press("Enter")
        p.wait_for_timeout(9000)
        try:
            b = p.get_by_role("button", name="Save info")
            if b.count():
                b.first.click()
                p.wait_for_timeout(3000)
        except Exception:
            pass
        if not self.logged_in():
            body = p.inner_text("body")[:300].replace("\n", " ")
            raise LoggedOut(f"Instagram login didn't go through: {body}")
        self.home()

    # ------------------------------------------------------------ JSON reads
    def api(self, path: str) -> dict:
        if not self.page.url.startswith(BASE):
            self.home()
        status, text = self.page.evaluate(_FETCH_JS, path)
        if status in (401, 403) or (status == 200 and
                                    text.lstrip().startswith("<")
                                    and "not-logged-in" in text[:600]):
            raise LoggedOut(f"{path}: logged out ({status})")
        if status != 200:
            raise IgError(f"{path}: HTTP {status}")
        try:
            data = json.loads(text)
        except ValueError:
            raise IgError(f"{path}: not JSON")
        if data.get("status") == "fail":
            if data.get("message") in ("login_required", "checkpoint_required"):
                raise LoggedOut(f"{path}: {data.get('message')}")
            raise IgError(f"{path}: {data.get('message')}")
        return data

    def inbox(self, limit: int = 20, per_thread: int = 20) -> dict:
        """The DM inbox in the old REST shape: {"viewer": {"pk"}, "inbox":
        {"threads": [thread with "items"]}}. A 1:1 thread's messages are
        re-read only when its last activity changed. `limit`/`per_thread`
        are kept for callers; the web client's own page sizes apply."""
        mb = (self.gql(GQL_INBOX).get("data") or {}) \
            .get("get_slide_mailbox_for_iris_subscription") or {}
        threads = []
        for e in ((mb.get("threads_by_folder") or {}).get("edges") or [])[:limit]:
            node = (e.get("node") or {}).get("as_ig_direct_thread") or {}
            th = slide_thread(node)
            if not th["thread_id"]:
                continue
            self.viewer_id = str(node.get("viewer_id")
                                 or (node.get("viewer") or {}).get("id")
                                 or self.viewer_id)
            self._url_ids[th["thread_id"]] = th["url_id"]
            fbid = th["thread_fbid"]
            act = str(node.get("last_activity_timestamp_ms") or "")
            seen = self._threads.get(fbid)
            if th["is_group"] or len(th["users"]) != 1:
                threads.append(th)
                continue
            if seen and act and seen[0] == act:
                threads.append(seen[1])
                continue
            if seen is None and self._threads:
                _pause(0.5, 1.2)
            full = self.thread(fbid)
            full["url_id"] = th["url_id"]
            self._threads[fbid] = (act, full)
            threads.append(full)
        if "threads_by_folder" not in mb:
            raise IgError(f"{GQL_INBOX}: no threads in the reply (shape "
                          "changed?)")
        if threads and not self.viewer_id:
            # without our own id our messages would look like theirs
            raise IgError(f"{GQL_INBOX}: no viewer id")
        return {"viewer": {"pk": self.viewer_id},
                "inbox": {"threads": threads}, "pending_requests_total": 0}

    def thread(self, fbid: str) -> dict:
        """One thread with its newest messages (old shape, "items" newest
        first)."""
        d = self.gql(GQL_THREAD, {"thread_fbid": str(fbid),
                                  "min_uq_seq_id": None})
        node = ((d.get("data") or {}).get("get_slide_thread_nullable")
                or {}).get("as_ig_direct_thread") or {}
        if not node:
            raise IgError(f"{GQL_THREAD}: no thread {fbid}")
        if str(node.get("thread_fbid") or node.get("id") or "") != str(fbid):
            raise IgError(f"{GQL_THREAD}: asked for thread {fbid}, got "
                          f"{node.get('thread_fbid') or node.get('id')}")
        th = slide_thread(node)
        th["_after"] = ((node.get("slide_messages") or {})
                        .get("page_info") or {})
        return th

    def older_items(self, thread: dict, until_us: int,
                    max_pages: int = 10) -> list:
        """Items older than the ones in `thread`, page by page, back to
        `until_us` (microseconds): after an outage the newest page is not
        enough. Best effort: [] if the web client won't make the paging
        query (scrolling up in the thread is how it is recorded)."""
        page = thread.get("_after") or {}
        users = thread.get("_ids") or {}
        out = []
        for _ in range(max_pages):
            if not page.get("has_next_page") or not page.get("end_cursor"):
                break
            if GQL_OLDER not in self.gql_templates:
                self._prime(GQL_OLDER, thread.get("url_id") or "")
                if GQL_OLDER not in self.gql_templates:
                    break
            d = self.gql(GQL_OLDER, {"after": page["end_cursor"],
                                     "id": thread["thread_fbid"],
                                     "first": 20}, prime=False)
            node = ((d.get("data") or {}).get("fetch__SlideThread") or {}) \
                .get("as_ig_direct_thread") or {}
            sm = node.get("slide_messages") or {}
            got = [slide_item(e.get("node") or {}, users,
                              thread.get("_default") or "")
                   for e in sm.get("edges") or []]
            out += got
            page = sm.get("page_info") or {}
            if not got or min(int(i["timestamp"]) for i in got) <= until_us:
                break
            _pause(0.8, 1.8)
        return out

    # ------------------------------------------------------------ GraphQL
    def _record_gql(self, req) -> None:
        """Keep the page's own request for each DM query, to replay."""
        try:
            if req.method != "POST" or "/graphql" not in req.url:
                return
            post = req.post_data or ""
            name = (urllib.parse.parse_qs(post).get("fb_api_req_friendly_name")
                    or [""])[0]
            if name in GQL_DM:
                hdr = {k: v for k, v in (req.headers or {}).items()
                       if k.lower() in _GQL_HEADERS}
                self.gql_templates[name] = {"url": req.url, "post": post,
                                            "headers": hdr}
        except Exception:
            pass

    def _prime(self, name: str, url_id: str = "") -> None:
        """Let the web client make query `name` once, so it can be
        replayed: the inbox page makes the inbox and thread queries;
        scrolling up in a thread makes the paging one. A query the page
        didn't make isn't tried again for PRIME_RETRY_SECS: reloading the
        DM pages every poll is not how a person behaves."""
        if time.time() - self._primed_at.get(name, 0) < PRIME_RETRY_SECS:
            return
        try:
            self._prime_pages(name, url_id)
        finally:
            if name not in self.gql_templates:
                self._primed_at[name] = time.time()
            else:
                self._primed_at.pop(name, None)

    def _prime_pages(self, name: str, url_id: str) -> None:
        self.goto(f"{BASE}/direct/inbox/", settle=5)
        if name == GQL_INBOX:
            return
        url_id = url_id or next(iter(self._url_ids.values()), "")
        if url_id and name not in self.gql_templates:
            self.goto(f"{BASE}/direct/t/{url_id}/", settle=5)
        if name == GQL_OLDER and name not in self.gql_templates:
            for _ in range(3):
                self.page.mouse.move(800, 400)
                self.page.mouse.wheel(0, -4000)
                self.page.wait_for_timeout(2000)

    def gql(self, name: str, variables: dict = None,
            prime: bool = True) -> dict:
        """Replay the web client's query `name` with `variables` merged
        into its own, inside the page (its cookies and tokens)."""
        if name not in self.gql_templates and prime:
            self._prime(name)
        tpl = self.gql_templates.get(name)
        if not tpl:
            raise IgError(f"{name}: the web client didn't make this query")
        if not self.page.url.startswith(BASE):
            self.home()
        q = urllib.parse.parse_qsl(tpl["post"], keep_blank_values=True)
        body = []
        for k, v in q:
            if k == "variables" and variables:
                try:
                    base = json.loads(v)
                except ValueError:
                    base = {}
                base.update(variables)
                v = json.dumps(base, separators=(",", ":"))
            body.append((k, v))
        status, text = self.page.evaluate(
            _GQL_JS, [tpl["url"], urllib.parse.urlencode(body),
                      tpl["headers"]])
        if status in (401, 403) or (text.lstrip().startswith("<")
                                    and "not-logged-in" in text[:600]):
            raise LoggedOut(f"{name}: logged out ({status})")
        if status == 429:
            raise IgError(f"{name}: HTTP 429")
        # Anything else that isn't data: the recorded tokens may be stale.
        # Drop the template; the next call has the page make it again.
        if status != 200:
            self.gql_templates.pop(name, None)
            raise IgError(f"{name}: HTTP {status}")
        body = text.lstrip()
        if body.startswith("for (;;);"):
            body = body[len("for (;;);"):]
        try:
            data = json.loads(body.split("\n", 1)[0])
        except ValueError:
            self.gql_templates.pop(name, None)
            raise IgError(f"{name}: not JSON")
        if not isinstance(data, dict) or not data.get("data"):
            msg = json.dumps(data)[:200]
            if "login" in msg.lower() or "checkpoint" in msg.lower():
                raise LoggedOut(f"{name}: {msg}")
            self.gql_templates.pop(name, None)
            raise IgError(f"{name}: {msg}")
        return data

    def user_id(self, username: str) -> str:
        d = self.api("/api/v1/web/search/topsearch/?query=" + username)
        for u in d.get("users") or []:
            u = u.get("user") or {}
            if str(u.get("username", "")).lower() == username.lower():
                return str(u.get("pk") or u.get("pk_id") or "")
        return ""

    # ------------------------------------------------------------ DMs
    def open_thread(self, thread_id: str) -> None:
        url_id = self._url_ids.get(str(thread_id), thread_id)
        if f"/direct/t/{url_id}" in self.page.url:
            return
        self.goto(f"{BASE}/direct/t/{url_id}/", settle=4)

    def send_text(self, thread_id: str, text: str) -> bool:
        """Type `text` into the thread and send it. Line breaks are typed
        as Shift+Enter (Enter alone sends)."""
        self.open_thread(thread_id)
        box = self.page.query_selector(COMPOSER)
        if box is None:
            url_id = self._url_ids.get(str(thread_id), thread_id)
            self.goto(f"{BASE}/direct/t/{url_id}/", settle=5)
            box = self.page.query_selector(COMPOSER)
        if box is None:
            raise IgError(f"no message box in thread {thread_id}")
        box.click()
        _pause(0.3, 0.8)
        kb = self.page.keyboard
        lines = str(text).split("\n")
        for i, line in enumerate(lines):
            if line:
                kb.type(line, delay=random.randint(12, 28))
            if i < len(lines) - 1:
                kb.down("Shift")
                kb.press("Enter")
                kb.up("Shift")
        _pause(0.4, 0.9)
        kb.press("Enter")
        self.page.wait_for_timeout(1500)
        left = (box.inner_text() or "").strip() if box else ""
        return not left

    def pending_usernames(self) -> list:
        """Usernames with a message request waiting (the Requests tab)."""
        self.goto(f"{BASE}/direct/requests/", settle=5)
        names = []
        for a in self.page.query_selector_all("a[href*='/direct/t/'], "
                                              "div[role=listitem], "
                                              "div[role=button]"):
            t = (a.inner_text() or "").strip()
            if t:
                names.append(t.split("\n")[0].strip())
        return names

    def accept_request(self, username: str, user_id: str = "") -> bool:
        """Open the request whose row is titled exactly `username` and press
        Accept, but only once the thread's own data says it is a 1:1 with
        that account (and that numeric id, when given). Text on the page
        proves nothing: a stranger can type the name into their message."""
        self.goto(f"{BASE}/direct/requests/", settle=5)
        row = self.page.get_by_text(username, exact=True)
        if not row.count():
            return False
        loaded = []

        def on_resp(r):
            try:
                if "/graphql" in r.url and GQL_THREAD in (
                        r.request.post_data or ""):
                    loaded.append(r.text())
            except Exception:
                pass

        self.page.on("response", on_resp)
        try:
            row.first.click()
            self.page.wait_for_timeout(3000)
        finally:
            self.page.remove_listener("response", on_resp)
        m = re.search(r"/direct/t/(\d+)", self.page.url)
        if not m:
            return False
        th = {}
        for text in reversed(loaded):     # the thread the page just opened
            try:
                node = (json.loads(text.split("\n", 1)[0])["data"]
                        ["get_slide_thread_nullable"]["as_ig_direct_thread"])
            except (ValueError, KeyError, TypeError):
                continue
            if m.group(1) not in (str(node.get("thread_key") or ""),
                                  str(node.get("thread_fbid") or ""),
                                  str(node.get("thread_id") or "")):
                continue
            th = slide_thread(node)
            break
        if not th:
            log.info("request thread not readable, not accepting")
            return False
        if not request_is_from(th, username, user_id):
            log.warning("message request isn't from @%s; left alone",
                        username)
            return False
        for name in ("Accept", "Allow"):
            b = self.page.get_by_role("button", name=name, exact=True)
            if b.count():
                b.first.click()
                self.page.wait_for_timeout(2500)
                # "Move to Primary / General?" follow-up
                for n2 in ("Primary", "Accept"):
                    b2 = self.page.get_by_role("button", name=n2, exact=True)
                    if b2.count() and b2.first.is_visible():
                        b2.first.click()
                        self.page.wait_for_timeout(1500)
                return True
        return False

    # ------------------------------------------------------------ account
    def is_private(self):
        """The 'Private account' switch in settings: True / False, None if
        the page didn't show it."""
        self.goto(f"{BASE}/accounts/settings/v2/account_privacy/", settle=5)
        try:
            sw = self.page.wait_for_selector("[role=switch]", timeout=15000)
        except Exception:
            return None
        v = sw.get_attribute("aria-checked")
        return {"true": True, "false": False}.get(v)

    def _usernames(self, path: str) -> list:
        out, max_id = [], ""
        for _ in range(20):
            d = self.api(path + (f"&max_id={max_id}" if max_id else ""))
            out += [str(u.get("username") or "").lower()
                    for u in d.get("users") or []]
            max_id = d.get("next_max_id") or ""
            if not max_id:
                break
            _pause(1.0, 2.0)
        return out

    def followers(self) -> list:
        """Usernames following this account. Reads only."""
        if not self.viewer_id:
            self.inbox(limit=1, per_thread=1)
        return self._usernames(
            f"/api/v1/friendships/{self.viewer_id}/followers/?count=100")

    def follow_requests(self) -> list:
        """Usernames waiting for approval to follow. Donna only reads this
        list: nothing in this file approves a follow request."""
        return self._usernames("/api/v1/friendships/pending/?count=100")

    # ------------------------------------------------------------ feed
    def browse(self, urls: list, scrolls: int = 3) -> dict:
        """Open each page, scroll like a reader, and return every post the
        page loaded ({code: post})."""
        found = {}

        def on_resp(r):
            if r.status == 200 and ("/graphql" in r.url or "/api/v1/" in r.url):
                try:
                    media_from(r.json(), found)
                except Exception:
                    pass

        self.page.on("response", on_resp)
        try:
            for url in urls:
                self.goto(url, settle=random.uniform(4, 7))
                for _ in range(scrolls):
                    self.page.mouse.wheel(0, random.randint(900, 1700))
                    self.page.wait_for_timeout(random.randint(2500, 6000))
        finally:
            self.page.remove_listener("response", on_resp)
        return found

    def follow(self, username: str) -> str:
        """followed | requested | already | missing | failed"""
        self.goto(f"{BASE}/{username}/", settle=random.uniform(4, 6))
        if "Sorry, this page" in self.page.inner_text("body")[:2000]:
            return "missing"
        for name, what in (("Following", "already"), ("Requested", "already")):
            if self.page.get_by_role("button", name=name, exact=True).count():
                return what
        for name in ("Follow", "Follow Back"):
            b = self.page.get_by_role("button", name=name, exact=True)
            if b.count():
                _pause(1.0, 2.5)
                b.first.click()
                self.page.wait_for_timeout(3000)
                if self.page.get_by_role("button", name="Requested",
                                         exact=True).count():
                    return "requested"
                return "followed"
        return "failed"

    def _click_icon(self, label: str, scope: str = "") -> bool:
        """Click the button around an icon (svg aria-label), e.g. Like."""
        icon = self.page.query_selector(f"{scope} svg[aria-label='{label}']"
                                        .strip())
        if icon is None:
            return False
        btn = icon.evaluate_handle(
            "e => e.closest('[role=button], button') || e")
        _pause(0.8, 2.0)
        btn.as_element().click()
        self.page.wait_for_timeout(1500)
        return True

    def engage(self, url: str, like: bool = True, save: bool = False) -> str:
        """Open a post/reel, watch it a moment, like (and save) it.
        Returns what was done ('' for nothing)."""
        self.goto(url, settle=random.uniform(4, 8))
        self.page.wait_for_timeout(random.randint(3000, 9000))   # "watch"
        done = []
        if like and self._click_icon("Like"):
            done.append("liked")
        if save and self._click_icon("Save"):
            done.append("saved")
        return "+".join(done)

    def not_interested(self, codes: set, limit: int = 2) -> list:
        """On the home feed, mark posts with these shortcodes 'Not
        interested' (the post's ... menu). Returns the codes marked."""
        self.goto(BASE + "/", settle=5)
        marked = []
        for _ in range(4):
            for art in self.page.query_selector_all("article"):
                if len(marked) >= limit:
                    return marked
                hrefs = art.eval_on_selector_all(
                    "a[href*='/p/'], a[href*='/reel/']",
                    "els => els.map(e => e.getAttribute('href'))")
                code = next((c for h in hrefs for c in codes
                             if f"/{c}/" in (h or "")), None)
                if not code or code in marked:
                    continue
                more = art.query_selector("svg[aria-label='More options']")
                if more is None:
                    continue
                more.evaluate_handle(
                    "e => e.closest('[role=button], button') || e") \
                    .as_element().click()
                self.page.wait_for_timeout(1500)
                item = self.page.get_by_text("Not interested", exact=True)
                if item.count():
                    _pause()
                    item.first.click()
                    self.page.wait_for_timeout(1500)
                    marked.append(code)
                else:
                    self.page.keyboard.press("Escape")
            self.page.mouse.wheel(0, random.randint(900, 1500))
            self.page.wait_for_timeout(random.randint(2500, 5000))
        return marked

    def cookies_file(self, path: str) -> str:
        return write_cookies(self._ctx.cookies(BASE), path)


# ---------------------------------------------------------------- DM items
_REEL_URL = re.compile(r"instagram\.com/(?:[\w.]+/)?(reels?|p|tv)/([\w-]{5,})")


def item_share(item: dict) -> dict | None:
    """A shared reel/post in a DM item -> {code, url, user, caption, kind}.
    Covers clip / media_share / xma_* shapes and falls back to any
    instagram.com/reel|p/<code> link anywhere in the item."""
    t = item.get("item_type") or ""
    media = None
    if t == "clip":
        media = (item.get("clip") or {}).get("clip") or item.get("clip")
    elif t in ("media_share", "felix_share"):
        media = item.get("media_share") or (item.get("felix_share") or {}) \
            .get("video")
    if isinstance(media, dict) and media.get("code"):
        m = media_from(media)
        got = m.get(media["code"]) or {"code": media["code"], "user": "",
                                        "caption": "", "type": ""}
        kind = "reel" if (media.get("product_type") == "clips"
                          or t == "clip") else "post"
        return {"code": got["code"], "kind": kind,
                "url": f"{BASE}/{'reel' if kind == 'reel' else 'p'}/"
                       f"{got['code']}/",
                "user": got.get("user", ""), "caption": got.get("caption", "")}
    if t == "text":
        blob = item.get("text") or ""
    else:
        blob = json.dumps(item)
    m = _REEL_URL.search(blob)
    if not m:
        return None
    kind = "reel" if m.group(1).startswith("reel") or m.group(1) == "tv" \
        else "post"
    user, caption = "", ""
    for key in ("xma_clip", "xma_media_share", "xma_reel_share",
                "generic_xma"):
        for x in item.get(key) or []:
            if isinstance(x, dict):
                user = user or str(x.get("header_title_text") or "")
                caption = caption or str(x.get("title_text") or
                                         x.get("subtitle_text") or "")
    return {"code": m.group(2), "kind": kind,
            "url": f"{BASE}/{'reel' if kind == 'reel' else 'p'}/{m.group(2)}/",
            "user": user, "caption": caption}


def slide_item(node: dict, ids: dict, default: str = "") -> dict:
    """A GraphQL DM message ("SlideMessage") -> the old REST item shape that
    item_share / item_text / new_items read. `ids` maps a sender's messaging
    fbid to their account id; a sender not in it gets `default` (the
    viewer, in a 1:1 thread: anyone who isn't the other person is us)."""
    content = node.get("content") or {}
    ctype = str(node.get("content_type") or "")
    sender = str(node.get("sender_fbid") or "")
    try:
        ts = int(node.get("timestamp_ms") or 0) * 1000      # -> microseconds
    except (TypeError, ValueError):
        ts = 0
    item = {"item_id": str(node.get("message_id") or node.get("id") or ""),
            "user_id": ids.get(sender) or default or sender, "timestamp": ts,
            "slide_type": ctype}
    text = str(node.get("text_body") or content.get("text_body") or "")
    xma = content.get("xma")
    if isinstance(xma, dict) or ctype in ("MESSAGE_INLINE_SHARE", "XMA"):
        x = xma if isinstance(xma, dict) else {}
        item.update(item_type="xma_media_share", text=text,
                    xma_media_share=[{
                        "header_title_text": x.get("header_title_text")
                        or x.get("xmaHeaderTitle") or "",
                        "title_text": content.get("xma_text_body")
                        or x.get("title_text") or "",
                        "target_url": x.get("target_url") or ""}])
        return item
    if ctype == "TEXT" or (text and not content.get("attachments")):
        item.update(item_type="text", text=text)
        return item
    url = _image_url(content)
    if url:
        item.update(item_type="media", text=text, media={
            "image_versions2": {"candidates": [{"url": url}]}})
        return item
    item.update(item_type=ctype.lower() or "message", text=text)
    return item


def _image_url(content) -> str:
    """The first photo URL in a message's content ('' if none)."""
    stack = [content]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            for k, v in o.items():
                if isinstance(v, str) and k in ("url", "uri", "image_url") \
                        and v.startswith("https://") and \
                        ("cdninstagram" in v or "fbcdn" in v):
                    return v
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(o, list):
            stack.extend(o)
    return ""


def slide_thread(node: dict) -> dict:
    """A GraphQL DM thread -> the old REST thread shape: thread_id (the
    long IG thread id, as kept in state.json), users [{username, pk}],
    is_group, items (newest first), plus url_id (the id in
    /direct/t/<id>/) and thread_fbid (the id the queries take)."""
    users, ids, theirs = [], {}, set()
    for u in node.get("users") or []:
        pk = str(u.get("id") or u.get("pk") or "")
        users.append({"username": u.get("username") or "", "pk": pk})
        if u.get("interop_messaging_user_fbid"):
            ids[str(u["interop_messaging_user_fbid"])] = pk
            theirs.add(pk)
    viewer = node.get("viewer") or {}
    vid = str(node.get("viewer_id") or viewer.get("id") or "")
    if viewer.get("interop_messaging_user_fbid"):
        ids[str(viewer["interop_messaging_user_fbid"])] = vid
    # A 1:1 whose other person's messaging id is known: every other sender
    # is us. Otherwise unknown senders keep their raw id.
    one_to_one = len(users) == 1 and not node.get("is_group") and \
        len(theirs) == 1
    default = vid if one_to_one else ""
    edges = (node.get("slide_messages") or {}).get("edges") or []
    if edges and (not vid or (not default and
                              not viewer.get("interop_messaging_user_fbid"))):
        # can't tell our own messages from theirs: read none rather than
        # answer ourselves
        log.warning("DM thread %s: senders unknown, items skipped",
                    node.get("thread_id"))
        edges = []
    return {"thread_id": str(node.get("thread_id") or ""),
            "thread_fbid": str(node.get("thread_fbid") or node.get("id") or ""),
            "url_id": str(node.get("thread_key") or node.get("thread_fbid")
                          or ""),
            "users": users, "is_group": bool(node.get("is_group")),
            "items": [slide_item(e.get("node") or {}, ids, default)
                      for e in edges],
            "_ids": ids, "_default": default}


def request_is_from(thread: dict, username: str, user_id: str = "") -> bool:
    """True only for a 1:1 thread whose other person is exactly `username`
    (and has numeric id `user_id`, when given)."""
    users = thread.get("users") or []
    if thread.get("is_group") or len(users) != 1:
        return False
    u = users[0]
    if str(u.get("username") or "").lower() != username.lower():
        return False
    pk = str(u.get("pk") or u.get("pk_id") or u.get("id") or "")
    return not user_id or pk == str(user_id)


def item_text(item: dict) -> str:
    t = item.get("item_type") or ""
    if t == "text":
        return str(item.get("text") or "")
    if t == "link":
        link = item.get("link") or {}
        return str(link.get("text") or (link.get("link_context") or {})
                   .get("link_url") or "")
    if t == "like":
        return str(item.get("like") or "❤️")
    if t == "reel_share":
        return str((item.get("reel_share") or {}).get("text") or "")
    return ""
