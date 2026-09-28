"""Tell the user something is ready through Messages (iMessage) on this Mac.

The default way AJAP reaches you (cfg.notify_channel == "imessage"); email
(ajap/mailer.py) stays available as the "email" channel. Texts are short and
link-free (recap_text, auth_text, digest_text): which job, what it needs and
how to reply. The review page is on this Mac, so no link to it is texted
unless cfg.text_review_links is on (then the mailer's texts, links and all,
are sent). The detail goes as a PDF attachment (send_file; packet.py).
Nothing you enter on the review page is ever put in a message.

Who gets it: the person's Messages contact (cfg.imessage_contact, by default
the person's "contact" in Donna's people.json; see
people.default_message_contact) is looked up by name in the Contacts app for
a phone number (mobile first) or email; when that fails, cfg.imessage_handle
(a phone number or Apple ID email typed in Settings) is used instead.

Both the lookup and the send go through `osascript`. Every value — the contact
name, the handle, the message text — is passed as an argument and read with
`on run argv`; nothing is ever pasted into the script source, so no text can
change what the script does.

The public functions mirror the mailer's (send_recap, send_auth_request,
send_digest, send_test) so the controller can use either; like the mailer's,
they never raise.

Messages is two-way (replies.py): questions AJAP could not answer are texted
with a suggested answer, and recaps and sign-in texts carry the job's number
(jobnums.py), the same in every text about it: "approve 2", "skip 2",
"2 123456", and "2a <answer>" for its questions. Replies are read from Messages' database
(chatdb.py, needs Full Disk Access). Every text sent here is recorded so that,
AJAP never reads its own message as your reply (a safety net: the Mac's
own outgoing rows are never read as replies anyway).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time

log = logging.getLogger("ajap.imessage")

OSASCRIPT = "/usr/bin/osascript"
LOOKUP_TIMEOUT_SECS = 20    # a Contacts permission prompt can sit there
SEND_TIMEOUT_SECS = 30
MAX_CHARS = 1800            # a long digest is cut, with the review link kept

# The first argument is always this constant, so the user's text is never the
# first thing after the script (where osascript could read "-x" as a flag).
_ARGV0 = "ajap"

# Contacts: the person whose name matches exactly (else contains the name);
# their mobile/iPhone number, else any number, else their first email.
LOOKUP_SCRIPT = """on run argv
    set theName to item 2 of argv
    tell application "Contacts"
        set found to (every person whose name is theName)
        if (count of found) is 0 then set found to (every person whose name contains theName)
        if (count of found) is 0 then return ""
        set p to item 1 of found
        repeat with ph in (phones of p)
            set lbl to ""
            try
                set lbl to (label of ph) as text
            end try
            if lbl contains "mobile" or lbl contains "iphone" then return (value of ph) as text
        end repeat
        if (count of phones of p) > 0 then return (value of item 1 of phones of p) as text
        if (count of emails of p) > 0 then return (value of item 1 of emails of p) as text
        return ""
    end tell
end run"""

SEND_SCRIPT = """on run argv
    set theHandle to item 2 of argv
    set theText to item 3 of argv
    tell application "Messages"
        set theService to 1st account whose service type = iMessage
        set theBuddy to participant theHandle of theService
        send theText to theBuddy
    end tell
    return "sent"
end run"""

# A file (the review packet, packet.py) to the same person. Messages can only
# attach a file it is allowed to read, so it is staged in ATTACH_DIR first.
# The file reference is made before `tell application "Messages"`, and the
# file goes to the 1:1 chat itself: built inside the tell, or sent to a
# `participant`, Messages delivers an empty message with no attachment.
SEND_FILE_SCRIPT = """on run argv
    set theHandle to item 2 of argv
    set theFile to (POSIX file (item 3 of argv)) as alias
    tell application "Messages"
        try
            send theFile to chat id ("iMessage;-;" & theHandle)
        on error
            set theService to 1st account whose service type = iMessage
            send theFile to participant theHandle of theService
        end try
    end tell
    return "sent"
end run"""
ATTACH_DIR = os.environ.get("AJAP_ATTACH_DIR") or os.path.expanduser(
    "~/Pictures/AJAP Packets")
ATTACH_KEEP_SECS = 14 * 86400   # staged copies older than this are removed

_cache_lock = threading.Lock()
_handle_cache = {}          # contact name -> handle, for this process


# ------------------------------------------------------------------ plumbing

def osascript_path() -> str:
    return shutil.which("osascript") or (
        OSASCRIPT if shutil.which(OSASCRIPT) else "")


def _run_osascript(script: str, args: list, timeout: float) -> tuple:
    """(ok, stdout-or-error). The script's lines go in as -e statements and
    `args` as argv — never interpolated into the script."""
    exe = osascript_path()
    if not exe:
        return False, "osascript is not available (Messages needs macOS)"
    argv = [exe]
    for line in script.splitlines():
        argv += ["-e", line]
    argv += [_ARGV0, *[str(a) for a in args]]
    try:
        done = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, (f"osascript timed out after {timeout:.0f}s (a macOS "
                       "permission prompt may be waiting)")
    except OSError as e:
        return False, f"could not run osascript: {e}"
    if done.returncode != 0:
        return False, (done.stderr or done.stdout or
                       f"osascript exited {done.returncode}").strip()
    return True, (done.stdout or "").strip()


def _launch_hidden(app: str) -> None:
    """Start `app` in the background, hidden: `-g` keeps focus where it is,
    `-j` launches it hidden. Needed because a `tell application` from a
    background process can fail with -600 instead of starting the app."""
    try:
        subprocess.run(["open", "-g", "-j", "-a", app], capture_output=True,
                       timeout=15)
        time.sleep(2.0)
    except (OSError, subprocess.SubprocessError):
        pass


def _run_in(app: str, script: str, args: list, timeout: float) -> tuple:
    """_run_osascript, retried once after starting `app` hidden when it was
    not running (-600)."""
    ok, out = _run_osascript(script, args, timeout)
    if not ok and "(-600)" in out:
        _launch_hidden(app)
        ok, out = _run_osascript(script, args, timeout)
    return ok, out


def channel(cfg) -> str:
    from . import notify
    return notify.channel(cfg)


def contact_for(cfg) -> str:
    """The contact name to message: the setting, else this person's default."""
    name = str(getattr(cfg, "imessage_contact", "") or "").strip()
    if name:
        return name
    from . import people
    return people.default_message_contact(getattr(cfg, "person_id", "")
                                          or people.PRIMARY_ID)


def lookup_contact(name: str) -> tuple:
    """(handle, error) for a Contacts name. Read-only; may trigger macOS's
    "allow access to Contacts" prompt the first time."""
    name = (name or "").strip()
    if not name:
        return "", "no contact name"
    ok, out = _run_in("Contacts", LOOKUP_SCRIPT, [name], LOOKUP_TIMEOUT_SECS)
    if not ok:
        return "", out
    if not out:
        return "", f"no contact named {name!r} with a phone or email"
    return out, ""


def resolve_handle(cfg, use_cache: bool = True) -> tuple:
    """(handle, how, error): where messages for this person go.

    The contact is looked up in Contacts first; the typed handle is the
    fallback. `how` says which ("contact" / "handle")."""
    name = contact_for(cfg)
    fallback = str(getattr(cfg, "imessage_handle", "") or "").strip()
    error = ""
    if name:
        with _cache_lock:
            cached = _handle_cache.get(name) if use_cache else None
        if cached:
            return cached, "contact", ""
        handle, error = lookup_contact(name)
        if handle:
            with _cache_lock:
                _handle_cache[name] = handle
            return handle, "contact", ""
    if fallback:
        return fallback, "handle", ""
    return "", "", error or "no contact name or handle set"


def clear_cache() -> None:
    with _cache_lock:
        _handle_cache.clear()


def _fit(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS - 1] + "…"


# Donna's quiet hours (donna/quiet.py): while Donna hosts AJAP she installs
# a hook that may hold a text or file instead (queued for the morning).
# hook(cfg, text="", path="") -> True when held. Donna's own sends, already
# decided, go through `unheld()`.
_hold_hook = None
_unheld = threading.local()


def set_hold_hook(fn) -> None:
    global _hold_hook
    _hold_hook = fn


class unheld:
    """Context: sends in here skip the hold hook (this thread only)."""

    def __enter__(self):
        _unheld.depth = getattr(_unheld, "depth", 0) + 1

    def __exit__(self, *exc):
        _unheld.depth -= 1


def _held(cfg, text: str = "", path: str = "") -> bool:
    hook = _hold_hook
    if hook is None or getattr(_unheld, "depth", 0):
        return False
    try:
        return bool(hook(cfg, text=text, path=path))
    except Exception as e:
        log.warning("hold hook failed (%s); sending", type(e).__name__)
        return False


def send_text(cfg, text: str) -> tuple:
    """Send one message to this person. (ok, detail); never raises."""
    if _held(cfg, text=text):
        return True, "held for quiet hours"
    handle, _how, error = resolve_handle(cfg)
    if not handle:
        return False, f"no one to message: {error}"
    text = _fit(text)
    ok, out = _run_in("Messages", SEND_SCRIPT, [handle, text], SEND_TIMEOUT_SECS)
    if ok:
        # Remembered, so this text is never read back as your reply
        # (replies.py; a safety net).
        from . import replies
        replies.note_sent(cfg, text)
    return (True, handle) if ok else (False, out)


def _stage(path: str) -> str:
    """A copy of `path` in ATTACH_DIR (old copies there are tidied away)."""
    os.makedirs(ATTACH_DIR, exist_ok=True)
    now = time.time()
    for name in os.listdir(ATTACH_DIR):
        old = os.path.join(ATTACH_DIR, name)
        try:
            if os.path.isfile(old) and now - os.path.getmtime(old) > ATTACH_KEEP_SECS:
                os.remove(old)
        except OSError:
            pass
    staged = os.path.join(ATTACH_DIR, f"{int(now)}-{os.path.basename(path)}")
    shutil.copy2(path, staged)
    return staged


def send_file(cfg, path: str) -> tuple:
    """Send one file to this person — only ever to their own handle, so it
    needs no approval. (ok, detail); never raises."""
    try:
        path = os.path.abspath(os.path.expanduser(str(path or "")))
        if not os.path.isfile(path):
            return False, f"no such file: {path}"
        if _held(cfg, path=path):
            return True, "held for quiet hours"
        handle, _how, error = resolve_handle(cfg)
        if not handle:
            return False, f"no one to message: {error}"
        staged = _stage(path)
        ok, out = _run_in("Messages", SEND_FILE_SCRIPT, [handle, staged],
                          SEND_TIMEOUT_SECS)
        return (True, handle) if ok else (False, out)
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _compose(cfg, subject: str, body: str) -> str:
    from . import mailer
    return f"AJAP — {mailer._person_tag(cfg)}{subject}\n\n{body}"


def links_on(cfg) -> bool:
    """Whether texts may carry review-page links (cfg.text_review_links).
    Off by default: the page lives on this Mac, so a link is useless on a
    phone — texts say what is needed and how to reply, and the detail goes
    as an attached PDF (packet.py)."""
    return bool(getattr(cfg, "text_review_links", False))


def _head(cfg, text: str) -> str:
    from . import mailer
    return f"AJAP — {mailer._person_tag(cfg)}{text}"


def _job(listing: dict, store=None) -> str:
    """"#2 Halberd: SWE" — with the job's number when there is a store."""
    tag = ""
    if store is not None and listing.get("id"):
        from . import jobnums
        tag = jobnums.tag(store, listing["id"])
    return ((f"{tag} " if tag else "")
            + f"{listing.get('company') or 'Unknown company'}: "
            f"{listing.get('title') or 'Application'}")


def recap_text(cfg, store, listing_id: str) -> str | None:
    """The short, link-free recap: which job, how much wants a look, the
    first-N line and how to reply. The detail is the review packet."""
    from . import packet
    model = packet.build(cfg, store, listing_id)
    if model is None:
        return None
    listing = store.get_listing(listing_id) or {}
    needs = len(model["needs"])
    lines = [_head(cfg, _job(listing, store)),
             f"Filled in {model['field_count']} field"
             f"{'s' if model['field_count'] != 1 else ''} — "
             + (f"{needs} to check" if needs else "nothing flagged") + "."]
    if model["blockers"] or model["auth"]:
        first = (model["auth"] or model["blockers"])[0]
        lines.append("Needs you at the Mac: "
                     + (first.get("detail") or first.get("title")
                        or first.get("text") or "").rstrip(".") + ".")
    if model["warmup_required"]:
        lines.append(model["approval"] + ".")
    if getattr(cfg, "review_packet", True):
        lines.append("Everything filled in is in the PDF"
                     + (" (marked REVIEW)." if needs else "."))
    line = _approval_line(cfg, store, listing_id)
    if line:
        lines.append(line.replace(', or "', ' or "').rstrip(".")
                     + ". Or tell me what to change.")
    else:
        lines.append("Approve it in AJAP on this Mac.")
    return "\n".join(lines)


def auth_text(cfg, store, listing_id: str) -> str | None:
    """The short, link-free text for the sign-in steps a job waits on."""
    from . import remoteauth
    listing = store.get_listing(listing_id)
    if not listing:
        return None
    steps = [i for i in store.review_items(listing_id, unresolved_only=True)
             if i.get("kind") in remoteauth.AUTH_KINDS
             and not i.get("auth_state")]
    if not steps:
        return None
    lines = [_head(cfg, _job(listing, store))]
    for item in steps:
        kind = item["kind"]
        asked = time.strftime("%H:%M", time.localtime(item.get("created_at")
                                                     or time.time()))
        lines.append(f"{remoteauth.TITLES.get(kind, 'Sign-in step')} "
                     f"(asked at {asked}). {remoteauth.HELP.get(kind, '')}")
        if item.get("auth_error"):
            lines.append(f"The last try was rejected: {item['auth_error']}")
        if kind not in remoteauth.CODE_KINDS:
            lines.append("This one needs you in AJAP on this Mac.")
    replies_ = _auth_lines(cfg, store, listing_id)
    lines += replies_
    if not replies_ and any(i["kind"] in remoteauth.CODE_KINDS
                            for i in steps):
        lines.append("Enter the code in AJAP on this Mac.")
    return "\n".join(lines)


DIGEST_LINES = 6          # more than this and the full list goes as a PDF


def digest_text(cfg, store) -> tuple:
    """(text, entries) — the short, link-free digest of what waits on you,
    or (None, []) when nothing does. `entries` are webreview.grouped()
    entries still waiting, for a PDF when the list is long."""
    from . import webreview
    waiting = []
    for key, _title, entries in webreview.grouped(
            store, getattr(cfg, "recap_retention_days", 7)):
        if key in webreview.WAITING_GROUPS:
            waiting += entries
    if not waiting:
        return None, []
    n = len(waiting)
    lines = [_head(cfg, f"{n} application{'s' if n != 1 else ''} waiting "
                        "on you")]
    first_code = ""
    for entry in waiting[:DIGEST_LINES]:
        listing, app = entry["listing"], entry["application"]
        what = (entry["blockers"][0].get("question")
                if entry["blockers"] else entry["badge"]) or ""
        code = ""
        if not entry["blockers"]:
            line = _approval_line(cfg, store, listing["id"])
            m = re.search(r'"approve (\d+)"', line)
            code = m.group(1) if m else ""
            first_code = first_code or code
        lines.append(f"- {_job(listing, store)} — {what}")
    if n > DIGEST_LINES:
        lines.append(f"…and {n - DIGEST_LINES} more — all {n} are in the "
                     "PDF.")
    if first_code:
        lines.append(f'Reply "approve {first_code}" (its #) to submit one, '
                     "or tell me what to change.")
    return "\n".join(lines), waiting


# ------------------------------------------------------ what gets sent

def _with_reply_line(text: str, line: str) -> str:
    """`text` with a reply-code line added before its review link."""
    if not line:
        return text
    marker = "\nReview & approve:"
    if marker in text:
        head, tail = text.split(marker, 1)
        return f"{head}\n{line}\n{marker.lstrip(chr(10))}{tail}"
    return f"{text}\n\n{line}"


def _approval_line(cfg, store, listing_id: str) -> str:
    """'Reply "approve 2" to submit it' when replies can be read."""
    try:
        from . import replies
        return replies.approval_line(cfg, store, listing_id)
    except Exception as e:          # a line of help, never a failed recap
        log.info("no reply line on the recap: %s", type(e).__name__)
        return ""


def _auth_lines(cfg, store, listing_id: str) -> list:
    """'Reply "2 <code>"' for each code step, when replies can be read."""
    try:
        from . import remoteauth, replies
        steps = [i for i in store.review_items(listing_id, unresolved_only=True)
                 if i.get("kind") in remoteauth.AUTH_KINDS
                 and not i.get("auth_state")]
        return replies.auth_lines(cfg, store, listing_id, steps)
    except Exception as e:
        log.info("no reply lines on the sign-in message: %s", type(e).__name__)
        return []


def send_recap(cfg, store, listing_id: str) -> bool:
    """Message the recap for one application. Never raises; True when sent."""
    try:
        from . import mailer
        if (getattr(cfg, "email_mode", "") or "per_application") == "when_waiting":
            log.info("recap message not sent: mode is one digest when waiting")
            return False
        recap = mailer.build_recap(cfg, store, listing_id)
        if recap is None:
            log.warning("recap message not sent: no application for %s",
                        listing_id)
            return False
        subject, text, _html = recap
        if links_on(cfg):
            text = _compose(cfg, subject, _with_reply_line(
                text, _approval_line(cfg, store, listing_id)))
        else:
            text = recap_text(cfg, store, listing_id)
        ok, detail = send_text(cfg, text)
        if not ok:
            log.warning("recap message failed: %s", detail)
            return False
        store.save_application(listing_id, emailed_at=time.time())
        log.info("recap messaged for %s", listing_id)
        return True
    except Exception as e:      # never fatal
        log.warning("recap message failed: %s: %s", type(e).__name__, e)
    return False


def send_auth_request(cfg, store, listing_id: str) -> bool:
    """Message the sign-in steps one application waits on, now (whatever the
    mode — codes expire). Never raises; True when sent."""
    try:
        from . import mailer
        built = mailer.build_auth_request(cfg, store, listing_id)
        if built is None:
            return False
        subject, text, _html = built
        if links_on(cfg):
            text = text.replace("put in an email", "put in a message")
            for line in _auth_lines(cfg, store, listing_id):
                text = _with_reply_line(text, line)
            text = _compose(cfg, subject, text)
        else:
            text = auth_text(cfg, store, listing_id)
        ok, detail = send_text(cfg, text)
        if not ok:
            log.warning("sign-in message failed: %s", detail)
            return False
        store.save_application(listing_id, emailed_at=time.time())
        log.info("sign-in step messaged for %s", listing_id)
        return True
    except Exception as e:
        log.warning("sign-in message failed: %s: %s", type(e).__name__, e)
    return False


def send_digest(cfg, store) -> bool:
    """Message one digest of everything waiting on the user. Never raises."""
    try:
        from . import mailer, webreview
        digest = mailer.build_digest(cfg, store)
        if digest is None:
            log.info("digest message not sent: nothing is waiting")
            return False
        subject, text, _html = digest
        waiting = []
        if links_on(cfg):
            text = _compose(cfg, subject, text)
        else:
            text, waiting = digest_text(cfg, store)
        ok, detail = send_text(cfg, text)
        if not ok:
            log.warning("digest message failed: %s", detail)
            return False
        if len(waiting) > DIGEST_LINES:
            from . import packet
            path = packet.write_digest(cfg, store, waiting)
            sent, why = send_file(cfg, path) if path else (False, "no file")
            if not sent:
                log.warning("digest PDF not sent: %s", why)
        now = time.time()
        for key, _title, entries in webreview.grouped(
                store, cfg.recap_retention_days):
            if key in webreview.WAITING_GROUPS:
                for entry in entries:
                    store.save_application(entry["application"]["listing_id"],
                                           emailed_at=now)
        log.info("digest messaged")
        return True
    except Exception as e:
        log.warning("digest message failed: %s: %s", type(e).__name__, e)
    return False


def send_test(cfg) -> tuple:
    """Send a test message with the current settings. (ok, message)."""
    link = ""
    if links_on(cfg):
        try:
            from . import webreview
            link = webreview.home_url(cfg)
        except Exception:
            link = ""
    text = ("AJAP can message you here. When something needs you, you'll "
            "get a short text with the job's number (reply like \"approve 2\") "
            "and "
            "a PDF with the details."
            + (f"\nReview page: {link}" if link else ""))
    ok, detail = send_text(cfg, text)
    if not ok:
        return False, f"Not sent: {detail}"
    return True, f"Sent to {contact_for(cfg) or detail} ({detail})."
