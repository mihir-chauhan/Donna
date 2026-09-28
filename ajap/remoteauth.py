"""Sign-in steps you finish from your phone: codes, passwords, security answers.

A portal that wants an emailed or texted code, an authenticator code, a
password AJAP does not have, or the answer to a security question used to
park the job until you were back at the Mac. Most of those are just a few
characters that you can read off your phone, so they can travel the other way:

  1. the walk parks on the step, and the controller names it precisely
     (`classify`: verify | sms | mfa | login | security_question | captcha)
     and emails you at once — a code expires in minutes;
  2. the review page (or the app's Review screen) shows a small form for it;
     what you send is stored on the review item (`provide_*`), except a
     password, which goes to the credential store and nowhere else;
  3. the controller, within seconds, types it into the held tab (`AuthStep`),
     presses that step's own button, and reads the page again: accepted -> the
     walk carries on; refused -> the page's own error goes back to you.

A CAPTCHA is the one kind that cannot be done from a phone; it only gets the
"I'm at the Mac" choices.

Nothing in this module logs, emails or stores in review-item text a value you
sent: codes live only in the item's `answer` until they are used, and the
page's error text is scrubbed of them before it is shown anywhere.
"""
from __future__ import annotations


import re
import time

from . import accounts, flow

# Answerable from the review page / app.
CODE_KINDS = ("verify", "sms", "mfa")
REMOTE_KINDS = CODE_KINDS + ("login", "security_question")
# Every kind that is a sign-in step (a CAPTCHA can only be solved at the Mac).
AUTH_KINDS = REMOTE_KINDS + ("captcha",)

TITLES = {"verify": "Verification code (sent to your email)",
          "sms": "Code sent to your phone",
          "mfa": "Code from your authenticator app",
          "login": "Sign in",
          "security_question": "Security question",
          "captcha": "CAPTCHA"}
BADGES = {"verify": "Code needed", "sms": "Code needed",
          "mfa": "Code needed", "login": "Sign-in needed",
          "security_question": "Answer needed", "captcha": "CAPTCHA"}
HELP = {"verify": "Enter the code the site just emailed you.",
        "sms": "Enter the code the site just texted to your phone.",
        "mfa": "Enter the current code from your authenticator app.",
        "login": "The saved sign-in did not work here. Enter the email (or "
                 "username) and password for this site.",
        "security_question": "Answer the site's security question.",
        "captcha": "A CAPTCHA can only be solved at the Mac."}

MAX_CODE = 32
MAX_ANSWER = 200
# How long a page gets to show the result of a code or sign-in.
RESULT_SECS = 15.0
_POLL = 0.5

_SMS_RE = re.compile(r"\b(text\s+message|sms|texted|phone|mobile|cell)\b", re.I)
_EMAIL_RE = re.compile(r"\b(e-?mailed|check\s+your\s+(e-?mail|inbox)|inbox|"
                       r"sent\s+(an?\s+)?e-?mail)\b", re.I)
_MFA_RE = re.compile(r"\b(authenticator|authentication\s+app|2fa\s+app|authy|"
                     r"totp|two[-\s]factor\s+app)\b", re.I)
_SECURITY_RE = re.compile(
    r"\b(security|secret|challenge)\s+question\b|mother.?s\s+maiden|"
    r"first\s+pet|street\s+did\s+you\s+grow\s+up|city\s+were\s+you\s+born", re.I)
_CODE_LABEL_RE = re.compile(r"\b(code|otp|passcode|one[-\s]?time|verification|"
                            r"digit|pin)\b", re.I)
# A single-digit box of a split code: unlabelled, or "Digit 3", "3", ...
_DIGIT_BOX_RE = re.compile(r"^\s*((code\s+)?(digit|character|number)\s*)?\d*\s*$",
                           re.I)
# Fields a sign-in page carries besides the one being answered.
_ACCOUNT_FIELD_RE = re.compile(
    r"\b(e-?mail|username|user\s*name|user\s*id|password|remember|trust\s+this|"
    r"keep\s+me|stay\s+signed|don.?t\s+ask\s+again|code|digit|otp|country)\b",
    re.I)
_TEXT_TYPES = ("", "text", "tel", "number", "search")


# ------------------------------------------------------------------ naming

def classify(auth: str | None, text: str = "", labels: str = "") -> str:
    """The review-item kind for a sign-in step, from page_state's `auth` and
    what the page says around it (its text, and the labels of its fields)."""
    words = f"{labels}\n{text}"
    if auth in ("login", "signup"):
        return "login"
    if auth == "security_question" or _SECURITY_RE.search(words):
        return "security_question"
    if auth == "mfa" or _MFA_RE.search(words):
        return "mfa"
    if auth == "sms" or (_SMS_RE.search(words) and not _EMAIL_RE.search(words)):
        return "sms"
    return "verify"


def subject(kind: str, company: str) -> str:
    company = company or "an application"
    if kind in CODE_KINDS:
        return f"Code needed: {company}"
    if kind == "login":
        return f"Sign-in needed: {company}"
    if kind == "security_question":
        return f"Answer needed: {company}"
    return f"Needs you at the Mac: {company}"


def is_waiting(item: dict) -> bool:
    """A remote sign-in step waiting for you to send something."""
    return (item.get("kind") in REMOTE_KINDS and not item.get("resolved")
            and not item.get("auth_state"))


def redact(text: str, *secrets: str) -> str:
    """`text` with every non-trivial secret in it blanked out."""
    out = str(text or "")
    for secret in secrets:
        secret = str(secret or "").strip()
        if len(secret) >= 3:
            out = out.replace(secret, "•••")
    return out


def site_for(item: dict, listing: dict) -> str:
    """The credential-store key for the site that asked: the page recorded
    on the item (a sign-in often lives on another host than the posting)."""
    where = (item or {}).get("context") or ""
    url = where if where.startswith(("http://", "https://")) \
        else (listing or {}).get("url") or ""
    return accounts.site_key(url)


# ------------------------------------------------------------ the fields

def _usable(fields: list) -> list:
    return [f for f in fields or []
            if str(f.get("type") or "").lower() in _TEXT_TYPES
            and not f.get("options")]


def code_fields(fields: list) -> list:
    """Where a code goes: one box, or 4-8 single-character boxes in order.
    Empty when that cannot be told."""
    usable = _usable(fields)
    named = [f for f in usable if _CODE_LABEL_RE.search(f.get("label") or "")]
    if len(named) == 1:
        return named
    boxes = named if len(named) > 1 else [
        f for f in usable if _DIGIT_BOX_RE.match(f.get("label") or "")]
    if 4 <= len(boxes) <= 8:
        return sorted(boxes, key=lambda f: f.get("idx") or 0)
    if not named and len(usable) == 1:
        return usable
    return []


def answer_field(fields: list) -> list:
    """Where a security answer goes (as a one-item list), or []."""
    usable = _usable(fields) + [f for f in fields or []
                                if str(f.get("type")).lower() == "password"]
    asked = [f for f in usable
             if _SECURITY_RE.search(f.get("label") or "")
             or re.search(r"\banswer\b", f.get("label") or "", re.I)]
    if len(asked) == 1:
        return asked
    return usable[:1] if len(usable) == 1 else []


def application_fields(fields: list, used: set) -> int:
    """How many fields on the page are neither the ones being answered nor
    the usual furniture of a sign-in page — i.e. belong to an application."""
    return sum(1 for f in fields or []
               if f.get("idx") not in used
               and not _ACCOUNT_FIELD_RE.search(f.get("label") or "")
               and str(f.get("type") or "").lower() not in ("password", "email",
                                                            "hidden"))


def split_code(code: str, boxes: int) -> list | None:
    """The code as the page wants it: whole, or one character per box.
    None when the boxes and the code disagree on its length."""
    clean = re.sub(r"[\s-]+", "", code or "")
    if boxes <= 1:
        return [clean]
    return list(clean) if len(clean) == boxes else None


# ------------------------------------------------------ what you send in

def _item(store, item_id, listing_id: str) -> dict | None:
    """The open remote step `item_id` of this listing, or None."""
    try:
        item = store.review_item(int(item_id))
    except (TypeError, ValueError):
        return None
    if (not item or item["listing_id"] != listing_id or item.get("resolved")
            or item.get("kind") not in REMOTE_KINDS):
        return None
    return item


def provide_code(store, listing_id: str, item_id, code: str) -> str:
    """Store a code (or security answer) for the controller to enter.
    Returns "" or why it was refused."""
    item = _item(store, item_id, listing_id)
    if item is None or item["kind"] == "login":
        return "gone"
    value = (code or "").strip()
    limit = MAX_ANSWER if item["kind"] == "security_question" else MAX_CODE
    if not value:
        return "empty"
    if len(value) > limit or any(ord(c) < 32 for c in value):
        return "invalid"
    store.update_review_item(item["id"], answer=value, auth_state="provided",
                             auth_error="", provided_at=time.time())
    return ""


def provide_login(store, cfg, listing: dict, item_id, email: str,
                  password: str) -> str:
    """Store sign-in details for the controller to use. The password goes to
    the credential store (status "user_provided"), never onto the item."""
    item = _item(store, item_id, listing.get("id"))
    if item is None or item["kind"] != "login":
        return "gone"
    email = (email or "").strip()
    if not email or not password or len(email) > 320 or len(password) > 500:
        return "empty"
    site = site_for(item, listing)
    if not site:
        return "gone"
    store.get_or_create_credentials(site, email)
    store.update_credentials(site, email=email, password=password,
                             status="user_provided")
    store.update_review_item(item["id"], answer="", auth_state="provided",
                             auth_error="", provided_at=time.time())
    return ""


def request_resend(store, listing_id: str, item_id) -> str:
    """Ask the controller to press the page's "Resend code"."""
    item = _item(store, item_id, listing_id)
    if item is None or item["kind"] not in CODE_KINDS:
        return "gone"
    store.update_review_item(item["id"], answer="", auth_state="resend",
                             auth_error="", provided_at=time.time())
    return ""


# ------------------------------------------------------------ on the page

class AuthStep:
    """Finishing one sign-in step in the held tab. Each method returns "" when
    the site accepted it, or why not (the page's own error when it gave one).

    bridge: the command channel, armed for this job.
    wait:   wait(secs), returning early on Stop.
    halted: halted() -> bool.
    """

    def __init__(self, bridge, wait=None, halted=None, load_secs: float = 1.0,
                 result_secs: float = None):
        self.bridge = bridge
        self.wait = wait or time.sleep
        self.halted = halted or (lambda: False)
        self.load_secs = max(0.5, float(load_secs or 0))
        self.result_secs = RESULT_SECS if result_secs is None else result_secs

    # -- the three things you can send

    def enter(self, kind: str, value: str) -> str:
        """Type a code (or a security answer) and press the step's button."""
        state = self._ask("page_state")
        if state is None:
            return "the tab did not answer"
        if kind in CODE_KINDS and not state.get("auth"):
            return ""                  # already past it (done at the Mac?)
        form = self._ask("read_form") or {}
        fields = form.get("fields") or []
        boxes = (answer_field(fields) if kind == "security_question"
                 else code_fields(fields))
        if not boxes:
            return "could not find where the code goes on the page"
        parts = ([value.strip()] if kind == "security_question"
                 else split_code(value, len(boxes)))
        if parts is None:
            return (f"the page has {len(boxes)} boxes for the code, but the "
                    "code you sent has a different length")
        for box, part in zip(boxes, parts):
            done = self.bridge.run_command(
                "fill_field", {"index": box["idx"], "value": part},
                timeout=20.0) or {}
            if not done.get("applied"):
                return ("the page would not take the code"
                        + (f" ({done['detail']})" if done.get("detail") else ""))
        used = {box["idx"] for box in boxes}
        # The extension may have no word for a security question; the kind
        # the controller gave the step stands in for it.
        step = state.get("auth") or kind
        self.wait(0.3)
        now = self._ask("page_state") or state
        if (now.get("auth") != state.get("auth") if state.get("auth")
                else now.get("url") != state.get("url")):
            return ""                  # the page went on by itself
        now = dict(now, auth=step)
        others = application_fields(fields, used)
        label = flow.auth_step_control(now, others)
        if not label or not flow.is_safe_auth_click(label, now, others):
            return "could not find the Verify / Continue button on the page"
        clicked = self.bridge.run_command(
            "click_control", {"label": label, "auth_step": True},
            timeout=30.0) or {}
        if not clicked.get("clicked"):
            return (f"could not press {label!r}"
                    + (f": {clicked['why']}" if clicked.get("why") else ""))
        return self._verdict(state, "the page still asks for the code"
                             if kind in CODE_KINDS else
                             "the page still asks the question")

    def sign_in(self, email: str, password: str) -> str:
        """Sign in with the details you sent."""
        state = self._ask("page_state")
        if state is None:
            return "the tab did not answer"
        if state.get("auth") not in ("login", "signup"):
            return ""                  # not (or no longer) a sign-in page
        # Details you sent are for an account that exists, so this is always a
        # sign-in; on a sign-up form the extension follows its "Sign in" link
        # first and reports `switched`, and the form is then filled again.
        payload = {"email": email, "password": password, "mode": "login"}
        done = self.bridge.run_command("fill_login", payload, timeout=45.0) or {}
        if done.get("switched") and not done.get("clicked"):
            self.wait(self.load_secs)
            state = self._ask("page_state") or state
            done = self.bridge.run_command("fill_login", payload,
                                           timeout=45.0) or {}
        if not done.get("clicked"):
            return "could not find the Sign in button on the page"
        return self._verdict(state, "the site did not accept that sign-in")

    def resend(self) -> str:
        """Press the page's "Resend code"."""
        state = self._ask("page_state")
        if state is None:
            return "the tab did not answer"
        label = flow.resend_control(state)
        if not label:
            return "there is no Resend button on the page"
        clicked = self.bridge.run_command("click_control", {"label": label},
                                          timeout=30.0) or {}
        if not clicked.get("clicked"):
            return f"could not press {label!r}"
        return ""

    # -- plumbing

    def _verdict(self, before: dict, fallback: str) -> str:
        """"" if the page moved past `before`'s sign-in step, else the page's
        error (or `fallback`)."""
        after = self._result(before)
        if after is None:
            return "the tab stopped answering"
        errors = [e for e in after.get("errors") or [] if e]
        if before.get("auth"):
            moved = after.get("auth") != before.get("auth")
        else:                          # a step the extension does not name
            moved = not errors and (
                after.get("url") != before.get("url")
                or after.get("field_count") != before.get("field_count"))
        if moved:
            return ""
        return "; ".join(errors[:3]) if errors else fallback

    def _result(self, before: dict):
        """page_state once the page has reacted: a new step, a new URL or new
        errors — or, when none come, the last state seen."""
        self.wait(self.load_secs)
        waited, last = 0.0, None
        while not self.halted():
            state = self.bridge.run_command("page_state", {}, timeout=10.0)
            if state and not state.get("error"):
                last = state
                if (state.get("auth") != before.get("auth")
                        or state.get("url") != before.get("url")
                        or (state.get("errors") or []) != (before.get("errors") or [])):
                    return state
            if waited >= self.result_secs:
                break
            self.wait(_POLL)
            waited += _POLL
        return last

    def _ask(self, name: str):
        for _ in range(3):
            answer = self.bridge.run_command(name, {}, timeout=10.0)
            if answer and not answer.get("error"):
                return answer
            if self.halted():
                return None
            self.wait(_POLL)
        return None
