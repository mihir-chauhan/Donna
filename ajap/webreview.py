"""The review page: read, edit and approve a filled application from a phone.

Served from this Mac, bound to 127.0.0.1 and — when Tailscale is up — the Mac's
private 100.x tailnet address. Never 0.0.0.0: the page shows EEO answers and a
home address, so it is only ever reachable from the user's own devices.

Security, in the order a request meets it:

  * **Host check** on every request (DNS-rebinding defence): the Host header
    must name loopback, the tailnet address/MagicDNS name, or the configured
    base URL's host.
  * **Login.** A password, stored as an scrypt hash (pbkdf2 where OpenSSL lacks
    scrypt), compared in constant time; five failures a minute per client IP and
    the next attempt is refused. The emailed link's token alone is not enough —
    an unauthenticated request for it is sent to the login page.
  * **Sessions** live in the database (`web_sessions`); the cookie carries the
    session token plus an HMAC keyed on the password hash, so changing the
    password signs every existing session out. HttpOnly, SameSite=Strict, and
    Secure when the page is served over https.
  * **Every POST** needs a per-session CSRF token and a matching Origin (or
    Referer) — belt and braces on top of SameSite.
  * **Output** is html.escape'd throughout; there is no JavaScript at all, and
    the CSP says so (default-src 'none', inline styles only), with framing
    forbidden and no Referer sent.

Two people on one Mac (people.Household) share this one server and port, and
nothing else: each has their own password, database, sessions and signing key
(derived from *their* password hash and id). The login page asks who you are;
a session belongs to one person, and every path carries whose page it is —
/p/<person id>/ and /p/<person id>/app/<token>. A request for someone else's
path is treated exactly like a signed-out one, and a token is only ever looked
up in the signed-in person's own database, so no route can show or change
another person's applications, codes or sign-ins. Failed logins are limited
per person and client IP. The single implicit person (no data/people.json)
keeps the unprefixed paths (/ and /app/<token>) and a password-only login
page; a multi-person server still answers those paths, for person 1.

What the page writes back is exactly what the controller acts on: Approve saves
the edited answers (changed ones become source "user", no longer flagged) and
cover letter, then review_state "approved"; Request changes saves the edits and
review_state "changes_requested" with the note; Skip marks the listing skipped.
Every answer you edit is saved to Q&A memory under its question (and marked
remember), so a refill, a redo and every later form asking the same thing use
it instead of generating one; the "Remember for future questions like this"
box also saves an answer you left as it was.

Jobs that need the user at the Mac (a CAPTCHA, a verification code, a failed
sign-in or submit) get two choices, each a POST — the emailed links open a
confirm page first, because nothing may change state on a GET:
  * "I'm at the Mac now"     -> presence "at_mac" (the controller brings the
                                tab to the front and waits; Continue resolves
                                the blockers, which is what it waits for)
  * "Not now — come back later" -> presence "later" (the job moves to Later;
                                "Pick it up" clears presence and puts it at the
                                front of the queue so it is reopened).

A sign-in step the site wants (an emailed or texted code, an authenticator
code, a password, a security answer) gets its own small form, anchored at
#auth-<item id> so the email can link straight to it. What is sent there is
stored for the controller (remoteauth.provide_*), which enters it within
seconds; a password goes to the credential store only and is never rendered
back, logged or emailed. While it is being entered the page refreshes itself
(a meta refresh — there is still no JavaScript) to show the site's verdict.

`grouped()` sorts everything waiting on the user into the groups the index
page, the app's Review screen and the digest email all show.
"""
from __future__ import annotations


import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import parse_qs, quote, urlsplit

from . import people, remoteauth, tailscale
from .db import Store

log = logging.getLogger("ajap.webreview")

COOKIE = "ajap_review"
SESSION_SECS = 7 * 86400
MAX_BODY = 2 * 1024 * 1024
MIN_PASSWORD = 8
LOGIN_FAILS_PER_MIN = 5

BLOCKER_KINDS = {"blocker", *remoteauth.AUTH_KINDS}
# Information for you (a ticked agreement, a closest-match pick), not a
# question: shown as a note, never with an answer box.
NOTE_KINDS = {"note"}
EDITABLE_STATES = {"pending", "changes_requested", "failed"}
FINAL_STATES = {"submitting", "submitted"}
# Answers with these sources are not questions worth remembering: a profile
# field is edited in the profile, and the others are generated per job.
NOT_REMEMBERED = {"profile", "cover_letter", "account", "page"}

SOURCE_LABELS = {"profile": "Profile", "qa": "Saved answer",
                 "model": "AI-written", "closest": "Closest match",
                 "cover_letter": "Cover letter", "account": "Account",
                 "page": "Already on the page",
                 "user": "You"}
# The legend shown beside every recap: what each source badge means.
SOURCE_HELP = (
    ("Profile", "from your profile"),
    ("Saved answer", "an answer you told AJAP to remember"),
    ("AI-written", "written by Claude — check it"),
    ("Closest match", "the nearest dropdown option — check it"),
    ("Cover letter", "the cover letter written for this job"),
    ("Already on the page", "the form showed this value; AJAP left it"),
    ("You", "you changed it"),
)

# Where each application appears, in the order every view lists them.
GROUPS = (
    ("review", "Needs your review"),
    ("at_mac", "Needs you at the Mac"),
    ("changes", "Changes being made"),
    ("approved", "Approved — submitting"),
    ("later", "Later"),
    ("submitted", "Submitted (recent)"),
)
GROUP_TITLES = dict(GROUPS)
#: Groups that are waiting on the user (the rest are for information).
WAITING_GROUPS = ("review", "at_mac", "later")
#: Listing statuses whose application is no longer in play.
_DONE_STATUSES = {"queued", "skipped", "filtered", "applied", "archived",
                  "deleted"}
BLOCKER_BADGES = {**remoteauth.BADGES, "blocker": "Blocked",
                  "submit_failed": "Submit failed"}
# Seconds between reloads while AJAP enters something you sent.
AUTH_REFRESH_SECS = 4
# Presence actions (POST /app/<token> with action=...), and the paths of the
# confirm pages the emailed links open.
PRESENCE_PATHS = {"at_mac": "at-mac", "later": "later"}

_ID = r"[A-Za-z0-9_-]{1,64}"
_ID_RE = re.compile(rf"^{_ID}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,100}$")
# A person's pages: /p/<id> followed by the path a single person would use.
_PERSON_PATH_RE = re.compile(rf"^/p/({_ID})(/.*)?$")
_NEXT_RE = re.compile(rf"^(?:/p/{_ID})?"
                      r"/(?:app/[A-Za-z0-9_-]{16,100}(?:/(?:at-mac|later))?)?$")
PACKET_SUFFIX = "/packet.pdf"
_CONFIRM_RE = re.compile(r"^/app/([A-Za-z0-9_-]{16,100})/(at-mac|later)$")

FLASH = {
    "saved": "Edits saved.",
    "approved": "Approved. AJAP will submit it on the Mac.",
    "changes": "Changes requested. AJAP will revise it and email you again.",
    "redo": "Sent back to be filled again from the start, with your note as "
            "a hint. You will get the new packet.",
    "skipped": "Skipped. This job will not be applied to.",
    "need_note": "Write a note saying what to change first.",
    "stale": "This application changed since you opened it. Nothing was "
             "saved - check it again below.",
    "locked": "This application can no longer be changed.",
    "at_mac": "AJAP will bring this job's tab to the front on the Mac. Handle "
              "it there, then press Continue.",
    "later": "Moved to Later. AJAP carries on with other jobs; pick this one "
             "up whenever you are ready.",
    "picked_up": "Back at the front of the queue. AJAP will reopen it.",
    "continued": "Thanks. AJAP carries on with this application.",
    "code_sent": "Got it. AJAP is entering it on the Mac now; this page "
                 "shows the result in a few seconds.",
    "login_sent": "Got it. AJAP is signing in on the Mac now; this page shows "
                  "the result in a few seconds.",
    "resend": "AJAP will press the site's Resend button. Watch for the new "
              "code.",
    "auth_empty": "Fill that in first.",
    "auth_invalid": "That does not look like a code - check it and try again.",
    "auth_gone": "That step is no longer waiting - reload to see where the "
                 "application is.",
}
AUTH_ACTIONS = ("auth_code", "auth_login", "auth_resend")


# ------------------------------------------------------------------ passwords

def hash_password(plain: str) -> str:
    salt = secrets.token_bytes(16)
    try:
        digest = hashlib.scrypt(plain.encode(), salt=salt, n=2 ** 14, r=8, p=1,
                                dklen=32)
        return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"
    except (AttributeError, ValueError):   # OpenSSL built without scrypt
        digest = hashlib.pbkdf2_hmac("sha256", plain.encode(), salt, 600_000)
        return f"pbkdf2_sha256$600000${salt.hex()}${digest.hex()}"


def verify_password(plain: str, stored: str) -> bool:
    try:
        parts = (stored or "").split("$")
        if parts[0] == "scrypt" and len(parts) == 6:
            n, r, p = (int(x) for x in parts[1:4])
            salt, want = bytes.fromhex(parts[4]), bytes.fromhex(parts[5])
            got = hashlib.scrypt(plain.encode(), salt=salt, n=n, r=r, p=p,
                                 dklen=len(want))
        elif parts[0] == "pbkdf2_sha256" and len(parts) == 4:
            salt, want = bytes.fromhex(parts[2]), bytes.fromhex(parts[3])
            got = hashlib.pbkdf2_hmac("sha256", plain.encode(), salt,
                                      int(parts[1]))
        else:
            return False
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(got, want)


def set_password(cfg, plain: str) -> None:
    """Store the review-page password (hashed) in the config and save it.

    Raises ValueError for a password shorter than MIN_PASSWORD characters.
    Changing it signs out every existing session. A per-person config saves
    the hash to that person's people.json entry (AppConfig.save), which a
    server built from a Household re-reads on its next request; a password
    kept in config.json (no people.json) needs the server restarted, as the
    app does after setting one.
    """
    if len(plain or "") < MIN_PASSWORD:
        raise ValueError(f"use at least {MIN_PASSWORD} characters")
    cfg.review_password_hash = hash_password(plain)
    cfg.save()


# ------------------------------------------------------------------ URLs

def base_url(cfg) -> str:
    """Where the page is reached from other devices: configured, tailnet, local."""
    if (cfg.review_base_url or "").strip():
        return cfg.review_base_url.strip().rstrip("/")
    ts = tailscale.status()
    host = ts.get("dns_name") or ts.get("ip") or "127.0.0.1"
    return f"http://{host}:{cfg.review_port}"


def person_prefix(cfg) -> str:
    """"/p/<person id>" for a person's pages; "" for the single implicit
    person (no data/people.json), whose links stay exactly as they were."""
    pid = getattr(cfg, "person_id", "") or ""
    if not _ID_RE.match(pid):
        return ""
    if pid == people.PRIMARY_ID and not os.path.exists(people.registry_path()):
        return ""
    return f"/p/{pid}"


def home_url(cfg) -> str:
    """The person's index page (everything waiting on them)."""
    return f"{base_url(cfg)}{person_prefix(cfg)}/"


def review_url(cfg, token: str) -> str:
    return f"{base_url(cfg)}{person_prefix(cfg)}/app/{token}"


def auth_url(cfg, token: str, item_id) -> str:
    """The emailed link straight to one sign-in step's form."""
    return f"{review_url(cfg, token)}#auth-{item_id}"


def presence_url(cfg, token: str, presence: str) -> str:
    """The emailed link for "I'm at the Mac now" / "Not now" (a confirm page)."""
    return f"{review_url(cfg, token)}/{PRESENCE_PATHS[presence]}"


# ------------------------------------------------------------------ grouping

def blockers_for(store, listing: dict, app: dict) -> list:
    """What needs the user at the Mac for this job, as review-item dicts.

    The recorded blocker items; failing those, a failed submit, or a job
    parked with only a reason (and nothing else recorded) — so a job that
    needs you never looks like one that is merely waiting for approval.
    """
    lid = listing.get("id") or (app or {}).get("listing_id")
    items = store.review_items(lid) if lid else []
    blockers = [i for i in items
                if i.get("kind") in BLOCKER_KINDS and not i.get("resolved")]
    if blockers:
        return blockers
    reason = listing.get("status_reason") or ""
    if (app or {}).get("review_state") == "failed":
        return [{"kind": "submit_failed", "context": "",
                 "question": "Submitting failed" + (": " + reason
                                                    if reason else "")}]
    if listing.get("status") == "needs_review" and not items and reason:
        return [{"kind": "blocker", "question": reason, "context": ""}]
    return []


def group_of(listing: dict, app: dict, blockers: list) -> str:
    """The GROUPS key for one application still in play."""
    app = app or {}
    state = app.get("review_state") or "none"
    if state == "submitted":
        return "submitted"
    if blockers:
        return "later" if app.get("presence") == "later" else "at_mac"
    if state == "changes_requested":
        return "changes"
    if state in ("approved", "submitting"):
        return "approved"
    return "review"


def _badge(group: str, app: dict, blockers: list) -> str:
    if group in ("at_mac", "later"):
        return BLOCKER_BADGES.get(blockers[0].get("kind"), "Needs you")
    if group == "approved":
        return "Submitting" if app.get("review_state") == "submitting" \
            else "Approved"
    return {"review": "Ready", "changes": "Revising",
            "submitted": "Submitted"}.get(group, "")


def grouped(store, recent_days: float = 7) -> list:
    """[(key, title, [entry])] for every group, in GROUPS order.

    An entry is {listing, application, blockers, group, badge, when}. Every
    entry has an application record (created here when a parked job has none
    yet), because every row links to its review page by the record's token.
    Submitted applications are listed for `recent_days` after submission.
    """
    ids = [r["id"] for r in store.listings_by_status("awaiting_approval",
                                                     "needs_review")]
    for app in store.applications_in_state(
            "pending", "changes_requested", "approved", "submitting",
            "failed", "submitted"):
        if app["listing_id"] not in ids:
            ids.append(app["listing_id"])
    cutoff = time.time() - recent_days * 86400
    groups = {key: [] for key, _t in GROUPS}
    for lid in ids:
        listing = store.get_listing(lid)
        if listing is None:
            continue
        app = store.application(lid) or store.save_application(lid)
        state = app.get("review_state") or "none"
        if listing.get("archived_at"):
            continue                          # archived: out of every list
        if state == "submitted":
            if (app.get("submitted_at") or 0) < cutoff:
                continue
        elif listing.get("status") in _DONE_STATUSES:
            continue
        blockers = blockers_for(store, listing, app)
        group = group_of(listing, app, blockers)
        when = (app.get("submitted_at") if group == "submitted"
                else app.get("updated_at")) or listing.get("discovered_at")
        groups[group].append({"listing": listing, "application": app,
                              "blockers": blockers, "group": group,
                              "badge": _badge(group, app, blockers),
                              "when": when or 0})
    for key, entries in groups.items():
        entries.sort(key=lambda e: -e["when"])
    return [(key, title, groups[key]) for key, title in GROUPS]


def when_text(epoch) -> str:
    """'just now', '5 min ago', '3 h ago', 'yesterday', 'Sep 12'."""
    if not epoch:
        return ""
    age = time.time() - float(epoch)
    if age < 60:
        return "just now"
    if age < 3600:
        return f"{int(age // 60)} min ago"
    if age < 86400:
        return f"{int(age // 3600)} h ago"
    if age < 2 * 86400:
        return "yesterday"
    return time.strftime("%b %d", time.localtime(float(epoch)))


def answer_page(answer: dict) -> int | None:
    """The form page an answer is on, when the filler recorded it."""
    field_ = answer.get("field")
    page = field_.get("page") if isinstance(field_, dict) else None
    try:
        return int(page) if page is not None else None
    except (TypeError, ValueError):
        return None


def can_remember(answer: dict) -> bool:
    """Whether an answer gets the "Remember for future questions" toggle.

    Flagged answers, ones you changed, and ones already remembered — but not
    profile facts (edit those in the profile) or per-job text.
    """
    if answer.get("source") in NOT_REMEMBERED:
        return False
    if not (answer.get("label") or "").strip():
        return False
    return bool(answer.get("flagged") or answer.get("remember")
                or answer.get("source") == "user")


# ------------------------------------------------------------------ tokens

def _secret(cfg) -> bytes:
    # Keyed on the person's password hash, so a new password invalidates their
    # old cookies and CSRF tokens without any session bookkeeping — and one
    # person's key can never sign for another.
    person = (getattr(cfg, "person_id", "") or "").encode()
    return hashlib.sha256(b"ajap-review:" + person + b":"
                          + cfg.review_password_hash.encode()).digest()


def _sign(cfg, purpose: str, token: str) -> str:
    return hmac.new(_secret(cfg), f"{purpose}:{token}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def _same(given: str, expected: str) -> bool:
    """Constant-time compare that tolerates non-ASCII input from the client."""
    return hmac.compare_digest(given.encode("utf-8", "replace"),
                               expected.encode())


def _answers_sig(answers: list) -> str:
    """Fingerprint of what the page was rendered from, to catch stale posts."""
    raw = json.dumps([[a.get("label"), a.get("value")] for a in answers])
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class _RateLimiter:
    def __init__(self, limit: int, window: float = 60.0):
        self.limit, self.window = limit, window
        self._fails = defaultdict(deque)
        self._lock = threading.Lock()

    def blocked(self, key: str) -> bool:
        with self._lock:
            fails = self._fails[key]
            while fails and fails[0] < time.time() - self.window:
                fails.popleft()
            return len(fails) >= self.limit

    def fail(self, key: str) -> None:
        with self._lock:
            self._fails[key].append(time.time())

    def clear(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


# ------------------------------------------------------------------ HTML

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--text:#14161a;--muted:#667085;--line:#e3e6eb;
--accent:#2563eb;--accent-text:#fff;--warn-bg:#fff4e5;--warn:#9a4a00;
--flag-bg:#fff8db;--ok:#067647;--danger:#b42318;--input:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b21;
--text:#e7e9ee;--muted:#98a2b3;--line:#2a2f38;--accent:#4f8cff;
--warn-bg:#2d2112;--warn:#f5b870;--flag-bg:#2b2710;--ok:#47cd89;
--danger:#f97066;--input:#10131a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.5
-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
-webkit-text-size-adjust:100%}
main{max-width:760px;margin:0 auto;padding:16px 16px 120px}
header.top{display:flex;justify-content:space-between;align-items:center;
gap:12px;max-width:760px;margin:0 auto;padding:12px 16px 0}
header.top a{color:var(--muted);text-decoration:none;font-weight:600}
h1{font-size:1.4rem;line-height:1.25;margin:8px 0 2px}
h2{font-size:1.05rem;margin:28px 0 10px}
a{color:var(--accent)}
.muted{color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;
padding:14px 16px;margin:10px 0}
.list a.card{display:block;color:inherit;text-decoration:none}
.flash{background:var(--card);border-left:4px solid var(--accent);
padding:10px 14px;border-radius:8px;margin:12px 0}
.warn{background:var(--warn-bg);color:var(--warn);border-radius:12px;
padding:12px 16px;margin:12px 0}
.warn ul{margin:6px 0 0;padding-left:20px}
.pill{display:inline-block;font-size:.75rem;font-weight:600;padding:2px 8px;
border-radius:999px;border:1px solid var(--line);color:var(--muted);
vertical-align:middle}
.pill.model,.pill.closest{border-color:var(--warn);color:var(--warn)}
.pill.user{border-color:var(--ok);color:var(--ok)}
.req{color:var(--danger);font-weight:700}
.answer{padding:12px 14px;border-radius:12px;border:1px solid var(--line);
background:var(--card);margin:8px 0}
.answer.flagged{background:var(--flag-bg);border-color:var(--warn)}
.answer label{display:block;font-weight:600;margin-bottom:6px}
input[type=text],input[type=password],textarea{width:100%;font:inherit;
color:var(--text);background:var(--input);border:1px solid var(--line);
border-radius:10px;padding:10px 12px}
textarea{min-height:5.5em;resize:vertical}
textarea.letter{min-height:22em;line-height:1.55}
button{font:inherit;font-weight:600;border-radius:12px;padding:12px 16px;
border:1px solid var(--line);background:var(--card);color:var(--text);
cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);
color:var(--accent-text)}
button.danger{color:var(--danger)}
.bar{position:fixed;left:0;right:0;bottom:0;background:var(--card);
border-top:1px solid var(--line);padding:10px 16px
calc(10px + env(safe-area-inset-bottom))}
.bar .inner{max-width:760px;margin:0 auto;display:flex;flex-wrap:wrap;gap:8px}
.bar button{flex:1 1 30%}
.bar button.primary{flex:1 1 100%}
.login{max-width:380px;margin:12vh auto 0;padding:0 16px}
.login button{width:100%;margin-top:12px}
fieldset.people{border:0;padding:0;margin:0 0 12px}
fieldset.people legend{padding:0;margin-bottom:6px}
label.person{display:flex;align-items:center;gap:10px;padding:10px 12px;
margin:6px 0;border:1px solid var(--line);border-radius:10px;
background:var(--card);font-weight:600}
label.person input{width:20px;height:20px;margin:0}
label.person.off{color:var(--muted);font-weight:400}
dl.meta{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;margin:8px 0}
dl.meta dt{color:var(--muted)}
dl.meta dd{margin:0;overflow-wrap:anywhere}
.small{font-size:.85rem}
.list a.card.row{padding:12px 14px}
.pill.at_mac,.pill.later{border-color:var(--warn);color:var(--warn)}
.pill.review{border-color:var(--accent);color:var(--accent)}
.pill.submitted,.pill.approved{border-color:var(--ok);color:var(--ok)}
.warn form.actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.warn p{margin:8px 0 0}
label.remember{display:flex;align-items:center;gap:8px;font-weight:400;
margin:8px 0 0;color:var(--muted);font-size:.9rem}
label.remember input{width:20px;height:20px;margin:0}
details.legend{color:var(--muted);font-size:.9rem;margin:0 0 8px}
details.legend ul{list-style:none;padding:0;margin:6px 0 0}
details.legend li{margin:4px 0}
p.note{margin:0 0 6px;color:var(--warn);font-size:.9rem}
.auth{background:var(--card);border:1px solid var(--warn);border-radius:12px;
padding:12px 14px;margin:10px 0;color:var(--text)}
.auth h3{margin:0 0 2px;font-size:1rem}
.auth label{display:block;font-weight:600;margin:8px 0 4px}
.auth input.code{font-size:1.4rem;letter-spacing:.2em}
.auth .row{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.auth .row button{flex:1 1 40%}
.auth .error{color:var(--danger);margin:6px 0 0}
"""

CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")

esc = html.escape


@dataclass(frozen=True)
class _View:
    """Whose pages are being rendered: `prefix` goes before every link
    ("" or "/p/<id>"), and `name` is shown in the header when the server
    has more than one person."""
    prefix: str = ""
    name: str = ""


_SINGLE = _View()


def _page(title: str, body: str, signed_in: bool = False,
          csrf: str = "", refresh: str = "", view: _View = _SINGLE) -> str:
    """refresh: a path to reload to after AUTH_REFRESH_SECS, or ""."""
    reload_ = (f'<meta http-equiv="refresh" content="{AUTH_REFRESH_SECS};'
               f'url={esc(refresh, quote=True)}">' if refresh else "")
    nav = ""
    if signed_in:
        who = (f' <span class="muted">&middot;</span> <b class="who">'
               f'{esc(view.name)}</b>' if view.name else "")
        leave = "Switch person" if view.name else "Sign out"
        nav = (f'<header class="top"><span><a href="{esc(view.prefix)}/">'
               f'AJAP review</a>{who}</span>'
               f'<form method="post" action="/logout">'
               f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
               f'<button type="submit">{leave}</button></form></header>')
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,'
            f'initial-scale=1,viewport-fit=cover">'
            f'<meta name="referrer" content="no-referrer">{reload_}'
            f'<title>{esc(title)}</title><style>{CSS}</style></head>'
            f'<body>{nav}<main>{body}</main></body></html>')


def _flash(code: str) -> str:
    message = FLASH.get(code or "")
    return f'<div class="flash">{esc(message)}</div>' if message else ""


def _no_password_page() -> str:
    return _page("Set a password", (
        '<div class="login"><h1>Set a password first</h1>'
        '<p class="muted">Set a password in the AJAP app first '
        '(Settings &rarr; Review web page). Until then this page stays locked.</p>'
        '</div>'))


def _people_choice(choices: list, selected: str) -> str:
    """Radio buttons, one per person: [(id, name, has_password)]. Someone
    without a password is listed but cannot be chosen."""
    rows = []
    for pid, name, ready in choices:
        if ready:
            checked = " checked" if pid == selected else ""
            rows.append(f'<label class="person"><input type="radio" '
                        f'name="person" value="{esc(pid)}" required{checked}> '
                        f'{esc(name)}</label>')
        else:
            rows.append(f'<label class="person off"><input type="radio" '
                        f'name="person" value="{esc(pid)}" disabled> '
                        f'{esc(name)} <span class="small">&mdash; set a '
                        f'password in the app</span></label>')
    return ('<fieldset class="people"><legend class="muted">Who are you?'
            '</legend>' + "".join(rows) + '</fieldset>')


def _login_page(next_path: str, error: str = "", choices: list = None,
                selected: str = "") -> str:
    """choices: [(id, name, has_password)] when the server has several
    people (see _people_choice); None for the password-only page."""
    err = f'<div class="warn">{esc(error)}</div>' if error else ""
    who = _people_choice(choices, selected) if choices else ""
    return _page("Sign in", (
        f'<div class="login"><h1>AJAP review</h1>{err}'
        f'<form method="post" action="/login">'
        f'<input type="hidden" name="next" value="{esc(next_path)}">{who}'
        f'<label for="pw" class="muted">Password</label>'
        f'<input id="pw" type="password" name="password" autocomplete='
        f'"current-password" autofocus required>'
        f'<button class="primary" type="submit">Sign in</button></form></div>'))


def _index_page(store, csrf: str, recent_days: float = 7,
                view: _View = _SINGLE) -> str:
    def row(entry: dict) -> str:
        listing, app = entry["listing"], entry["application"]
        answers = app.get("answers") or []
        flagged = sum(1 for a in answers if a.get("flagged"))
        detail = (f'{flagged} to check' if flagged and entry["group"]
                  in ("review", "changes") else "")
        if entry["blockers"]:
            detail = entry["blockers"][0].get("question") or ""
        return (f'<a class="card row" href="{esc(view.prefix)}/app/'
                f'{esc(app["review_token"])}">'
                f'<span class="pill {esc(entry["group"])}">'
                f'{esc(entry["badge"])}</span> '
                f'<b>{esc(listing.get("company") or "?")}</b> &middot; '
                f'{esc(listing.get("title") or "")}<br>'
                f'<span class="muted">{esc(when_text(entry["when"]))}'
                f'{" &middot; " + esc(detail) if detail else ""}</span></a>')

    sections = []
    groups = grouped(store, recent_days)
    if not any(entries for key, _t, entries in groups
               if key in WAITING_GROUPS):
        sections.append('<p class="muted">Nothing is waiting for you.</p>')
    for key, title, entries in groups:
        if not entries and key != "review":
            continue
        sections.append(f'<h2>{esc(title)} <span class="muted">'
                        f'({len(entries)})</span></h2>')
        if key == "submitted":
            sections.append(f'<p class="muted small">Recaps are kept '
                            f'{recent_days:g} days after submitting, then '
                            f'deleted.</p>')
        sections.append("".join(map(row, entries))
                        or '<p class="muted">Nothing to review.</p>')
    return _page("AJAP review", '<div class="list">' + "".join(sections)
                 + "</div>", signed_in=True, csrf=csrf, view=view)


def _confirm_page(app: dict, listing: dict, presence: str, csrf: str,
                  view: _View = _SINGLE) -> str:
    """What an emailed presence link opens: a question, answered by POST."""
    title, text, button = {
        "at_mac": ("I'm at the Mac now",
                   "AJAP will bring this job's browser tab to the front and "
                   "wait while you handle it there.",
                   "Yes, I'm at the Mac"),
        "later": ("Not now — come back later",
                  "This job moves to Later and AJAP carries on with others. "
                  "Its tab may be closed; picking it up reopens it.",
                  "Move it to Later"),
    }[presence]
    page = f'{esc(view.prefix)}/app/{esc(app["review_token"])}'
    return _page(title, (
        f'<p class="muted" style="margin:0">'
        f'{esc(listing.get("company") or "")}</p>'
        f'<h1>{esc(listing.get("title") or "Application")}</h1>'
        f'<p>{esc(text)}</p>'
        f'<form method="post" action="{page}">'
        f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
        f'<button class="primary" name="action" value="{esc(presence)}">'
        f'{esc(button)}</button></form>'
        f'<p><a href="{page}">Open the full recap instead</a></p>'),
        signed_in=True, csrf=csrf, view=view)


def _legend() -> str:
    return ('<details class="legend"><summary>What the badges mean</summary>'
            '<ul>' + "".join(f'<li><span class="pill">{esc(name)}</span> '
                             f'{esc(text)}</li>' for name, text in SOURCE_HELP)
            + '</ul></details>')


def _answer_field(i: int, answer: dict, editable: bool) -> str:
    value = str(answer.get("value") or "")
    source = str(answer.get("source") or "")
    classes = "answer flagged" if answer.get("flagged") else "answer"
    req = (' <span class="req" title="required">*</span>'
           if answer.get("required") else "")
    pill = (f' <span class="pill {esc(source)}">'
            f'{esc(SOURCE_LABELS.get(source, source or "unknown"))}</span>')
    page = answer_page(answer)
    if page is not None:
        pill += f' <span class="pill">Page {page}</span>'
    if answer.get("revised"):
        pill += ' <span class="pill model">Revised</span>'
    note = (f'<p class="note">{esc(str(answer["note"]))}</p>'
            if answer.get("note") else "")
    disabled = "" if editable else " disabled"
    if "\n" in value or len(value) > 80:
        control = (f'<textarea id="a{i}" name="a{i}"{disabled}>'
                   f'{esc(value)}</textarea>')
    else:
        control = (f'<input type="text" id="a{i}" name="a{i}" '
                   f'value="{esc(value)}"{disabled}>')
    remember = ""
    if can_remember(answer):
        checked = " checked" if answer.get("remember") else ""
        remember = (f'<label class="remember"><input type="checkbox" '
                    f'name="r{i}" value="1"{checked}{disabled}> Remember for '
                    f'future questions like this</label>')
    return (f'<div class="{classes}"><label for="a{i}">'
            f'{esc(answer.get("label") or "(unlabelled)")}{req}{pill}</label>'
            f'{note}{control}{remember}</div>')


def _items_list(items: list) -> str:
    return "<ul>" + "".join(
        f"<li>{esc(i['question'])}"
        + (f" <span class='muted'>{esc(i['context'])}</span>"
           if i.get("context") else "") + "</li>" for i in items) + "</ul>"


def _auth_form(store, app: dict, listing: dict, item: dict, csrf: str,
               view: _View = _SINGLE) -> str:
    """One sign-in step's form: a code, sign-in details, or an answer."""
    kind = item["kind"]
    if kind not in remoteauth.REMOTE_KINDS:
        return ""
    token = esc(app["review_token"])
    asked = time.strftime("%H:%M", time.localtime(item.get("created_at")
                                                 or time.time()))
    head = (f'<h3>{esc(remoteauth.TITLES.get(kind, "Sign-in step"))}</h3>'
            f'<p class="muted small" style="margin:0">Asked at {esc(asked)} '
            f'({esc(when_text(item.get("created_at")))}). '
            f'{esc(remoteauth.HELP.get(kind, ""))}</p>')
    if item.get("auth_error"):
        head += (f'<p class="error">The last try was rejected: '
                 f'{esc(item["auth_error"])}</p>')
    state = item.get("auth_state") or ""
    if state:
        doing = ("asking the site for a new code" if state == "resend"
                 else "entering it on the Mac")
        head += (f'<p><b>AJAP is {doing} now</b> '
                 f'<span class="muted">(sent {esc(when_text(item.get("provided_at")))}'
                 f'; this page refreshes by itself).</span></p>')
    hidden = (f'<input type="hidden" name="csrf" value="{esc(csrf)}">'
              f'<input type="hidden" name="item" value="{int(item["id"])}">')
    if kind in remoteauth.CODE_KINDS:
        mode = "text" if kind == "verify" else "numeric"
        body = (f'<label for="code{item["id"]}">Code</label>'
                f'<input class="code" type="text" id="code{item["id"]}" '
                f'name="code" inputmode="{mode}" autocomplete="one-time-code" '
                f'autocapitalize="off" autocorrect="off" spellcheck="false" '
                f'maxlength="{remoteauth.MAX_CODE}" required>'
                f'<div class="row"><button class="primary" name="action" '
                f'value="auth_code">Enter code</button>'
                f'<button name="action" value="auth_resend" formnovalidate>'
                f'Resend code</button></div>')
    elif kind == "login":
        site = remoteauth.site_for(item, listing)
        saved = (store.get_credentials(site) or {}).get("email") if site else ""
        body = (f'<p class="muted small" style="margin:6px 0 0">Site: '
                f'{esc(site or "?")}</p>'
                f'<label for="user{item["id"]}">Email or username</label>'
                f'<input type="text" id="user{item["id"]}" name="email" '
                f'value="{esc(saved or "")}" autocomplete="username" '
                f'autocapitalize="off" autocorrect="off" spellcheck="false" '
                f'required>'
                f'<label for="pw{item["id"]}">Password</label>'
                f'<input type="password" id="pw{item["id"]}" name="password" '
                f'autocomplete="current-password" required>'
                f'<div class="row"><button class="primary" name="action" '
                f'value="auth_login">Sign in on the Mac</button></div>')
    else:                              # a security question
        question = item.get("context") or ""
        body = ((f'<p style="margin:8px 0 0"><b>{esc(question)}</b></p>'
                 if question and not question.startswith("http") else "")
                + f'<label for="ans{item["id"]}">Your answer</label>'
                f'<input type="text" id="ans{item["id"]}" name="code" '
                f'autocomplete="off" autocapitalize="off" spellcheck="false" '
                f'maxlength="{remoteauth.MAX_ANSWER}" required>'
                f'<div class="row"><button class="primary" name="action" '
                f'value="auth_code">Send answer</button></div>')
    return (f'<div class="auth" id="auth-{int(item["id"])}">{head}'
            f'<form method="post" action="{esc(view.prefix)}/app/{token}">'
            f'{hidden}{body}</form></div>')


def _needs_you_box(store, app: dict, listing: dict, blockers: list,
                   csrf: str, view: _View = _SINGLE) -> str:
    """The blockers, and what the user can do about them from here: the
    sign-in steps that can be finished from this page, then the at-the-Mac
    choices for everything else."""
    remote = [b for b in blockers if b.get("id") is not None
              and b.get("kind") in remoteauth.REMOTE_KINDS]
    others = [b for b in blockers if b not in remote]
    forms = "".join(_auth_form(store, app, listing, b, csrf, view)
                    for b in remote)
    from_here = all(b.get("kind") in remoteauth.REMOTE_KINDS for b in blockers)
    presence = app.get("presence") or ""
    if presence == "at_mac":
        note = ("You said you are at the Mac. Handle it in the browser tab "
                "there, then press Continue.")
        buttons = [("continue", "Continue", "primary"),
                   ("later", "Not now — come back later", "")]
    elif presence == "later":
        note = "Saved for later. Pick it up when you are ready."
        buttons = [("pickup", "Pick it up", "primary")]
    elif from_here:
        note = "You can do this from here - or at the Mac, if you prefer."
        buttons = [("at_mac", "I'm at the Mac now", ""),
                   ("later", "Not now — come back later", "")]
    else:
        note = "This needs you at the Mac before it can go further."
        buttons = [("at_mac", "I'm at the Mac now", "primary"),
                   ("later", "Not now — come back later", "")]
    form = "".join(f'<button class="{cls}" name="action" value="{action}">'
                   f'{esc(text)}</button>' for action, text, cls in buttons)
    title = "Needs you" if from_here else "Needs you at the Mac"
    return (f'<div class="warn"><b>{title}</b>'
            f'{_items_list(others) if others else ""}{forms}<p>{esc(note)}</p>'
            f'<form method="post" action="{esc(view.prefix)}/app/'
            f'{esc(app["review_token"])}" class="actions">'
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">{form}'
            f'</form></div>')


def _app_page(store, app: dict, csrf: str, flash: str = "",
              view: _View = _SINGLE) -> str:
    listing = store.get_listing(app["listing_id"]) or {}
    answers = app.get("answers") or []
    state = app.get("review_state") or "none"
    editable = state in EDITABLE_STATES
    items = store.review_items(app["listing_id"], unresolved_only=True)
    blockers = blockers_for(store, listing, app)
    notes = [i for i in items if i.get("kind") in NOTE_KINDS]
    questions = [i for i in items
                 if i.get("kind") not in BLOCKER_KINDS | NOTE_KINDS]
    flagged = sum(1 for a in answers if a.get("flagged"))
    disabled = "" if editable else " disabled"
    group = group_of(listing, app, blockers)

    url = listing.get("url") or ""
    link = (f'<a href="{esc(url, quote=True)}" rel="noreferrer noopener" '
            f'target="_blank">Open posting</a>'
            if url.startswith(("http://", "https://")) else "")
    parts = [_flash(flash),
             f'<p class="muted" style="margin:0">'
             f'{esc(listing.get("company") or "")}</p>'
             f'<h1>{esc(listing.get("title") or "Application")}</h1>',
             '<dl class="meta">'
             f'<dt>Location</dt><dd>{esc(listing.get("location") or "-")}</dd>'
             f'<dt>Status</dt><dd>{esc(GROUP_TITLES[group])} &middot; '
             f'{esc(state.replace("_", " "))} &middot; '
             f'{len(answers)} answers, {flagged} flagged</dd>'
             f'<dt>Posting</dt><dd>{link or "-"}</dd>'
             f'<dt>Packet</dt><dd><a href="{esc(view.prefix)}/app/'
             f'{esc(app["review_token"])}/packet.pdf">Download the review '
             f'packet (PDF)</a></dd></dl>']
    if app.get("review_note"):
        parts.append(f'<div class="card"><b>Your last note:</b> '
                     f'{esc(app["review_note"])}</div>')
    if blockers and state not in FINAL_STATES:
        parts.append(_needs_you_box(store, app, listing, blockers, csrf,
                                    view))
    if notes:
        parts.append(f'<div class="card"><b>Notes</b>{_items_list(notes)}'
                     f'</div>')
    if state == "submitted":
        parts.append('<div class="card muted">Submitted. This recap is '
                     'read-only and is deleted a few days after submitting.'
                     '</div>')

    form = [f'<form method="post" action="{esc(view.prefix)}/app/'
            f'{esc(app["review_token"])}">',
            f'<input type="hidden" name="csrf" value="{esc(csrf)}">',
            f'<input type="hidden" name="sig" value="{_answers_sig(answers)}">']
    if questions:
        form.append("<h2>Questions AJAP could not answer</h2>")
        for q in questions:
            form.append(
                f'<div class="answer flagged"><label for="q{q["id"]}">'
                f'{esc(q["question"])}</label><input type="text" id="q{q["id"]}" '
                f'name="q{q["id"]}" value=""{disabled}></div>')
    form.append("<h2>Cover letter</h2>")
    form.append(f'<textarea class="letter" name="cover_letter" '
                f'aria-label="Cover letter"{disabled}>'
                f'{esc(app.get("cover_letter") or "")}</textarea>')
    form.append(f"<h2>Answers ({len(answers)})</h2>")
    if answers:
        form.append(_legend())
    form.append("".join(_answer_field(i, a, editable)
                        for i, a in enumerate(answers))
                or '<p class="muted">No answers recorded.</p>')
    if editable:
        form.append('<h2>Note for AJAP</h2><textarea name="note" placeholder='
                    '"What should change? e.g. make the cover letter more about '
                    'robotics"></textarea>')
        form.append(
            '<div class="bar"><div class="inner">'
            '<button class="primary" name="action" value="approve">'
            'Approve &amp; submit</button>'
            '<button name="action" value="save">Save edits</button>'
            '<button name="action" value="changes">Request changes</button>'
            '<button class="danger" name="action" value="skip">'
            'Skip this job</button></div></div>')
    elif state not in FINAL_STATES:
        form.append('<div class="bar"><div class="inner">'
                    '<button class="danger" name="action" value="skip">'
                    'Skip this job</button></div></div>')
    form.append("</form>")
    title = f"{listing.get('company') or ''} - review"
    busy = any(b.get("auth_state") for b in blockers)
    return _page(title, "".join(parts + form), signed_in=True, csrf=csrf,
                 view=view,
                 refresh=(f"{view.prefix}/app/{app['review_token']}"
                          if busy and not editable else ""))


# ------------------------------------------------------------------ actions

def _apply_edits(store, app: dict, fields: dict) -> None:
    """Save edited answers, answered questions and cover letter.

    An edited answer is always saved to Q&A memory (remember_edit); an
    unchanged one when its "Remember" box is ticked.
    """
    listing_id = app["listing_id"]
    old_letter = app.get("cover_letter") or ""
    new_letter = _field(fields, "cover_letter", old_letter)
    letter_changed = new_letter.strip() != old_letter.strip()

    answers, changed = [], False
    for i, answer in enumerate(app.get("answers") or []):
        answer = dict(answer)
        key = f"a{i}"
        if key in fields and _field(fields, key) != str(answer.get("value") or ""):
            remember_edit(answer)
            answer.update(value=_field(fields, key), source="user",
                          flagged=False)
            changed = True
            answers.append(answer)
            continue
        elif (letter_changed and answer.get("source") == "cover_letter"
              and str(answer.get("value") or "").strip() == old_letter.strip()):
            answer["value"] = new_letter   # a letter pasted into a text box
            changed = True
        if can_remember(app["answers"][i]):
            remember = f"r{i}" in fields
            if remember != bool(answer.get("remember")):
                answer["remember"] = remember
                changed = True
        answers.append(answer)

    for item in store.review_items(listing_id, unresolved_only=True):
        reply = _field(fields, f"q{item['id']}").strip()
        if reply and item.get("kind") not in BLOCKER_KINDS | NOTE_KINDS:
            entry = answer_question(store, listing_id, item, reply)
            if entry is not None:
                answers = merge_answer(answers, entry)
                changed = True

    updates = {}
    if changed:
        updates["answers"] = answers
    if letter_changed:
        updates["cover_letter"] = new_letter
        _rewrite_letter_pdf(store, listing_id, new_letter)
    if updates:
        store.save_application(listing_id, **updates)
    remember_answers(store, answers)


def answer_question(store, listing_id: str, item: dict, reply: str):
    """Answer one question AJAP could not: the same whether typed on this
    page or sent by text message (replies.py).

    The answer is stored on the item and saved to Q&A memory (as every typed
    answer always was). When the walk recorded where the field is (replies
    keeps the locator of every question it deferred), it also returns a
    recap entry (source "user") for the caller to put in the answers: that
    is what approval writes into the held tab (reedit), and what a refill
    or a resumed walk fills the field from. None when there is no locator."""
    store.resolve_review_item(item["id"], reply)   # also remembered
    try:
        from . import replies
    except ImportError:
        return None
    return replies.recap_entry(store, listing_id, item, reply)


def merge_answer(answers: list, entry: dict) -> list:
    """`answers` with `entry` in place of any answer to the same question on
    the same page (else appended)."""
    from .reedit import label_key
    key = (label_key(entry.get("label")), (entry.get("field") or {}).get("page"))
    kept = [a for a in answers
            if (label_key(a.get("label")),
                (a.get("field") or {}).get("page")) != key]
    return kept + [entry]


def untouched_form(app: dict) -> dict:
    """The fields the app page's form posts when nothing on it is changed:
    every answer as it is, its Remember box as it is, the letter as it is,
    and the current signature. An action sent by text message goes through
    apply_action with exactly this, so it edits nothing by the way."""
    answers = app.get("answers") or []
    fields = {"sig": [_answers_sig(answers)],
              "cover_letter": [app.get("cover_letter") or ""]}
    for i, answer in enumerate(answers):
        fields[f"a{i}"] = [str(answer.get("value") or "")]
        if answer.get("remember") and can_remember(answer):
            fields[f"r{i}"] = ["1"]
    return fields


def remember_edit(answer: dict) -> dict:
    """Mark an answer you are editing to be saved to Q&A memory (call before
    its source becomes "user"): anything but the cover letter, an account
    login or a file."""
    if answer.get("source") not in ("cover_letter", "account") and \
            (answer.get("field") or {}).get("kind") != "file" and \
            answer.get("type") != "file" and \
            (answer.get("label") or "").strip():
        answer["remember"] = True
    return answer


def user_edits(answers: list) -> list:
    """The answers you edited (source "user"): what a refill or a redo keeps
    and writes back over whatever the walk fills."""
    return [dict(a) for a in answers or [] if a.get("source") == "user"
            and (a.get("label") or "").strip()]


def remember_answers(store, answers: list) -> int:
    """Save every answer marked "remember" to Q&A memory. Returns how many."""
    saved = 0
    for answer in answers:
        label = (answer.get("label") or "").strip()
        value = str(answer.get("value") or "").strip()
        if answer.get("remember") and label and value:
            store.qa_save(label, value)
            saved += 1
    return saved


def set_presence(store, app: dict, action: str) -> str:
    """Carry out a needs-you choice. Returns the flash code.

    at_mac / later set `presence`; continue resolves the blockers (what a
    controller waiting on the open tab watches for); pickup clears presence
    and puts the job at the front of the queue so it is reopened.
    """
    listing_id = app["listing_id"]
    if (app.get("review_state") or "none") in FINAL_STATES:
        return "locked"
    if action in ("at_mac", "later"):
        store.save_application(listing_id, presence=action)
        log.info("presence %s for %s", action, listing_id)
        return action
    if action == "continue":
        for item in store.review_items(listing_id, unresolved_only=True):
            if item.get("kind") in BLOCKER_KINDS:
                store.resolve_review_item(item["id"], "done")
        return "continued"
    if action == "pickup":
        store.save_application(listing_id, presence="")
        store.set_status(listing_id, "queued", reason="picked up by you")
        store.send_to_front(listing_id)
        return "picked_up"
    return ""


def remote_auth(store, cfg, app: dict, action: str, fields: dict) -> str:
    """Take a code, sign-in or security answer for the controller to enter.
    Returns the flash code. Nothing sent here is logged."""
    if (app.get("review_state") or "none") in FINAL_STATES:
        return "locked"
    listing = store.get_listing(app["listing_id"]) or {"id": app["listing_id"]}
    item = _field(fields, "item")
    if action == "auth_resend":
        problem = remoteauth.request_resend(store, listing["id"], item)
        done = "resend"
    elif action == "auth_login":
        # Taken raw: a password may start or end with a space.
        password = (fields.get("password") or [""])[0]
        problem = remoteauth.provide_login(store, cfg, listing, item,
                                           _field(fields, "email"), password)
        done = "login_sent"
    else:
        problem = remoteauth.provide_code(store, listing["id"], item,
                                          _field(fields, "code"))
        done = "code_sent"
    if problem:
        return "auth_" + problem
    log.info("%s for %s on the review page", done.replace("_", " "),
             listing["id"])
    return done


def _rewrite_letter_pdf(store, listing_id: str, text: str) -> None:
    """Keep the attachable PDF in step with an edited letter."""
    from . import coverletter
    if not text.strip():
        return
    try:
        where = ({"data_dir": store.data_dir}
                 if getattr(store, "data_dir", "") else {})
        coverletter.write_file(text, store.profile_all(),
                               store.get_listing(listing_id) or {"id": listing_id},
                               **where)
    except OSError as err:
        log.warning("could not rewrite cover letter PDF: %s", err)


def _field(fields: dict, name: str, default: str = "") -> str:
    values = fields.get(name)
    if not values:
        return default
    return values[0].replace("\r\n", "\n").replace("\r", "\n")


# ------------------------------------------------------------------ server

@dataclass(frozen=True)
class Reviewer:
    """One person the page serves: the id in their URLs and cookie, a
    display name, their effective config (password hash, retention, SMTP...)
    and how to open their database."""
    id: str
    name: str
    cfg: object
    store_factory: Callable

    @property
    def has_password(self) -> bool:
        return bool(self.cfg.review_password_hash)


class _Handler(BaseHTTPRequestHandler):
    server_version = "AJAP"
    sys_version = ""
    timeout = 30   # a stalled client cannot hold a thread forever

    # -- plumbing

    @property
    def app(self) -> "ReviewServer":
        return self.server.review   # type: ignore[attr-defined]

    def log_message(self, fmt, *args):   # paths carry review tokens
        log.debug("%s %s", self.client_address[0], fmt % args)

    def _send(self, status: int, body: str = "", headers: dict = None) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_packet(self, cfg, store, app: dict) -> None:
        """The review packet PDF (packet.py), drawn fresh so it shows every
        edit made since it was texted."""
        from . import packet
        try:
            path = packet.write(cfg, store, app["listing_id"])
            with open(path, "rb") as fh:
                data = fh.read()
        except Exception as e:
            log.warning("review packet download failed: %s", e)
            self._send(500, _page("Error", "<p>Could not make the packet."
                                           "</p>"))
            return
        name = re.sub(r'[^A-Za-z0-9 ._-]', "_", os.path.basename(path))
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'inline; filename="{name}"')
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _redirect(self, location: str, headers: dict = None) -> None:
        self._send(303, "", {"Location": location, **(headers or {})})

    def _not_found(self, signed_in: bool = False, csrf: str = "",
                   view: _View = _SINGLE) -> None:
        self._send(404, _page("Not found", "<h1>Not found</h1>", signed_in,
                              csrf, view=view))

    def _host_ok(self) -> bool:
        host = urlsplit("//" + (self.headers.get("Host") or "")).hostname
        return bool(host) and host.lower() in self.app.allowed_hosts()

    def _origin_ok(self) -> bool:
        """A POST must come from a page on this server (CSRF defence)."""
        host = urlsplit("//" + (self.headers.get("Host") or "")).hostname
        source = self.headers.get("Origin") or self.headers.get("Referer")
        if source is None:
            return True    # no header to check; the CSRF token still is
        origin = urlsplit(source).hostname
        return bool(origin) and origin == host

    def _read_form(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length < 0 or length > MAX_BODY:
            return None
        raw = self.rfile.read(length).decode("utf-8", "replace")
        return parse_qs(raw, keep_blank_values=True, max_num_fields=2000)

    def _cookie(self, value: str, max_age: int) -> str:
        secure = "; Secure" if self.app.secure_cookies() else ""
        return (f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; "
                f"Max-Age={max_age}{secure}")

    # -- people

    @property
    def multi(self) -> bool:
        return len(self.people) > 1

    def _store(self, reviewer: Reviewer):
        """The reviewer's database, opened once per request."""
        if reviewer.id not in self._stores:
            self._stores[reviewer.id] = reviewer.store_factory()
        return self._stores[reviewer.id]

    def _view(self, reviewer: Reviewer) -> _View:
        if not self.multi:
            return _SINGLE
        return _View(prefix=f"/p/{reviewer.id}", name=reviewer.name)

    def _home(self, reviewer: Reviewer) -> str:
        return self._view(reviewer).prefix + "/"

    def _default(self) -> Reviewer:
        """Whose pages the unprefixed paths (/app/<token>) are: the only
        person, or person 1 — so links from before people.json still work."""
        return self.people.get(people.PRIMARY_ID) \
            or next(iter(self.people.values()))

    def _target(self, path: str) -> tuple:
        """(reviewer, path within their pages); reviewer is None for an
        unknown /p/<id>/ and for "/" on a server with several people."""
        match = _PERSON_PATH_RE.match(path)
        if match:
            return self.people.get(match.group(1)), match.group(2) or "/"
        if path == "/" and self.multi:
            return None, path
        return self._default(), path

    def _session(self) -> tuple | None:
        """(reviewer, session token) from a valid cookie, or None.

        The cookie is "<person id>:<token>.<sig>", signed with that person's
        key and checked against that person's database only.
        """
        try:
            cookie = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return None
        morsel = cookie.get(COOKIE)
        if morsel is None or "." not in morsel.value:
            return None
        signed, _, sig = morsel.value.rpartition(".")
        pid, _, token = signed.partition(":")
        reviewer = self.people.get(pid)
        if reviewer is None or not reviewer.has_password or not token:
            return None
        if not _same(sig, _sign(reviewer.cfg, "session", signed)):
            return None
        if not self._store(reviewer).web_session_valid(token):
            return None
        return reviewer, token

    def _login_page(self, next_path: str, error: str = "",
                    chosen: Reviewer = None) -> str:
        if not self.multi:
            return _login_page(next_path, error)
        choices = [(r.id, r.name, r.has_password)
                   for r in self.people.values()]
        chosen = chosen or self._owner(next_path)
        if chosen is None or not chosen.has_password:
            chosen = next((r for r in self.people.values() if r.has_password),
                          None)
        return _login_page(next_path, error, choices,
                           chosen.id if chosen else "")

    def _owner(self, path: str) -> Reviewer | None:
        """Whose page a (validated) next path is; None for "/" when several
        people share the server."""
        reviewer, _rest = self._target(path)
        return reviewer

    # -- dispatch

    def do_GET(self):
        self._dispatch(self._get)

    def do_POST(self):
        self._dispatch(self._post)

    def _dispatch(self, route) -> None:
        if not self._host_ok():
            self._send(400, "Bad host")
            return
        # One consistent view of who is served for the whole request.
        self.people = self.app.snapshot()
        if not any(r.has_password for r in self.people.values()):
            self._send(503, _no_password_page())
            return
        self._stores = {}
        try:
            route(urlsplit(self.path))
        except Exception:
            log.exception("review page error on %s", self.command)
            self._send(500, _page("Error", "<h1>Something went wrong</h1>"
                                           "<p>See the AJAP log.</p>"))
        finally:
            for store in self._stores.values():
                store.close()

    def _get(self, url) -> None:
        query = parse_qs(url.query)
        if url.path == "/login":
            next_path = (query.get("next") or ["/"])[0]
            self._send(200, self._login_page(
                next_path if _NEXT_RE.match(next_path) else "/"))
            return
        session = self._session()
        if url.path == "/" and self.multi:
            self._redirect(self._home(session[0]) if session else "/login")
            return
        reviewer, rest = self._target(url.path)
        if reviewer is None or not (rest == "/" or rest.startswith("/app/")):
            self._not_found()
            return
        if session is None or session[0].id != reviewer.id:
            # Signed out, or signed in as someone else: this person logs in.
            self._redirect("/login?next=" + quote(url.path, safe=""))
            return
        store, view = self._store(reviewer), self._view(reviewer)
        csrf = _sign(reviewer.cfg, "csrf", session[1])
        if rest == "/":
            self._send(200, _index_page(store, csrf,
                                        reviewer.cfg.recap_retention_days,
                                        view))
            return
        if rest.endswith(PACKET_SUFFIX):
            app = self._app_for(store, rest[:-len(PACKET_SUFFIX)])
            if app is None:
                self._not_found(True, csrf, view)
                return
            self._send_packet(reviewer.cfg, store, app)
            return
        confirm = _CONFIRM_RE.match(rest)
        app = self._app_for(store, rest.rsplit("/", 1)[0] if confirm
                            else rest)
        if app is None:
            self._not_found(True, csrf, view)
            return
        if confirm:
            presence = {v: k for k, v in PRESENCE_PATHS.items()}[
                confirm.group(2)]
            listing = store.get_listing(app["listing_id"]) or {}
            self._send(200, _confirm_page(app, listing, presence, csrf, view))
            return
        flash = (query.get("msg") or [""])[0]
        self._send(200, _app_page(store, app, csrf, flash, view))

    def _post(self, url) -> None:
        if not self._origin_ok():
            self._send(403, "Cross-origin request refused")
            return
        fields = self._read_form()
        if fields is None:
            self._send(413, "Request too large")
            return
        if url.path == "/login":
            self._login(fields)
            return
        session = self._session()
        if session is None:
            self._redirect("/login")
            return
        me, token = session
        csrf = _field(fields, "csrf")
        if not _same(csrf, _sign(me.cfg, "csrf", token)):
            self._send(403, "Form expired - go back and reload the page")
            return
        if url.path == "/logout":
            self._store(me).delete_web_session(token)
            self._redirect("/login", {"Set-Cookie": self._cookie("", 0)})
            return
        reviewer, rest = self._target(url.path)
        if reviewer is None or reviewer.id != me.id:
            self._redirect("/login")      # not this session's person
            return
        store = self._store(me)
        app = self._app_for(store, rest)
        if app is None:
            self._not_found()
            return
        flash = self._act(me, store, app, fields)
        anchor = ""
        if _field(fields, "action") in AUTH_ACTIONS \
                and _field(fields, "item").isdigit():
            anchor = "#auth-" + _field(fields, "item")
        self._redirect(f"{self._view(me).prefix}/app/{app['review_token']}"
                       f"?msg={flash}{anchor}")

    def _login(self, fields: dict) -> None:
        ip = self.client_address[0]
        next_path = _field(fields, "next", "/")
        if not _NEXT_RE.match(next_path):
            next_path = "/"
        pid = _field(fields, "person")
        reviewer = (self.people.get(pid) if pid
                    else None if self.multi else self._default())
        if reviewer is None:
            self._send(401, self._login_page(next_path, "Choose your name."))
            return
        if not reviewer.has_password:
            self._send(401, self._login_page(
                next_path, f"{reviewer.name} has no review password yet - "
                           f"set one in the AJAP app.", reviewer))
            return
        # Per person and client, so one person's typos never lock out the other.
        key = f"{reviewer.id}|{ip}"
        if self.app.limiter.blocked(key):
            self._send(429, self._login_page(
                next_path, "Too many attempts. Wait a minute and try again.",
                reviewer))
            return
        if not verify_password(_field(fields, "password"),
                               reviewer.cfg.review_password_hash):
            self.app.limiter.fail(key)
            log.warning("failed review-page login for %s from %s",
                        reviewer.id, ip)
            self._send(401, self._login_page(next_path, "Wrong password.",
                                             reviewer))
            return
        self.app.limiter.clear(key)
        token = self._store(reviewer).create_web_session(SESSION_SECS)
        signed = f"{reviewer.id}:{token}"
        value = f"{signed}.{_sign(reviewer.cfg, 'session', signed)}"
        owner = self._owner(next_path)
        if owner is None or owner.id != reviewer.id:
            next_path = self._home(reviewer)    # never into someone else's page
        self._redirect(next_path, {"Set-Cookie": self._cookie(value,
                                                              SESSION_SECS)})

    @staticmethod
    def _app_for(store, path: str) -> dict | None:
        token = path[len("/app/"):] if path.startswith("/app/") else ""
        if not _TOKEN_RE.match(token):
            return None
        return store.application_by_token(token)

    @staticmethod
    def _act(reviewer: Reviewer, store, app: dict, fields: dict) -> str:
        """Carry out one button press. Returns the flash code to show."""
        return apply_action(reviewer.cfg, store, app, fields)


REDO_STATUSES = ("needs_review", "failed", "skipped", "prepared", "queued",
                 "applying", "awaiting_approval")


def redo_with_note(store, listing_id: str, note: str) -> str:
    """Fill a stuck job again from the start, with your note as the walk's
    hint (deterministic.HINT_KEY: the navigator and the pilot read it).
    Answers you edited are kept, as on any refill. Returns "redo", or
    "need_note" / "locked"."""
    listing = store.get_listing(listing_id) or {}
    if listing.get("status") == "applied":
        return "locked"
    if not note:
        return "need_note"
    from .deterministic import HINT_KEY
    store.meta_set(HINT_KEY + listing_id, note[:1000])
    store.save_application(listing_id, review_state="none", review_note=note)
    store.set_status(listing_id, "queued", reason=f"redo asked by you: {note[:120]}")
    store.send_to_front(listing_id)
    log.info("redo with a note for %s", listing_id)
    return "redo"


def apply_action(cfg, store, app: dict, fields: dict) -> str:
    """Carry out one review-page action (a button press, or the same action
    sent by text message — replies.py uses exactly this). Returns the flash
    code: "approved", "skipped", "locked", "stale", ...

    Approving only records review_state "approved"; the controller submits it
    through its one Submit door, with every check it always makes."""
    action = _field(fields, "action")
    state = app.get("review_state") or "none"
    listing_id = app["listing_id"]
    if action in ("at_mac", "later", "continue", "pickup"):
        return set_presence(store, app, action)
    if action in AUTH_ACTIONS:
        return remote_auth(store, cfg, app, action, fields)
    if action == "skip":
        if state in FINAL_STATES:
            return "locked"
        store.set_status(listing_id, "skipped",
                         reason="skipped on the review page")
        store.save_application(listing_id, review_state="none")
        return "skipped"
    if action == "changes" and state in ("none", ""):
        # A job that got stuck before its form was finished is not waiting
        # for approval, so there is nothing to revise — but a note on it
        # ("you have to click Apply") is exactly what the next try needs.
        return redo_with_note(store, listing_id, _field(fields, "note").strip())
    if state not in EDITABLE_STATES:
        return "locked"
    if _field(fields, "sig") != _answers_sig(app.get("answers") or []):
        return "stale"
    note = _field(fields, "note").strip()
    if action == "changes" and not note:
        return "need_note"
    if action not in ("save", "changes", "approve"):
        return ""
    _apply_edits(store, app, fields)
    if action == "approve":
        store.save_application(listing_id, review_state="approved",
                               approved_at=time.time())
        log.info("approved on the review page: %s", listing_id)
        return "approved"
    if action == "changes":
        store.save_application(listing_id,
                               review_state="changes_requested",
                               review_note=note)
        log.info("changes requested on the review page: %s", listing_id)
        return "changes"
    return "saved"


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ReviewServer:
    """The review page, on loopback and (when up) the Tailscale address.

    `target` is a people.Household — every person in it gets their own login
    and pages, each with their own database (Person.store) — or, as before
    people.json existed, one config, whose database `store_factory` opens
    (default Store.for_config(cfg)); store_factory is for that form only.

    `port=None` uses the (shared) review_port; 0 picks a free port (tests).
    The same port is used on every address. A single config is read live, so
    a password set through set_password() on that object takes effect at
    once; a Household is re-read from people.json whenever that file changes
    (reload() forces it).
    """

    def __init__(self, target, store_factory: Callable = None,
                 port: int = None, bind_tailscale: bool = True):
        self._lock = threading.Lock()
        if isinstance(target, people.Household):
            if store_factory is not None:
                raise TypeError("store_factory is for a single config; a "
                                "Household opens each Person.store()")
            self.household = target
            self.cfg = target.shared_config()
        else:
            self.household = None
            self.cfg = target
            pid = getattr(target, "person_id", "") or ""
            self._single = Reviewer(
                pid if _ID_RE.match(pid) else people.PRIMARY_ID,
                getattr(target, "person_name", "") or "", target,
                store_factory or (lambda: Store.for_config(target)))
        self._registry_stamp = self._stamp()
        self._people = self._build()
        self.port = self.cfg.review_port if port is None else port
        self.bind_tailscale = bind_tailscale
        self.limiter = _RateLimiter(LOGIN_FAILS_PER_MIN)
        self._servers: list = []
        self._threads: list = []

    # -- people

    def _build(self) -> dict:
        if self.household is None:
            return {self._single.id: self._single}
        served = {}
        for person in self.household.people:
            if not _ID_RE.match(person.id):
                log.warning("review page: person id %r cannot be in a URL - "
                            "not served", person.id)
                continue
            served[person.id] = Reviewer(person.id, person.name or person.id,
                                         person.config(self.cfg),
                                         person.store)
        return served

    def _stamp(self):
        """people.json's modification time (None when absent or unused)."""
        if self.household is None:
            return None
        try:
            return os.stat(self.household.path).st_mtime_ns
        except OSError:
            return None

    def reload(self, household: "people.Household" = None) -> None:
        """Serve `household` (default: people.json re-read) from now on —
        after a person is added or changes their password."""
        if self.household is None:
            return
        with self._lock:
            if household is not None:
                self.household = household
            stamp = self._stamp()      # before reading: a later write re-reads
            if household is None:
                try:
                    self.household = people.Household.load(
                        self.household.path, shared=self.cfg)
                except (OSError, ValueError) as err:
                    log.warning("review page: could not re-read %s: %s",
                                self.household.path, err)
                    self._registry_stamp = stamp    # retry once it changes
                    return
            self._people = self._build()
            self._registry_stamp = stamp

    def snapshot(self) -> dict:
        """{person id: Reviewer} as served right now (re-reading people.json
        first when it changed)."""
        if self.household is not None and self._stamp() != self._registry_stamp:
            self.reload()
        with self._lock:
            return dict(self._people)

    @property
    def people(self) -> list:
        """The Reviewers served, person 1 first."""
        return list(self.snapshot().values())

    # -- lifecycle

    def start(self) -> "ReviewServer":
        """Bind and serve. Raises OSError if the loopback port is taken."""
        if self._servers:
            return self
        self._serve("127.0.0.1", self.port)
        self.port = self._servers[0].server_address[1]
        if self.bind_tailscale:
            ip = tailscale.ipv4()
            if ip:
                try:
                    self._serve(ip, self.port)
                except OSError as err:
                    log.warning("review page not on Tailscale %s: %s", ip, err)
        log.info("review page on %s", ", ".join(self.addresses))
        return self

    def _serve(self, host: str, port: int) -> None:
        server = _Server((host, port), _Handler)
        server.review = self
        # stop() waits one poll interval, on the window's thread.
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.05},
                                  name=f"review-{host}", daemon=True)
        thread.start()
        self._servers.append(server)
        self._threads.append(thread)

    def stop(self) -> None:
        for server in self._servers:
            server.shutdown()
            server.server_close()
        for thread in self._threads:
            thread.join(timeout=5)
        self._servers, self._threads = [], []

    # -- info

    @property
    def addresses(self) -> list:
        return [f"http://{s.server_address[0]}:{s.server_address[1]}"
                for s in self._servers]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def running(self) -> bool:
        return bool(self._servers)

    def allowed_hosts(self) -> set:
        hosts = {"127.0.0.1", "localhost"}
        hosts.update(s.server_address[0] for s in self._servers)
        if self.bind_tailscale:
            name = tailscale.dns_name()
            if name:
                hosts.add(name.lower())
        configured = urlsplit(self.cfg.review_base_url or "").hostname
        if configured:
            hosts.add(configured.lower())
        return hosts

    def secure_cookies(self) -> bool:
        return (self.cfg.review_base_url or "").lower().startswith("https://")
