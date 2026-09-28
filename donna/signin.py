"""Sign-in recovery by text, headless.

When a capability finds itself signed out (Graph/Google token expired or
revoked, Brightspace/OWA cookies gone), nobody has to come to the Mac:

    capabilities.call -> auth error -> SignInManager.needed(person, service)

starts ONE background sign-in per (person, service) and queues the request
that hit it. The sign-in asks the person over iMessage for whatever it needs,
in Donna's voice:

  outlook      Microsoft Graph device code: "go to microsoft.com/devicelogin
               and enter ABCD-1234", polled until done. If the tenant blocks
               device code, the browser route below (Outlook on the web).
  google       Calendar scopes aren't allowed in Google's device flow, so the
               desktop loopback flow with PKCE: they open the link on their
               phone, approve, and text back the address of the page that
               won't load (or just the code).
  brightspace  (and outlook-web) a headless Chrome profile driven through
               university SSO: stored school username/password (asked once by
               text, kept in AJAP's per-person credentials store, never
               logged or echoed), Duo push / passcode / verification codes
               asked by text, "trust this browser / stay signed in" ticked.

While a sign-in waits on them, the daemon offers each incoming text to
`offer()` first: a code / pasted URL / "username password" goes to the login,
not to the chat brain (and is logged masked). Anything that doesn't look like
the answer goes to the brain as usual. Once signed in, Donna finishes the
queued request ("ok I'm in — ..."). Wrong code: asked again (3 tries).
No answer: one reminder, then a polite give-up; the next request retries.

Everything that touches the outside world is injectable (runners, browser
opener, HTTP) so tests drive it with fakes.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field

log = logging.getLogger("donna.signin")

LABELS = {"brightspace": "Brightspace", "outlook": "Outlook",
          "google": "Google Calendar", "outlook-web": "Outlook"}
SSO_SITE = "school SSO account"

CODE_WAIT = 10 * 60
CREDS_WAIT = 30 * 60
URL_WAIT = 30 * 60
PUSH_WAIT = 3 * 60
REMIND_AFTER = 12 * 60
MAX_TRIES = 3
RETRY_COOLDOWN = 90          # a failed sign-in isn't restarted within this

CANCEL = re.compile(r"^\s*(cancel|stop|nvm|never ?mind|forget it|skip it|"
                    r"don'?t bother|no thanks)\b", re.I)
_CODE = re.compile(r"(?<![\w/])(\d{3}[ -]\d{3}|[A-Z]{0,2}-?\d{4,8})(?![\w/])",
                   re.I)
_ACK = re.compile(r"^\s*(done|ok(ay)?|k|did it|approved|yes|yep|yup|all set|"
                  r"finished|signed in|entered it)\b[\s.!👍✅]*$", re.I)


# ------------------------------------------------------------------ voice
T = {
    "creds": "{label} logged me out, so I'm signing back in for you. I need "
             "your school login once — text it as: username password. I'll "
             "keep it locked up, never text it back, and you can delete that "
             "text after.",
    "creds_again": "The school didn't take that username/password. Try again? "
                   "(username password)",
    "code": "Signing into {label} for you — what's the verification code you "
            "just got?",
    "code_again": "That code didn't take. Got a fresh one?",
    "push": "Signing into {label} — approve the Duo push on your phone.",
    "push_code": "Signing into {label} — open Duo and enter {code} to approve.",
    "number": "Signing into {label} — tap {code} in your Authenticator app.",
    "push_passcode": "Didn't see that Duo push go through. Send me a passcode "
                     "from Duo instead?",
    "device": "{label} signed me out. Go to {url} and enter {code} (the usual "
              "school login + Duo), and I'll take it from there.",
    "google": "{label} needs you to sign in again. Open this, pick your "
              "account and allow calendar access: {url} — it ends on a page "
              "that won't load. That's expected: copy that page's address and "
              "text it to me.",
    "google_again": "That link didn't work — send me the full address of the "
                    "page it ended on (starts with http://127.0.0.1).",
    "remind": "Still need that {what} to get into {label} — whenever you're "
              "ready.",
    "gave_up": "Couldn't get into {label} — the sign-in timed out. No stress; "
               "ask me again and I'll retry.",
    "failed": "Couldn't get into {label} ({why}). Ask me again and I'll retry.",
    "setup": "I can't sign into {label} by text yet — {why}. That part needs "
             "a minute at the Mac.",
    "cancelled": "Dropped the {label} sign-in.",
    "back": "I'm back into {label}.",
}
# For people who text in fragments: same content, fewer words.
T_TERSE = {
    "creds": "{label} signed me out. Need your school login once: username "
             "password. Stays private; delete the text after.",
    "creds_again": "The school rejected that. Again? username password",
    "code": "Signing into {label}. Code?",
    "code_again": "Didn't take. New code?",
    "push": "Signing into {label}. Approve the Duo push.",
    "push_code": "Signing into {label}. Enter {code} in Duo.",
    "number": "Signing into {label}. Tap {code} in Authenticator.",
    "push_passcode": "No push approval. Send a Duo passcode.",
    "device": "{label} signed me out. {url}, code {code}. I'll take it from "
              "there.",
    "google": "{label} needs a sign-in: {url} — it ends on a page that won't "
              "load. Text me that page's address.",
    "google_again": "Link didn't work. Send the full address (starts "
                    "http://127.0.0.1).",
    "remind": "Still need the {what} for {label}.",
    "gave_up": "{label} sign-in timed out. Ask again and I'll retry.",
    "cancelled": "Dropped the {label} sign-in.",
    "back": "Back into {label}.",
}


def template(stats: dict, key: str) -> str:
    n = (stats or {}).get("n") or 0
    terse = n >= 2 and stats.get("words", 0) / n <= 6
    return T_TERSE.get(key, T[key]) if terse else T[key]


WHAT = {"code": "code", "creds": "school login", "url": "link",
        "push": "Duo approval", "ack": "sign-in"}


KEEP_CASE = ("url", "code")


def voice(stats: dict, text: str, emoji_ok: bool = True, **kw) -> str:
    """A template in their register: lowercase if they type lowercase, an
    emoji if they use them. Codes and URLs are never altered."""
    n = (stats or {}).get("n") or 0
    lower = n >= 2 and (stats.get("all_lower", 0) / n) >= 0.6
    emoji = n >= 2 and (stats.get("emoji_msgs", 0) / n) >= 0.35
    parts = re.split(r"(\{\w+\})", text)
    out = []
    for p in parts:
        if re.fullmatch(r"\{\w+\}", p):
            v = str(kw.get(p[1:-1], ""))
            out.append(v.lower() if lower and p[1:-1] not in KEEP_CASE else v)
        else:
            out.append(p.lower() if lower else p)
    s = "".join(out)
    if emoji and emoji_ok:
        friendly = ("🙏", "😊", "✨", "👀", "💌", "🫶", "❤️", "💕", "🥰", "👍")
        fav = [e for e, _ in sorted((stats.get("emoji_top") or {}).items(),
                                    key=lambda kv: -kv[1]) if e in friendly]
        s = s.rstrip() + " " + (fav[0] if fav else "🙏")
    return s


# ------------------------------------------------------- reply matching
def match_reply(expect: str, text: str) -> tuple:
    """(value, masked_log_text) when `text` answers what a sign-in waits for,
    else (None, None)."""
    t = str(text or "").strip()
    if not t:
        return None, None
    if CANCEL.match(t):
        return "__cancel__", "(told Donna to drop the sign-in)"
    if expect == "code" or expect == "push":
        m = _CODE.search(t.replace("​", ""))
        if m and "?" not in t:
            rest = (t[:m.start()] + " " + t[m.end():]).split()
            if len(rest) <= 3:
                code = re.sub(r"\s", "", m.group(1))
                code = re.sub(r"^[A-Z]{1,2}-", "", code, flags=re.I)
                return code, "[sign-in code]"
        if expect == "push" and _ACK.match(t):
            return "__ack__", t
        return None, None
    if expect == "creds":
        u = re.search(r"user(?:name)?\s*[:=]?\s*(\S+)", t, re.I)
        p = re.search(r"pass(?:word)?\s*[:=]?\s*(\S+)", t, re.I)
        if u and p:
            return (u.group(1), p.group(1)), "[school login — hidden]"
        words = t.split()
        common = {"my", "is", "the", "what", "why", "how", "ok", "okay",
                  "sounds", "good", "thanks", "thank", "you", "sure", "yes",
                  "no", "wait", "hold", "on", "later", "one", "sec", "hmm",
                  "lol"}
        if len(words) == 2 and not any(w.lower().strip("!.?,") in common
                                       for w in words) \
                and (re.search(r"[^A-Za-z]", words[1]) or "@" in words[0]):
            return (words[0], words[1]), "[school login — hidden]"
        return None, None
    if expect == "url":
        if "code=" in t or re.search(r"(^|\s)4/[0-9A-Za-z_\-]{10,}", t):
            return t, "[Google sign-in link]"
        return None, None
    if expect == "ack":
        if _ACK.match(t):
            return "__ack__", t
        return None, None
    return None, None


# ------------------------------------------------------------- credentials
class CredStore:
    """School SSO username/password per person, in data/donna/secrets/<person>/
    sso.json (0600; the folder 0700; data/ is git-ignored). Never in
    AJAP's database: data/ajap.db is tracked on some branches, and a
    password there would ride along with a commit. A password an older
    version put in AJAP's credentials table (or in tokens/sso.json) is
    moved here the first time it is read."""

    def __init__(self, hub, root_fn=None):
        self.hub = hub
        self._root_fn = root_fn

    def _root(self):
        from ._cap_browser import data_root
        return (self._root_fn or data_root)()

    def _file(self, person_id):
        d = os.path.join(self._root(), "secrets", person_id)
        os.makedirs(d, mode=0o700, exist_ok=True)
        try:
            os.chmod(os.path.join(self._root(), "secrets"), 0o700)
            os.chmod(d, 0o700)
        except OSError:
            pass
        return os.path.join(d, "sso.json")

    def _legacy_file(self, person_id):
        return os.path.join(self._root(), person_id, "tokens", "sso.json")

    def _store(self, person_id):
        fn = getattr(self.hub, "ajap", None)
        try:
            got = fn(person_id) if fn else None
        except Exception:
            got = None
        return got[1] if got else None

    @staticmethod
    def _read(path):
        import json
        try:
            with open(path) as f:
                j = json.load(f)
            return (j["username"], j["password"]) if j.get("password") else None
        except (OSError, ValueError, KeyError):
            return None

    def _write(self, person_id, username, password):
        import json
        p = self._file(person_id)
        fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"username": username, "password": password}, f)
        os.replace(p + ".tmp", p)
        os.chmod(p, 0o600)

    def _scrub_ajap(self, person_id, status="moved") -> None:
        """No password left in AJAP's (possibly tracked) database."""
        st = self._store(person_id)
        if st is None:
            return
        try:
            row = st.get_credentials(SSO_SITE)
            if row and row.get("password"):
                st.update_credentials(SSO_SITE, password="", status=status,
                                      notes="Donna: kept in data/donna/secrets")
        except Exception as e:
            log.info("could not scrub AJAP's school SSO row: %s", e)
        finally:
            st.close()

    def get(self, person_id) -> tuple | None:
        got = self._read(self._file(person_id))
        if got:
            return got
        legacy = self._read(self._legacy_file(person_id))
        if not legacy:
            st = self._store(person_id)
            if st is not None:
                try:
                    row = st.get_credentials(SSO_SITE)
                    if row and row.get("email") and row.get("password"):
                        legacy = (row["email"], row["password"])
                finally:
                    st.close()
        if legacy:
            self._write(person_id, *legacy)
            self._scrub_ajap(person_id)
            try:
                os.remove(self._legacy_file(person_id))
            except OSError:
                pass
            log.info("moved %s's school login to data/donna/secrets",
                     person_id)
        return legacy

    def set(self, person_id, username: str, password: str) -> None:
        self._write(person_id, username, password)
        self._scrub_ajap(person_id)

    def forget(self, person_id) -> None:
        for path in (self._file(person_id), self._legacy_file(person_id)):
            try:
                os.remove(path)
            except OSError:
                pass
        self._scrub_ajap(person_id, status="bad")


# ------------------------------------------------------------------ flows
@dataclass
class Flow:
    person_id: str
    service: str
    requests: list = field(default_factory=list)
    started: float = field(default_factory=time.time)
    expect: str = ""               # what reply we wait for ('' = none)
    state: str = "starting"        # starting / waiting / working / done / failed
    detail: str = ""
    cancelled: bool = False
    finished: float = 0.0
    emoji_used: bool = False
    replies: "queue.Queue" = field(default_factory=queue.Queue)
    thread: threading.Thread | None = None

    @property
    def label(self) -> str:
        return LABELS.get(self.service, self.service)


class Cancelled(Exception):
    pass


SILENT = "<silent>"

# A never-connected account is set up only when the request is about it.
ASKS = {
    "brightspace": r"brightspace|d2l|\bdue\b|assignment|homework|\bhw\b|grade|"
                   r"quiz|exam|course|class(es)?\b|syllabus|announcement|\blab\b",
    "outlook": r"e-?mail|\bmail\b|inbox|outlook|calendar|\bcal\b|meeting|"
               r"schedule|invite|\bprof\b|professor",
    "google": r"calendar|\bcal\b|schedule|meeting|event|busy|free (at|on|"
              r"tomorrow|today)",
}


def asks_for(service: str, request: str) -> bool:
    rx = ASKS.get(service)
    return bool(rx and re.search(rx, str(request or ""), re.I))


def ever_connected(person_id: str, service: str) -> bool:
    """Was this account ever signed in here (token / profile left behind)?"""
    from ._cap_browser import data_root
    root = os.path.join(data_root(), person_id)
    if service in ("brightspace", "outlook-web"):
        svc = "outlook" if service == "outlook-web" else service
        d = os.path.join(root, "browser", svc)
        if any(os.path.exists(os.path.join(d, m))
               for m in (".donna_login_ok", ".donna_ever_ok")):
            return True
        # The MCP engine keeps its session under brightspace_mcp/ (or the
        # legacy brightspace_rohan/ of an imported older install).
        if service == "brightspace":
            return any(os.path.exists(os.path.join(root, sub, ".donna_login_ok"))
                       for sub in ("brightspace_mcp", "brightspace_rohan"))
        return False
    if service == "outlook":
        return os.path.exists(os.path.join(root, "tokens", "msgraph.json")) \
            or ever_connected(person_id, "outlook-web")
    if service == "google":
        return os.path.exists(os.path.join(root, "tokens", "google.json"))
    return False


class SignInManager:
    def __init__(self, hub, runners: dict = None, creds: CredStore = None,
                 clock=time.time, code_wait=CODE_WAIT, creds_wait=CREDS_WAIT,
                 url_wait=URL_WAIT, push_wait=PUSH_WAIT,
                 remind_after=REMIND_AFTER):
        self.hub = hub
        self.runners = dict(runners or {})
        self.creds = creds or CredStore(hub)
        self.clock = clock
        self.waits = {"code": code_wait, "creds": creds_wait, "url": url_wait,
                      "push": push_wait, "ack": url_wait}
        self.remind_after = remind_after
        self._flows: dict = {}
        self._failed: dict = {}
        self._ever = None           # tests: fn(person_id, service) -> bool
        self.ack_window = 180       # "done" after a finished sign-in: swallowed
        self._lock = threading.RLock()

    # -------------------------------------------------- public API
    def needed(self, person_id: str, service: str, request: str = "",
               detail: str = "", force: bool = False) -> str:
        """An integration is signed out. Start (or join) its sign-in and
        return what the chat model should know. A service that was never
        connected is only set up when the request is about it (or `force`:
        they asked / said yes) — no login nagging for a side lookup."""
        service = "outlook" if service == "outlook-web" else service
        label = LABELS.get(service, service)
        request = request or self._current_request(person_id)
        if not force and not self.ever_connected(person_id, service) \
                and not asks_for(service, request):
            return (f"{label} isn't connected for them yet (never set up). "
                    f"Skip it for this request and don't mention it unless "
                    f"they asked about {label}. If they want it connected, "
                    f"call sign_in with service '{service}' — the sign-in "
                    "helper then texts them for what it needs.")
        with self._lock:
            f = self._flows.get((person_id, service))
            if f and f.state in ("starting", "waiting", "working"):
                if request and request not in f.requests:
                    f.requests.append(request)
                return (f"Still signing in to {label} (waiting on them for "
                        f"their {WHAT.get(f.expect, 'sign-in')}). Their request "
                        "is queued and will be finished right after. Say so in "
                        "a few words; don't retry now, and don't ask for codes "
                        "or passwords yourself.")
            last_fail = self._failed.get((person_id, service), 0)
            if self.clock() - last_fail < RETRY_COOLDOWN:
                return (f"Signing in to {label} just failed. Tell them you "
                        "couldn't get in right now and to ask again in a few "
                        "minutes.")
            f = Flow(person_id, service, [request] if request else [])
            f.detail = detail
            self._flows[(person_id, service)] = f
        f.thread = threading.Thread(target=self._run, args=(f,), daemon=True,
                                    name=f"signin-{person_id}-{service}")
        f.thread.start()
        return (f"SIGNED OUT: {label} needs a fresh sign-in. The sign-in "
                "helper is on it and is texting them itself right now (it "
                "says it's signing in and asks for any code/login). So don't "
                "mention the sign-in, don't retry this tool, and don't ask "
                "for codes or passwords. Their request is queued: you'll be "
                "asked to finish it once it's in. If nothing else in their "
                f"message needs an answer, reply exactly {SILENT}.")

    def ever_connected(self, person_id: str, service: str) -> bool:
        fn = self._ever or ever_connected
        try:
            return bool(fn(person_id, service))
        except Exception:
            return False

    def shutdown(self) -> None:
        """Cancel every sign-in in progress (the daemon is stopping)."""
        self._closed = True
        with self._lock:
            for f in self._flows.values():
                f.cancelled = True

    def pending(self, person_id: str) -> list:
        with self._lock:
            return [{"service": f.service, "label": f.label,
                     "waiting_for": WHAT.get(f.expect, "") if f.expect else "",
                     "since": f.started, "requests": list(f.requests)}
                    for (pid, _s), f in self._flows.items()
                    if pid == person_id and f.state in ("starting", "waiting",
                                                         "working")]

    def _just_done(self, f: Flow) -> bool:
        return f.state == "done" and self.clock() - f.finished < self.ack_window

    def wants_reply(self, person_id: str) -> bool:
        with self._lock:
            return any(pid == person_id and (
                (f.expect and f.state == "waiting") or self._just_done(f))
                for (pid, _s), f in self._flows.items())

    def offer(self, person_id: str, text: str) -> tuple:
        """(consumed, masked_text). Consumed texts go to the waiting sign-in
        and never to the brain. A bare "done"/"ok" right after a sign-in
        finished is swallowed too: the finished request is already being
        answered."""
        with self._lock:
            flows = [f for (pid, _s), f in self._flows.items()
                     if pid == person_id and f.expect and f.state == "waiting"]
            recent = [f for (pid, _s), f in self._flows.items()
                      if pid == person_id and self._just_done(f)]
        if recent and not flows and _ACK.match(str(text or "")):
            return True, str(text).strip()
        for f in sorted(flows, key=lambda f: -f.started):
            value, masked = match_reply(f.expect, text)
            if value is None:
                continue
            f.replies.put(value)
            return True, masked
        return False, None

    def wait(self, person_id: str, service: str, timeout: float = 30) -> str:
        """Test helper: block until that flow finished; its state."""
        end = time.time() + timeout
        while time.time() < end:
            f = self._flows.get((person_id, service))
            if f and f.state in ("done", "failed"):
                if f.thread:
                    f.thread.join(timeout=max(0.1, end - time.time()))
                return f.state
            time.sleep(0.02)
        f = self._flows.get((person_id, service))
        return f.state if f else "none"

    # -------------------------------------------------- runner helpers
    def say(self, flow: Flow, key: str, **kw) -> None:
        if getattr(self, "_closed", False):
            return
        try:
            self._say(flow, key, **kw)
        except Exception as e:
            log.warning("sign-in text to %s failed: %s", flow.person_id, e)

    def _say(self, flow: Flow, key: str, **kw) -> None:
        kb = self.hub.kb(flow.person_id)
        stats = kb.get("style_stats") or {}
        text = voice(stats, template(stats, key),
                     emoji_ok=not flow.emoji_used, label=flow.label, **kw)
        flow.emoji_used = True
        lock = getattr(self.hub, "_turn_locks", {}).get(flow.person_id)
        if lock is not None:
            with lock:          # after any brain turn in progress
                self.hub.send(flow.person_id, text)
        else:
            self.hub.send(flow.person_id, text)

    def ask(self, flow: Flow, expect: str, key: str | None, timeout=None,
            **kw):
        """Text the prompt (if any), then wait for a matching reply. Returns
        the value, or None on timeout (after one reminder). Raises Cancelled."""
        if flow.cancelled:
            raise Cancelled()
        while True:        # drop answers to an earlier question
            try:
                flow.replies.get_nowait()
            except queue.Empty:
                break
        if key:
            self.say(flow, key, **kw)
        return self.await_reply(flow, expect, timeout)

    def await_reply(self, flow: Flow, expect: str, timeout=None,
                    poll=None, remind: bool = True):
        """Wait for a reply of kind `expect`. `poll()` (if given) is called
        every second and ends the wait early when it returns non-None."""
        timeout = self.waits.get(expect, CODE_WAIT) if timeout is None \
            else timeout
        with self._lock:
            flow.expect, flow.state = expect, "waiting"
        start = self.clock()
        reminded = False
        try:
            while True:
                if flow.cancelled:
                    raise Cancelled()
                if poll is not None:
                    got = poll()
                    if got is not None:
                        return got
                try:
                    v = flow.replies.get(timeout=0.25 if poll is None else 1.0)
                except queue.Empty:
                    v = None
                if v == "__cancel__":
                    flow.cancelled = True
                    raise Cancelled()
                if v is not None:
                    return v
                waited = self.clock() - start
                if remind and not reminded and timeout > self.remind_after \
                        and waited >= self.remind_after:
                    reminded = True
                    self.say(flow, "remind", what=WHAT.get(expect, "reply"))
                if waited >= timeout:
                    return None
        finally:
            with self._lock:
                flow.expect = ""
                if flow.state == "waiting":
                    flow.state = "working"

    # -------------------------------------------------- the flow
    def _run(self, f: Flow) -> None:
        runner = self.runners.get(f.service) or DEFAULT_RUNNERS.get(f.service)
        ok, why = False, "no way to sign in"
        try:
            if runner is None:
                raise SetupNeeded(f"there's no sign-in route for {f.label}")
            f.state = "working"
            got = runner(self, f)
            ok, why = (got, "") if isinstance(got, bool) else got
        except Cancelled:
            ok, why = False, "cancelled"
        except SetupNeeded as e:
            ok, why = False, "setup"
            self.say(f, "setup", why=str(e))
        except TimeoutWait:
            ok, why = False, "timeout"
        except Exception as e:     # never let a sign-in crash the daemon
            log.warning("sign-in %s/%s failed: %s: %s", f.person_id,
                        f.service, type(e).__name__, str(e)[:200])
            ok, why = False, str(e)[:120] or type(e).__name__
        with self._lock:
            f.state = "done" if ok else "failed"
            f.finished = self.clock()
            f.expect = ""
            if not ok:
                self._failed[(f.person_id, f.service)] = self.clock()
        log.info("sign-in %s/%s: %s", f.person_id, f.service,
                 "ok" if ok else why)
        try:
            self.hub.kb(f.person_id).add_message(
                "event", f"Sign-in to {f.label}: "
                + ("done" if ok else f"not done ({why})"), kind="signin")
        except Exception:
            pass
        if ok:
            self._resume(f)
        elif why == "cancelled":
            self.say(f, "cancelled")
        elif why == "timeout":
            self.say(f, "gave_up")
        elif why not in ("setup",):
            self.say(f, "failed", why=_plain_reason(why))

    def _resume(self, f: Flow) -> None:
        reqs = [r for r in f.requests if r]
        if not reqs or not hasattr(self.hub, "event"):
            self.say(f, "back")
            return
        asks = " / ".join(f'"{r[:300]}"' for r in reqs[-3:])
        self.hub.event(
            f.person_id,
            f"You're signed back in to {f.label}. Now finish what they asked "
            f"before the sign-in: {asks}. Open by saying you're in, in a few "
            "words and in their style (e.g. 'ok I'm in' / 'In.'), then give "
            "the actual answer. Don't repeat anything already texted.",
            voice(self.hub.kb(f.person_id).get("style_stats") or {},
                  T["back"], label=f.label))

    def _current_request(self, person_id: str) -> str:
        fn = getattr(self.hub, "current_request", None)
        try:
            return (fn(person_id) if callable(fn) else "") or ""
        except Exception:
            return ""


class SetupNeeded(RuntimeError):
    pass


class TimeoutWait(RuntimeError):
    pass


def _plain_reason(why: str) -> str:
    w = why.lower()
    if "declin" in w or "denied" in w:
        return "the sign-in was declined"
    if "expired" in w:
        return "the code expired"
    return "something on their end didn't go through"


# ============================================================== runners
def run_graph(mgr: SignInManager, f: Flow, http=None, sleep=time.sleep):
    """Outlook: Microsoft device code by text; browser route if blocked."""
    from . import _cap_msgraph as ms
    kw = {"http": http} if http is not None else {}
    try:
        j = ms.device_start(f.person_id, **kw)
    except Exception as e:
        log.info("device code unavailable (%s); trying Outlook on the web", e)
        f.service = "outlook-web"
        return run_browser(mgr, f)
    mgr.say(f, "device", url=j.get("verification_uri"), code=j.get("user_code"))
    with mgr._lock:
        f.expect, f.state = "ack", "waiting"   # "done" texts are swallowed
    try:
        ms.device_poll(f.person_id, j, sleep=sleep,
                       should_stop=lambda: f.cancelled, **kw)
    except ms.GraphAuthError as e:
        if f.cancelled:
            raise Cancelled()
        if "expired" in str(e).lower():
            raise TimeoutWait(str(e))
        return False, str(e)
    finally:
        with mgr._lock:
            f.expect = ""
    return True


def run_google(mgr: SignInManager, f: Flow, http=None):
    from . import _cap_google as g
    try:
        start = g.phone_auth_start()
    except g.GoogleAuthError as e:
        raise SetupNeeded("the Google OAuth client file isn't on the Mac "
                          "(data/donna/google_client.json)") from e
    key = "google"
    for _ in range(MAX_TRIES):
        reply = mgr.ask(f, "url", key, url=start["url"])
        if reply is None:
            raise TimeoutWait("no link pasted")
        code = g.code_from_reply(reply, start["state"])
        if code:
            try:
                kw = {"http": http} if http is not None else {}
                g.phone_auth_finish(f.person_id, start, code, **kw)
                return True
            except g.GoogleAuthError as e:
                log.info("google exchange failed: %s", e)
        key = "google_again"
    return False, "the link didn't work"


# ---------------------------------------------------- browser (university SSO)
SNAPSHOT_JS = r"""() => {
  const vis = (e) => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  let n = 0; const inputs = [], buttons = [], checks = [];
  for (const e of document.querySelectorAll('input, textarea, select, button, a[role=button], [role=button]')) {
    if (!vis(e)) continue;
    const id = 'd' + (n++); e.setAttribute('data-donna-id', id);
    const tag = e.tagName.toLowerCase(); const type = (e.getAttribute('type') || '').toLowerCase();
    const lab = (e.labels && e.labels[0] ? e.labels[0].innerText : '') || e.getAttribute('aria-label') || e.getAttribute('placeholder') || '';
    if (tag === 'button' || type === 'submit' || type === 'button' || e.getAttribute('role') === 'button') {
      buttons.push({id, text: (e.innerText || e.value || lab || '').trim().slice(0, 80), type, name: e.name || '', elid: e.id || ''});
    } else if (type === 'checkbox') {
      checks.push({id, label: lab.trim().slice(0, 120) || (e.parentElement ? e.parentElement.innerText : '').trim().slice(0, 120), checked: e.checked, name: e.name || '', elid: e.id || ''});
    } else if (type !== 'hidden') {
      inputs.push({id, type: type || tag, name: e.name || '', elid: e.id || '', auto: e.getAttribute('autocomplete') || '', label: lab.trim().slice(0, 120), filled: !!e.value});
    }
  }
  return {url: location.href, title: document.title, text: (document.body ? document.body.innerText : '').slice(0, 3000), inputs, buttons, checks};
}"""

_USER = re.compile(r"user|login|email|loginfmt|j_username|netid|account|"
                   r"alias|identifier", re.I)
_CODEF = re.compile(r"otc|passcode|code|otp|token|verif|pin", re.I)
_BAD_CREDS = re.compile(r"incorrect (user ?name|password)|password (is|was) "
                        r"incorrect|invalid (user ?name|password|credentials)|"
                        r"authentication failed|couldn'?t sign you in|"
                        r"your account or password is incorrect|login failed",
                        re.I)
_BAD_CODE = re.compile(r"(incorrect|invalid|wrong|expired|didn'?t work)[^.]{0,30}"
                       r"(code|passcode)|(code|passcode)[^.]{0,20}(incorrect|"
                       r"invalid|wrong|expired|not valid)", re.I)
_PUSH = re.compile(r"duo push|push (sent|notification)|sent (a|you a) push|"
                   r"check (for a|your) (duo )?push|approve (the|this) "
                   r"(request|sign-?in)|waiting for (approval|you to approve)|"
                   r"verify it'?s you|pushed a login request", re.I)
_PUSH_CODE = re.compile(r"(enter|type) (this|the) (code|number)[^0-9]{0,60}"
                        r"(\d{2,6})|(\d{2,6})[^0-9]{0,40}(in|into) (the )?"
                        r"duo (mobile|app)", re.I)
_NUMBER = re.compile(r"enter the number shown|number matching|tap the number"
                     r"[^0-9]{0,40}(\d{2,3})", re.I)
_TRUST = re.compile(r"is this your device|trust (this )?browser|stay signed "
                    r"in|remember (me|this device|my device)|don'?t ask again|"
                    r"keep me signed in", re.I)
_YES = re.compile(r"^(yes|trust|yes, trust|yes, this is my device|remember|"
                  r"stay signed in|continue)", re.I)
_SUBMIT = re.compile(r"^(next|sign ?in|log ?in|submit|verify|continue|login|"
                     r"send|ok|confirm)\b", re.I)
_PASSCODE_OPT = re.compile(r"(enter a )?passcode|other options|use a passcode|"
                           r"enter code|other ways", re.I)


def classify(snap: dict, ok=lambda u: False) -> tuple:
    """(step, info) for a page snapshot. Steps: done, userpass, username,
    password, bad_creds, code, bad_code, push, push_code, number, trust, wait."""
    url = snap.get("url") or ""
    if ok(url):
        return "done", {}
    text = snap.get("text") or ""
    inputs = snap.get("inputs") or []
    pw = [i for i in inputs if i.get("type") == "password"]
    users = [i for i in inputs if i.get("type") in ("text", "email", "")
             and _USER.search(" ".join((i.get("name", ""), i.get("elid", ""),
                                        i.get("auto", ""), i.get("label", ""),
                                        i.get("type", ""))))]
    codes = [i for i in inputs if i.get("type") in ("text", "tel", "number")
             and (_CODEF.search(" ".join((i.get("name", ""), i.get("elid", ""),
                                          i.get("label", ""))))
                  or i.get("auto") == "one-time-code")]
    if pw:
        if _BAD_CREDS.search(text):
            return "bad_creds", {"password": pw[0], "user": (users or [None])[0]}
        return ("userpass" if users else "password"), {
            "password": pw[0], "user": (users or [None])[0]}
    if codes:
        if _BAD_CODE.search(text):
            return "bad_code", {"input": codes[0]}
        return "code", {"input": codes[0]}
    if users and not codes:
        if _BAD_CREDS.search(text):
            return "bad_creds", {"user": users[0]}
        return "username", {"user": users[0]}
    m = _NUMBER.search(text)
    if m and m.group(1):
        return "number", {"code": m.group(1)}
    m = _PUSH_CODE.search(text)
    if m:
        return "push_code", {"code": m.group(4) or m.group(5)}
    if _TRUST.search(text) and snap.get("buttons"):
        return "trust", {}
    if _PUSH.search(text):
        return "push", {}
    lone = [i for i in inputs if i.get("type") in ("text", "tel", "number")]
    if len(lone) == 1 and re.search(r"verification|one-?time|code", text, re.I):
        return ("bad_code" if _BAD_CODE.search(text) else "code"), \
            {"input": lone[0]}
    return "wait", {}


def _sel(item) -> str:
    return f'[data-donna-id="{item["id"]}"]'


class BrowserDriver:
    """Drives one page (any object with .url/.goto/.evaluate/.fill/.click/
    .press/.wait_for_timeout, i.e. a Playwright Page or a test fake) through
    a login, asking the person through the manager when needed."""

    def __init__(self, mgr: SignInManager, flow: Flow, page, ok,
                 max_secs: float = 20 * 60, step_pause_ms: int = 1500):
        self.mgr, self.f, self.page, self.ok = mgr, flow, page, ok
        self.max_secs, self.pause = max_secs, step_pause_ms
        self.code_tries = self.cred_tries = 0
        self.pushed = False
        self.asked_passcode = False

    def snap(self) -> dict:
        for _ in range(5):
            try:
                return self.page.evaluate(SNAPSHOT_JS)
            except Exception:
                self.page.wait_for_timeout(1000)   # navigating
        return {"url": getattr(self.page, "url", ""), "text": "",
                "inputs": [], "buttons": []}

    def _submit(self, near=None):
        snap = self.snap()
        btns = [b for b in snap.get("buttons") or []
                if b.get("type") == "submit" or _SUBMIT.search(b.get("text", ""))
                or b.get("elid") in ("idSIButton9",)]
        if btns:
            self.page.click(_sel(btns[0]))
        elif near is not None:
            self.page.press(_sel(near), "Enter")

    def _creds(self):
        got = self.mgr.creds.get(self.f.person_id)
        if got:
            return got
        v = self.mgr.ask(self.f, "creds", "creds" if not self.cred_tries
                         else "creds_again")
        if v is None:
            raise TimeoutWait("no login")
        self.mgr.creds.set(self.f.person_id, v[0], v[1])
        return v

    def run(self) -> bool:
        start = time.time()
        unchanged = 0
        last = None
        while time.time() - start < self.max_secs:
            if self.f.cancelled:
                raise Cancelled()
            snap = self.snap()
            step, info = classify(snap, self.ok)
            log.info("sign-in %s/%s: %s (%s)", self.f.person_id,
                     self.f.service, step, (snap.get("url") or "")[:80])
            if step == "done":
                return True
            key = (step, snap.get("url"), len(snap.get("inputs") or []))
            unchanged = unchanged + 1 if key == last and step == "wait" else 0
            last = key
            if unchanged > 40:
                return False, "the login page got stuck"
            if step in ("userpass", "username", "password", "bad_creds"):
                if step == "bad_creds":
                    self.cred_tries += 1
                    self.mgr.creds.forget(self.f.person_id)
                    if self.cred_tries >= MAX_TRIES:
                        return False, "The school kept rejecting the login"
                user, pw = self._creds()
                if info.get("user") is not None:
                    self.page.fill(_sel(info["user"]), user)
                if info.get("password") is not None:
                    self.page.fill(_sel(info["password"]), pw)
                self._submit(info.get("password") or info.get("user"))
            elif step in ("code", "bad_code"):
                if self.code_tries >= MAX_TRIES:
                    return False, "the codes kept failing"
                key_ = "code_again" if self.code_tries else (
                    None if self.asked_passcode else "code")
                self.asked_passcode = False
                v = self.mgr.ask(self.f, "code", key_)
                if v is None:
                    raise TimeoutWait("no code")
                if v == "__ack__":
                    continue
                self.page.fill(_sel(info["input"]), v)
                self._submit(info["input"])
                self.code_tries += 1
            elif step in ("push", "push_code", "number"):
                v = self._wait_push(step, info)
                if v is None:
                    raise TimeoutWait("no Duo approval")
            elif step == "trust":
                for c in snap.get("checks") or []:
                    if not c.get("checked") and _TRUST.search(c.get("label", "")
                                                              + " don't show"):
                        self.page.click(_sel(c))
                btns = snap.get("buttons") or []
                yes = [b for b in btns if _YES.search(b.get("text", ""))] or \
                    [b for b in btns if b.get("elid") == "idSIButton9"]
                if yes:
                    self.page.click(_sel(yes[0]))
                else:
                    self._submit()
            self.page.wait_for_timeout(self.pause)
        return False, "the login took too long"

    def _wait_push(self, step, info):
        """Tell them once, then wait for the page to move on. A passcode they
        text instead is entered through Duo's 'Other options'."""
        if not self.pushed:
            self.pushed = True
            self.mgr.say(self.f, {"push": "push", "push_code": "push_code",
                                  "number": "number"}[step],
                         code=info.get("code", ""))

        def moved():
            s = self.snap()
            st, _ = classify(s, self.ok)
            return st if st not in ("push", "push_code", "number", "wait") \
                else None
        v = self.mgr.await_reply(self.f, "push", self.mgr.waits["push"],
                                 poll=moved, remind=False)
        if v is None:
            self.pushed = False
            opt = [b for b in self.snap().get("buttons") or []
                   if _PASSCODE_OPT.search(b.get("text", ""))]
            if opt:
                self.page.click(_sel(opt[0]))
                self.asked_passcode = True
                self.mgr.say(self.f, "push_passcode")
                return "passcode"
            return None
        if v in ("__ack__",):
            return v
        if isinstance(v, str) and v not in ("code", "bad_code") and \
                re.fullmatch(r"[\w-]{3,10}", v):
            # They texted a passcode: switch Duo to passcode entry.
            opt = [b for b in self.snap().get("buttons") or []
                   if _PASSCODE_OPT.search(b.get("text", ""))]
            if opt:
                self.page.click(_sel(opt[0]))
                self.page.wait_for_timeout(self.pause)
                s = self.snap()
                st, inf = classify(s, self.ok)
                if st == "code":
                    self.page.fill(_sel(inf["input"]), v)
                    self._submit(inf["input"])
        return v


def run_browser(mgr: SignInManager, f: Flow, opener=None, services=None):
    """Brightspace / Outlook-on-the-web: headless profile through university SSO."""
    from . import _cap_browser as cb
    services = services or cb.SERVICES
    svc = "outlook" if f.service == "outlook-web" else f.service
    spec = services[svc]
    opener = opener or cb.open_context
    with opener(f.person_id, svc) as ctx:
        page = ctx.new_page() if hasattr(ctx, "new_page") else ctx
        page.goto(spec["url"], wait_until="domcontentloaded", timeout=60000)
        got = BrowserDriver(mgr, f, page, spec["ok"]).run()
    ok = got is True or (isinstance(got, tuple) and got[0])
    if ok:
        try:
            cb._mark_login(f.person_id, svc, True)
        except Exception:
            pass
    return got


def run_brightspace(mgr, f):
    """Brightspace sign-in. With the MCP engine on (see _cap_brightspace_mcp.
    engine), use brightspace-mcp-server and its SMS-code flow; otherwise
    the built-in headless browser."""
    try:
        from ._cap_brightspace_mcp import engine, run_brightspace_mcp
    except ImportError:
        engine = None
    if engine is not None and engine() == "mcp":
        return run_brightspace_mcp(mgr, f)
    return run_browser(mgr, f)


DEFAULT_RUNNERS = {"outlook": run_graph, "google": run_google,
                   "brightspace": run_brightspace, "outlook-web": run_browser}


def service_for(exc) -> str | None:
    """Which service an auth exception is about (None: not an auth error)."""
    svc = getattr(exc, "service", None)
    if svc:
        return svc
    name = type(exc).__name__
    if name == "GraphAuthError":
        return "outlook"
    if name == "GoogleAuthError":
        if "client missing" in str(exc).lower():
            return None           # setup problem, not a sign-in
        return "google"
    return None
