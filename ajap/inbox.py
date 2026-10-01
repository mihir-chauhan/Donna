"""Read the account email's inbox for the verification code a job site
just sent.

Portals mail these constantly — Oracle's one-time code instead of a
password, iCIMS and SuccessFactors "confirm your email" codes — and every
one of them used to park the job until you read your email and typed six
digits. With an inbox connected, the walk waits a little for the message,
takes the code out of it and types it into the held tab. Without one,
nothing changes: the step goes to you as before.

Codes only. A "verify your account" or password-reset *link* is never taken
from an email and opened: where a link really leads is the kind of thing a
crafted message can lie about, so those stay yours to tap.

It is IMAP with an app password (Gmail: Settings > Security > App
passwords; the same kind of password `smtp_password` already is), read-only
(`EXAMINE`, never `SELECT`, so nothing is marked read or moved), and only
messages that arrived after the step started and came from the site (or
name it) are looked at. The password is never logged, and neither is a
code: callers get the value and use it.

    box = inbox.from_config(cfg)            # None when not set up
    code = box.wait_for_code(since, hosts=("example.fa.us2.oraclecloud.com",))
"""
from __future__ import annotations


import email
import email.utils
import html
import imaplib
import logging
import re
import time
from email.header import decode_header, make_header

log = logging.getLogger("ajap.inbox")

# Messages sent this long before the step started still count: the site's
# clock and ours disagree, and a code can go out while the page is loading.
_SKEW = 120.0
# How many of the newest messages are read per look.
_RECENT = 25

# Mail providers whose IMAP host can be worked out from the address.
_IMAP_HOSTS = {"gmail.com": "imap.gmail.com", "googlemail.com": "imap.gmail.com",
               "outlook.com": "outlook.office365.com",
               "hotmail.com": "outlook.office365.com",
               "live.com": "outlook.office365.com",
               "yahoo.com": "imap.mail.yahoo.com", "icloud.com": "imap.mail.me.com",
               "me.com": "imap.mail.me.com"}

# A code, next to the words that introduce one. Checked in this order; the
# first pattern that finds something wins.
_CODE_PATTERNS = (
    re.compile(r"(?:verification|security|one[-\s]?time|confirmation|access|"
               r"sign[-\s]?in|login|log[-\s]?in|passcode|your)\s+(?:code|pin|"
               r"passcode)\s*(?:is|:|-|=)?\s*[\r\n\s]*([A-Z0-9]{4,10})\b", re.I),
    re.compile(r"\b(?:code|passcode|otp|pin)\s*(?:is|:|-|=)\s*([A-Z0-9]{4,10})\b",
               re.I),
    re.compile(r"(?:enter|use)\s+(?:the\s+)?(?:following\s+)?(?:code|passcode)"
               r"[^A-Za-z0-9]{0,40}([A-Z0-9]{4,10})\b", re.I),
)
# What a bare number next to "code" must not be.
_NOT_CODE_RE = re.compile(r"^(19|20)\d\d$")
_TAG_RE = re.compile(r"<[^>]+>")


def imap_host_for(address: str) -> str:
    domain = (address or "").rsplit("@", 1)[-1].lower().strip()
    return _IMAP_HOSTS.get(domain, f"imap.{domain}" if domain else "")


def from_config(cfg):
    """The inbox for this person's account email, or None when it is not set
    up (inbox_enabled off, or no address/password to sign in with)."""
    if not getattr(cfg, "inbox_enabled", False):
        return None
    user = (getattr(cfg, "imap_user", "") or getattr(cfg, "account_email", "")
            or getattr(cfg, "smtp_user", "") or "").strip()
    password = (getattr(cfg, "imap_password", "")
                or getattr(cfg, "smtp_password", "") or "")
    host = (getattr(cfg, "imap_host", "") or imap_host_for(user)).strip()
    if not (user and password and host):
        return None
    return Inbox(host, user, password,
                 wait_secs=float(getattr(cfg, "inbox_wait_secs", 90) or 90))


def _domain(host: str) -> str:
    """acme.wd5.myworkdayjobs.com -> myworkdayjobs.com; careers.acme.co.uk ->
    acme.co.uk (good enough to match a sender)."""
    labels = [l for l in (host or "").lower().split(".") if l]
    if len(labels) >= 3 and ".".join(labels[-2:]) in ("co.uk", "com.au", "co.in",
                                                       "co.jp", "com.br"):
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _decode(value) -> str:
    try:
        return str(make_header(decode_header(value or "")))
    except Exception:
        return str(value or "")


def _bodies(msg) -> tuple:
    """(plain text, html) of a message, decoded."""
    plain, rich = [], []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        kind = part.get_content_type()
        if kind not in ("text/plain", "text/html") or part.get_filename():
            continue
        try:
            raw = part.get_payload(decode=True) or b""
            text = raw.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        (plain if kind == "text/plain" else rich).append(text)
    return "\n".join(plain), "\n".join(rich)


def _html_text(markup: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", _TAG_RE.sub(" ", markup or "")))


# Where each vendor's mail comes from when it is not the site's own domain.
_MAIL_DOMAINS = {
    "workday": ("myworkday.com", "workday.com"),
    "oracle": ("oracle.com",),
    "taleo": ("oracle.com",),
    "successfactors": ("sap.com", "sapsf.com", "sapsf.eu"),
    "greenhouse": ("greenhouse-mail.io",),
    "ukg": ("ukg.com",),
}


def _same_vendor(host: str, hosts) -> bool:
    """Whether `host` belongs to the ATS vendor the asking site is on
    (Workday mails from myworkday.com for a myworkdayjobs.com site). Another
    vendor's mail arriving in the same minute is not this site's, and a
    look-alike host ("myworkdayjobs.com.evil.io") is on no vendor at all:
    ats.host_vendor matches whole domains."""
    from . import ats
    site = next((v for v in (ats.host_vendor(h) for h in hosts if h) if v), "")
    if not site or not host:
        return False
    return ats.host_vendor(host) == site or \
        _domain(host) in _MAIL_DOMAINS.get(site, ())


def find_code(subject: str, text: str) -> str:
    """The one-time code in a message, or ""."""
    for source in (subject or "", text or ""):
        for pattern in _CODE_PATTERNS:
            for match in pattern.finditer(source):
                code = match.group(1)
                # A code has a digit in it; "Your code is below" is not one.
                if re.search(r"\d", code) and not _NOT_CODE_RE.match(code):
                    return code
    return ""


class Inbox:
    """One IMAP mailbox, read-only. `imap` builds the connection (tests pass
    a fake)."""

    def __init__(self, host: str, user: str, password: str, port: int = 993,
                 folder: str = "INBOX", wait_secs: float = 90.0, poll_secs: float = 5.0,
                 imap=None, clock=time.time, sleep=time.sleep):
        self.host, self.user, self._password = host, user, password
        self.port, self.folder = port, folder
        self.wait_secs, self.poll_secs = wait_secs, poll_secs
        # A timeout, so a stalled mail server parks the step with you instead
        # of hanging the walk.
        self._imap = imap or (lambda: imaplib.IMAP4_SSL(self.host, self.port,
                                                        timeout=20))
        self.clock, self.sleep = clock, sleep
        self.last_error = ""

    def __repr__(self):                   # never the password
        return f"Inbox({self.user}@{self.host})"

    # -- what callers want

    def wait_for_code(self, since: float, hosts=(), names=(), timeout: float = None,
                      halted=None) -> str:
        return self._wait(since, hosts, names, timeout, halted,
                          lambda subj, text, markup: find_code(subj, text or _html_text(markup)))

    def check(self) -> str:
        """"" when the inbox can be opened with these details, else why not."""
        try:
            conn = self._connect()
            conn.logout()
            return ""
        except Exception as e:
            return _scrub(str(e), self._password) or "could not sign in to the inbox"

    # -- plumbing

    def _wait(self, since, hosts, names, timeout, halted, extract) -> str:
        deadline = self.clock() + (self.wait_secs if timeout is None else timeout)
        halted = halted or (lambda: False)
        seen: set = set()
        while True:
            try:
                for subject, text, markup in self._recent(since, hosts, names, seen):
                    found = extract(subject, text, markup)
                    if found:
                        return found
                self.last_error = ""
            except Exception as e:
                self.last_error = _scrub(str(e), self._password)
                log.info("inbox %s: %s", self, self.last_error)
            if self.clock() >= deadline or halted():
                return ""
            self.sleep(self.poll_secs)

    def _connect(self):
        conn = self._imap()
        conn.login(self.user, self._password)
        return conn

    def _recent(self, since: float, hosts, names, seen: set):
        """(subject, text, html) of messages that arrived after `since` and
        came from (or name) the site, newest first, each only once."""
        conn = self._connect()
        try:
            conn.select(self.folder, readonly=True)
            day = time.strftime("%d-%b-%Y", time.gmtime(since - 86400))
            typ, data = conn.search(None, f"(SINCE {day})")
            if typ != "OK":
                return []
            ids = (data[0] or b"").split()[-_RECENT:]
            out = []
            for num in reversed(ids):
                if num in seen:
                    continue
                typ, parts = conn.fetch(num, "(BODY.PEEK[])")
                if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                    continue
                msg = email.message_from_bytes(parts[0][1])
                sent = _sent_at(msg.get("Date"))
                if sent is not None and sent < since - _SKEW:
                    seen.add(num)
                    continue
                subject = _decode(msg.get("Subject"))
                sender = _decode(msg.get("From")).lower()
                text, markup = _bodies(msg)
                seen.add(num)          # read once, whoever it is from
                if not _from_site(sender, subject, text + " " + markup, hosts, names):
                    continue
                out.append((subject, text, markup))
            return out
        finally:
            try:
                conn.logout()
            except Exception:
                pass


def _sent_at(date_header) -> float | None:
    """A Date header as a timestamp; None when it cannot be read. A date
    with no zone ("-0000") is UTC, not this Mac's local time."""
    if not date_header:
        return None
    try:
        when = email.utils.parsedate_to_datetime(date_header)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        import datetime
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when.timestamp()


def _from_site(sender: str, subject: str, body: str, hosts, names) -> bool:
    """Whether a message is from the site that asked: its sender's domain is
    the site's (or its ATS vendor's), or it names the site or the employer."""
    from . import ats
    domains = {_domain(h) for h in hosts if h}
    sender_host = sender.rsplit("@", 1)[-1].strip(" >").lower()
    # Only a sender whose domain is a real host name can vouch for itself.
    if ats.is_host(sender_host):
        sender_domain = _domain(sender_host)
        if sender_domain in domains or _same_vendor(sender_host, hosts):
            return True
    words = f"{subject}\n{body}".lower()
    if any(h and h.lower() in words for h in hosts):
        return True
    # The employer's name as a word of its own: "Box" is not in "inbox".
    return any(n and len(n) >= 3 and re.search(
        r"(?<![a-z0-9])" + re.escape(n.lower()) + r"(?![a-z0-9])", words)
        for n in names)


def _scrub(text: str, secret: str) -> str:
    return text.replace(secret, "•••") if secret and len(secret) >= 3 else text
