"""FaceTime through the Accessibility API: see an incoming call, read who it
is, accept / decline it, hang up, and tell when it's over.

An incoming call is a banner that the NotificationCenter process draws
(FaceTimeNotificationExtension). Its buttons show up either as AXButtons
("Accept" / "Decline") or as custom actions on the card ("Name:Accept").
Whichever is there gets pressed. The first time a FaceTime card is seen its
AX tree is dumped to logs/facetime-ax.txt, so a changed layout can be read
off a real call.

The end of a call: its End/Leave control is gone, or CallHistory (needs Full
Disk Access, which Donna's Python has) has the call's row, written when it
disconnects.

With the lid shut (and no external display) the Mac sits in "dark wake":
CPU and network only. Messages keeps working, but no FaceTime card is ever
drawn, so there's nothing to see or press (Sep 30: all 16 calls "no confirm
button", the owner's own calls never seen). wake() declares user activity
(`caffeinate -u`, no admin rights needed), which brings the display back
for ~10 s at a time; keep_awake() repeats it while a call rings or runs.
Calls that still ring unseen land in CallHistory as missed (missed_since),
and Donna calls back. That wake only lasts ~10 s with the lid shut;
callguard.hold_lid_awake() is what keeps the Mac up through a call.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass

log = logging.getLogger("donna.facetime")

NC_BUNDLE = "com.apple.notificationcenterui"
FT_BUNDLE = "com.apple.FaceTime"
ACCEPT = ("Accept", "Answer")
DECLINE = ("Decline",)
HANGUP = ("End", "Leave", "End Call")
CALL_DB = os.path.expanduser(
    "~/Library/Application Support/CallHistoryDB/CallHistory.storedata")
EPOCH_2001 = 978307200
MAX_DEPTH = 18


# ------------------------------------------------------------ AX plumbing
def _ax():
    import ApplicationServices as AS
    return AS


def attr(e, name):
    AS = _ax()
    try:
        err, v = AS.AXUIElementCopyAttributeValue(e, name, None)
    except Exception:
        return None
    return v if err == 0 else None


def actions(e) -> list:
    AS = _ax()
    try:
        err, v = AS.AXUIElementCopyActionNames(e, None)
    except Exception:
        return []
    return list(v or []) if err == 0 else []


def perform(e, action: str) -> bool:
    AS = _ax()
    try:
        return AS.AXUIElementPerformAction(e, action) == 0
    except Exception:
        return False


def walk(e, depth: int = 0):
    yield e
    if depth >= MAX_DEPTH:
        return
    for c in attr(e, "AXChildren") or []:
        yield from walk(c, depth + 1)


def app_element(bundle: str):
    """AX element of a running app by bundle id (None if not running)."""
    try:
        from AppKit import NSWorkspace
        for a in NSWorkspace.sharedWorkspace().runningApplications():
            if a.bundleIdentifier() == bundle:
                return _ax().AXUIElementCreateApplication(
                    a.processIdentifier())
    except Exception as e:
        log.info("no AX for %s: %s", bundle, e)
    return None


def trusted() -> bool:
    try:
        return bool(_ax().AXIsProcessTrusted())
    except Exception:
        return False


def texts(e) -> list:
    """Every label/value string in e's subtree, in order."""
    out = []
    for x in walk(e):
        for a in ("AXTitle", "AXDescription", "AXValue", "AXIdentifier"):
            v = attr(x, a)
            if isinstance(v, str) and v.strip() and v not in out:
                out.append(v.strip())
    return out


def _action_label(a: str) -> str:
    m = re.match(r"Name:(.*?)(?:\n|$)", a)
    return m.group(1).strip() if m else a


def find_control(root, labels) -> tuple:
    """(element, action) for a button or custom action named one of
    `labels` (exact, case-insensitive) in root's subtree; (None, None)."""
    want = {l.lower() for l in labels}
    for x in walk(root):
        role = attr(x, "AXRole")
        if role == "AXButton":
            names = {str(attr(x, "AXTitle") or "").strip().lower(),
                     str(attr(x, "AXDescription") or "").strip().lower()}
            if names & want:
                return x, "AXPress"
        for a in actions(x):
            if a.startswith("Name:") and _action_label(a).lower() in want:
                return x, a
    return None, None


# ------------------------------------------------------------ calls
@dataclass
class Incoming:
    card: object          # AX element of the call banner
    text: str             # everything it says ("FaceTime Audio, <caller> ...")
    audio: bool           # FaceTime Audio (not video)


_dumped = {"done": False}


def dump(e, path: str) -> None:
    """Write e's AX tree (roles, labels, actions) for debugging."""
    lines = []

    def rec(x, d):
        if d > MAX_DEPTH:
            return
        acts = [_action_label(a) for a in actions(x)]
        lines.append("  " * d + " | ".join(str(v) for v in (
            attr(x, "AXRole"), attr(x, "AXSubrole"), attr(x, "AXTitle"),
            attr(x, "AXDescription"), attr(x, "AXValue"),
            attr(x, "AXIdentifier"), acts) if v not in (None, "", [])))
        for c in attr(x, "AXChildren") or []:
            rec(c, d + 1)
    rec(e, 0)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S\n") + "\n".join(lines))
    except OSError as err:
        log.info("AX dump failed: %s", err)


def incoming(dump_path: str = None):
    """The ringing FaceTime call's banner, or None."""
    nc = app_element(NC_BUNDLE)
    if nc is None:
        return None
    for x in walk(nc):
        if attr(x, "AXRole") not in ("AXGroup", "AXWindow"):
            continue
        desc = " ".join(str(attr(x, a) or "") for a in
                        ("AXDescription", "AXTitle"))
        sub = attr(x, "AXSubrole")
        if "facetime" not in desc.lower() and \
                sub != "AXNotificationCenterAlert":
            continue
        words = texts(x)
        blob = " · ".join(words)
        if "facetime" not in blob.lower():
            continue
        if dump_path and not _dumped["done"]:
            _dumped["done"] = True
            dump(nc, dump_path)
        el, _ = find_control(x, ACCEPT)
        if el is None:
            continue           # a missed-call notice, not a ringing call
        return Incoming(x, blob, "video" not in blob.lower())
    return None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9@.+]", "", str(s or "").lower())


def _digits(s: str) -> str:
    d = re.sub(r"\D", "", str(s or ""))
    return d[-10:] if len(d) >= 10 else d


def caller_matches(text: str, names: list, handles: list) -> bool:
    """Does the banner text name this person (Contacts name) or show one
    of their handles (phone / Apple ID email)?"""
    blob = str(text or "")
    low = blob.lower()
    for n in names:
        n = " ".join(str(n or "").split()).lower()
        if n and re.search(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", low):
            return True
    digits_in = {_digits(m) for m in re.findall(r"\+?[\d()\-\s.]{7,}", blob)}
    for h in handles:
        h = str(h or "")
        if "@" in h and _norm(h) in _norm(blob):
            return True
        d = _digits(h)
        if len(d) >= 7 and d in digits_in:
            return True
    return False


def accept(call: Incoming) -> bool:
    el, act = find_control(call.card, ACCEPT)
    return bool(el is not None and perform(el, act))


def decline(call: Incoming) -> bool:
    el, act = find_control(call.card, DECLINE)
    if el is not None and perform(el, act):
        return True
    el, act = find_control(call.card, ("Close",))
    return bool(el is not None and perform(el, act))


def _call_controls():
    for bundle in (NC_BUNDLE, FT_BUNDLE):
        root = app_element(bundle)
        if root is None:
            continue
        el, act = find_control(root, HANGUP)
        if el is not None:
            yield el, act


def has_call_controls() -> bool:
    return next(iter(_call_controls()), None) is not None


def hang_up() -> bool:
    for el, act in _call_controls():
        if perform(el, act):
            return True
    return False


def history_mark(db: str = CALL_DB) -> int:
    """The newest CallHistory row id right now (0 if unreadable). A call's
    own row lands at its disconnect, so it is newer than a mark taken when
    the call was answered; the previous call's row is not."""
    if not os.path.exists(db):
        return 0
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute("SELECT MAX(Z_PK) FROM ZCALLRECORD").fetchone()
        finally:
            con.close()
        return int(row[0] or 0) if row else 0
    except (sqlite3.Error, TypeError, ValueError) as e:
        log.info("call history unreadable: %s", e)
        return 0


def ended_since(answered_at: float, db: str = CALL_DB,
                after_pk: int = 0) -> bool:
    """CallHistory has an incoming FaceTime call that started around
    answered_at and has disconnected (the row lands at disconnect).
    after_pk (history_mark() at answer time): only rows written since count.
    Without it, a call answered within 90 s of the last one ending was
    'over' at once (the owner's second call dropped in 0 s
    and FaceTime stayed up with nobody listening)."""
    if not os.path.exists(db):
        return False
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute(
                "SELECT COUNT(*) FROM ZCALLRECORD WHERE ZORIGINATED=0 "
                "AND ZSERVICE_PROVIDER LIKE '%FaceTime%' AND ZDATE >= ? "
                "AND (ZANSWERED=1 OR ZDURATION>0) AND Z_PK > ?",
                (answered_at - EPOCH_2001 - 90, int(after_pk or 0))).fetchone()
        finally:
            con.close()
        return bool(row and row[0])
    except sqlite3.Error as e:
        log.info("call history unreadable: %s", e)
        return False


# ------------------------------------------------------------ outgoing
# Placing a call: `open -g facetime-audio://<handle>` (in the background, no
# focus change). macOS then asks to confirm with a "Call" button (a
# NotificationCenter card, or a FaceTime window on some versions), which is
# pressed here. Its state afterwards: ringing (End control up, no timer),
# connected (a running m:ss timer next to End, or still up after FaceTime's
# own ring timeout), ended (CallHistory has the outgoing row; answered or
# not).
CONFIRM = ("Call", "FaceTime Audio")
RING_TIMEOUT = 62.0            # FaceTime gives up on an unanswered ring ~60s
_TIMER = re.compile(r"(?<![\d:])\d{1,2}:\d\d(?::\d\d)?(?![\d:])")
_RINGING = ("calling", "ringing", "connecting", "dialing")
_out_dumped = {"done": False}


def call_url(handle: str) -> str:
    h = str(handle or "").strip()
    if "@" not in h:
        h = re.sub(r"[^\d+]", "", h)
    return "facetime-audio://" + h


def place_call(handle: str, confirm_wait: float = 8.0,
               dump_path: str = None) -> bool:
    """Start a FaceTime Audio call to handle and press its confirm button.
    True once the call is on its way (confirm pressed or call controls
    up)."""
    url = call_url(handle)
    if url == "facetime-audio://":
        return False
    wake()                   # no card is drawn while the Mac is dark
    try:
        subprocess.run(["open", "-g", url], check=True, timeout=15,
                       capture_output=True)
    except Exception as e:
        log.warning("couldn't open %s: %s", url, e)
        return False
    end = time.time() + confirm_wait
    while time.time() < end:
        time.sleep(0.4)
        keep_awake()
        for bundle in (NC_BUNDLE, FT_BUNDLE):
            root = app_element(bundle)
            if root is None:
                continue
            el, act = find_control(root, CONFIRM)
            if el is not None:
                if dump_path and not _out_dumped["done"]:
                    _out_dumped["done"] = True
                    dump(root, dump_path)
                if perform(el, act):
                    log.info("FaceTime call to %s confirmed", handle)
                    return True
        if has_call_controls():         # no confirm step on this macOS
            return True
    why = blocker()
    log.warning("FaceTime call to %s: no confirm button, no call%s", handle,
                f" ({why})" if why else "")
    return False


def last_outgoing(since: float, db: str = CALL_DB):
    """The outgoing FaceTime call placed at/after `since` once it has
    ended (the row lands at disconnect): {"answered": bool, "secs": float},
    else None."""
    if not os.path.exists(db):
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute(
                "SELECT ZANSWERED, ZDURATION, ZFACE_TIME_DATA FROM ZCALLRECORD "
                "WHERE "
                "ZORIGINATED=1 AND ZSERVICE_PROVIDER LIKE '%FaceTime%' AND "
                "ZDATE >= ? ORDER BY ZDATE DESC LIMIT 1",
                (since - EPOCH_2001 - 5,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error as e:
        log.info("call history unreadable: %s", e)
        return None
    if not row:
        return None
    # Outgoing rows keep ZANSWERED=0 even when connected; a connected call
    # has a duration and FaceTime data, an unanswered ring has neither.
    secs = float(row[1] or 0)
    return {"answered": bool(row[0]) or secs > 0 or bool(row[2]),
            "secs": secs}


def _call_card(el, most: int = 5):
    """The call's own card around its End control (not the whole Notification
    Center, whose other notifications may mention times)."""
    card = el
    for _ in range(most):
        up = attr(card, "AXParent")
        if up is None or attr(up, "AXRole") in ("AXScrollArea", "AXApplication") \
                or attr(up, "AXSubrole") == "AXNotificationListItems":
            break
        card = up
        if attr(card, "AXRole") == "AXWindow":
            break
    return card


def call_texts(dump_path: str = None) -> list:
    """Labels on the live call's card ([] when no call is up)."""
    for bundle in (NC_BUNDLE, FT_BUNDLE):
        root = app_element(bundle)
        if root is None:
            continue
        el, _ = find_control(root, HANGUP)
        if el is not None:
            card = _call_card(el)
            if dump_path:
                dump(card, dump_path)
            return texts(card)
    return []


def outgoing_state(placed_at: float, now: float = None, words=None,
                   history=None) -> str:
    """'connected' | 'ringing' | 'answered_ended' | 'missed' | 'none' for
    the call placed at placed_at. words / history are for tests."""
    now = time.time() if now is None else now
    ended = last_outgoing(placed_at) if history is None else history
    if ended:
        return "answered_ended" if ended["answered"] else "missed"
    words = call_texts() if words is None else words
    if not words:
        return "none"
    blob = " ".join(words).lower()
    if any(_TIMER.search(w) and not re.search(r"\d\s*[ap]\.?m", w.lower())
           for w in words) and \
            not any(r in blob for r in _RINGING):
        return "connected"
    if now - placed_at > RING_TIMEOUT + 8:
        return "connected"             # still up after FaceTime's ring limit
    return "ringing"


# ------------------------------------------------------------ the Mac awake
WAKE_SECS = 4                  # each user-activity declaration lasts this
WAKE_EVERY = 2.0               # keep_awake() re-declares this often
_waker = {"at": 0.0, "procs": []}


def power_caps() -> str:
    """The capabilities line of `pmset -g systemstate` ("" if unknown):
    "CPU Graphics Audio Network" awake, "CPU Network" in dark wake."""
    try:
        out = subprocess.run(["pmset", "-g", "systemstate"], timeout=5,
                             capture_output=True, text=True).stdout
    except Exception:
        return ""
    m = re.search(r"Capabilities are:\s*(.*)", out)
    return m.group(1).strip() if m else ""


def dark(caps: str = None) -> bool:
    """In dark wake (no display, no audio): FaceTime can't show a call."""
    caps = power_caps() if caps is None else caps
    return bool(caps) and "Graphics" not in caps.split()


def lid_closed() -> bool:
    try:
        out = subprocess.run(["ioreg", "-r", "-k", "AppleClamshellState",
                              "-d", "1"], timeout=5, capture_output=True,
                             text=True).stdout
    except Exception:
        return False
    return bool(re.search(r'"AppleClamshellState"\s*=\s*Yes', out))


def _declare_activity(secs: int = WAKE_SECS) -> None:
    procs = [p for p in _waker["procs"] if p.poll() is None]
    try:
        procs.append(subprocess.Popen(
            ["caffeinate", "-u", "-t", str(int(secs))],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    except Exception as e:
        log.info("couldn't wake the display: %s", e)
    _waker["procs"] = procs
    _waker["at"] = time.monotonic()


def wake(wait: float = 3.0) -> bool:
    """Bring the display up (out of dark wake) and wait for it; True when
    it's up (or its state is unknown)."""
    _declare_activity()
    end = time.monotonic() + wait
    while True:
        if not dark():
            return True
        if time.monotonic() >= end:
            log.info("the Mac stayed dark after a wake")
            return False
        time.sleep(0.25)


def keep_awake() -> None:
    """Re-declare user activity (at most every WAKE_EVERY s) while a call
    rings or runs, so the display (and FaceTime's card) stays up."""
    if time.monotonic() - _waker["at"] >= WAKE_EVERY:
        _declare_activity()


def blocker() -> str:
    """Why FaceTime can't work right now ("" = nothing known)."""
    if not trusted():
        return "Donna has no Accessibility permission"
    if dark():
        return ("my Mac's lid is closed, so it's half asleep"
                if lid_closed() else "my Mac's display is asleep")
    return ""


def missed_since(since: float, db: str = CALL_DB) -> list:
    """Incoming FaceTime calls that rang and weren't answered, at/after
    `since` (epoch s): [{"id", "at", "handle"}], oldest first."""
    if not os.path.exists(db):
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute(
                "SELECT Z_PK, ZDATE, ZADDRESS FROM ZCALLRECORD WHERE "
                "ZORIGINATED=0 AND ZANSWERED=0 AND "
                "ZSERVICE_PROVIDER LIKE '%FaceTime%' AND ZDATE >= ? "
                "ORDER BY ZDATE", (since - EPOCH_2001,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        log.info("call history unreadable: %s", e)
        return []
    return [{"id": int(r[0]), "at": float(r[1] or 0) + EPOCH_2001,
             "handle": str(r[2] or "")} for r in rows]
