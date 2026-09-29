"""A person's live location from Apple Find My (People tab), read on this Mac.

The person shares their location (Find My on the iPhone -> Share My Location)
with the Apple ID signed in on Donna's Mac. The Find My app keeps friends'
locations on screen; we read them through the macOS Accessibility API (the
same thing VoiceOver reads). No screenshots or OCR, nothing leaves the Mac.

Why not the cache files: ~/Library/Caches/com.apple.findmy.fmfcore/
FriendCacheData.data is encrypted since macOS 14.4 and its key lives in the
data-protection keychain, which only Apple-entitled processes can read.

What Find My exposes (macOS 15), per friend row in the People list:
    AXStaticText id=HomeElementCell  "Alex Rivera, Springfield, IL , Now, 0 mi"
and, for the selected friend, the card:
    AXStaticText "Alex Rivera"
    AXStaticText "610 University Ave, Springfield, IL • 2 min. ago"
Pressing a row selects that friend, which also asks Find My to refresh
them; it doesn't bring the app to the front.

Needs: Accessibility for the python Donna runs as (System Settings > Privacy
& Security > Accessibility), and Find My running (we start it in the
background, without focus, if it isn't).

Never guesses: any failure raises FindMyError with the reason.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import os
import re
import subprocess
import time

BUNDLE = "com.apple.findmy"
CELL_ID = "HomeElementCell"
# Who to look for in the People list (pref "findmy_name" overrides): the
# "findmy_name" in people.json; the owner falls back to their contact name.
CACHE_SECS = 60
USABLE_MINUTES = 120        # older than this: "near me" falls back to the saved default
FRESH_MINUTES = 15
PRESS_WAIT = 2.5            # after selecting the friend, let Find My refresh the card
LOAD_SECS = 25              # a fresh Find My takes ~5-10s to fill the People list
RESTART_EVERY = 30 * 60     # "Paused" can be stale app state: restart Find My, at most this often
NEAR_MAC_MILES = 0.2        # this close to Donna's Mac -> the Mac's place
DISMISS = ("Not Now", "Continue", "OK", "Done", "Close", "Later")

_cache: dict = {}           # name -> (monotonic time, Fix)
_last_restart = [0.0]       # monotonic time of our last Find My restart
_HOT_KEEP = ("_cache", "_last_restart")

_DIST = re.compile(r"^\s*(?:<\s*)?\d+(?:[.,]\d+)?\s*(?:mi|ft|km|m|yd)\s*$", re.I)
_NO_FIX = ("paused", "no location", "location not available", "not available", "unavailable",
           "not sharing", "stopped sharing", "can't", "cannot", "unable", "location services off",
           "locating")


class FindMyError(RuntimeError):
    pass


@dataclasses.dataclass
class Fix:
    name: str
    place: str
    status: str                  # Find My's words: "Now", "5 min. ago", "Paused"...
    age_min: int | None          # None: no usable fix (paused, not available, unknown)
    distance: str = ""           # from Donna's Mac, as Find My shows it
    mac_place: str = ""          # where Donna's Mac is ("Me" row), e.g. "City Library"
    read_at: dt.datetime = dataclasses.field(default_factory=lambda: dt.datetime.now().replace(microsecond=0))

    @property
    def usable(self) -> bool:
        return bool(self.place) and self.age_min is not None and self.age_min <= USABLE_MINUTES

    @property
    def miles_from_mac(self) -> float | None:
        return miles(self.distance)

    @property
    def near_mac(self) -> bool:
        d = self.miles_from_mac
        return d is not None and d <= NEAR_MAC_MILES and bool(self.mac_place)

    @property
    def freshness(self) -> str:
        if self.age_min is None:
            return "no current fix"
        if self.age_min <= FRESH_MINUTES:
            return "fresh"
        return "recent" if self.age_min <= USABLE_MINUTES else "stale"

    @property
    def updated_at(self) -> dt.datetime | None:
        return None if self.age_min is None else self.read_at - dt.timedelta(minutes=self.age_min)


# ---------------------------------------------------------------- parsing
def parse_age(status: str, now: dt.datetime | None = None) -> int | None:
    """Find My's time words -> minutes ago. None when there's no fix or we can't tell."""
    s = " ".join((status or "").lower().replace(".", " ").split())
    now = now or dt.datetime.now()
    if not s or any(w in s for w in _NO_FIX):
        return None
    if s in ("now", "just now", "live"):
        return 0
    m = re.match(r"^(?:about )?(\d+|a|an|one) (sec|second|min|minute|hr|hour|day)s? ago$", s)
    if m:
        n = 1 if m.group(1) in ("a", "an", "one") else int(m.group(1))
        unit = m.group(2)
        return 0 if unit.startswith("sec") else n if unit.startswith("min") else \
            n * 60 if unit in ("hr", "hour") else n * 1440
    m = re.match(r"^(today|yesterday)?\s*(?:at )?(\d{1,2}):(\d{2})\s*([ap]m)?$", s)
    if m:
        h, mi = int(m.group(2)), int(m.group(3))
        if m.group(4):
            h = h % 12 + (12 if m.group(4) == "pm" else 0)
        t = now.replace(hour=h, minute=mi, second=0, microsecond=0)
        if m.group(1) == "yesterday" or t > now + dt.timedelta(minutes=1):
            t -= dt.timedelta(days=1)
        return max(0, int((now - t).total_seconds() // 60))
    if s == "yesterday":
        return None          # sometime yesterday: too vague to use
    return None


def parse_cell(desc: str) -> tuple[str, str, str, str]:
    """'Alex Rivera, Springfield, IL , Now, 0 mi' -> (name, place, status, distance)."""
    parts = [p.strip() for p in (desc or "").split(",")]
    parts = [p for p in parts if p]
    if not parts:
        return "", "", "", ""
    name, rest = parts[0], parts[1:]
    dist = rest.pop() if rest and _DIST.match(rest[-1]) else ""
    status = rest.pop() if rest else ""
    return name, ", ".join(rest), status, dist


def miles(dist: str) -> float | None:
    """'0 mi', '0.4 mi', '500 ft', '1,2 km' -> miles (None if not a distance)."""
    m = re.match(r"^\s*<?\s*(\d+(?:[.,]\d+)?)\s*(mi|ft|yd|km|m)\s*$", dist or "", re.I)
    if not m:
        return None
    n = float(m.group(1).replace(",", "."))
    return n * {"mi": 1, "ft": 1 / 5280, "yd": 1 / 1760, "km": 0.621371, "m": 0.000621371}[m.group(2).lower()]


def parse_subtitle(text: str) -> tuple[str, str]:
    """Card subtitle '610 University Ave, Springfield, IL • 2 min. ago' -> (place, status)."""
    t = " ".join((text or "").split())
    if "•" in t:
        place, _, status = t.rpartition("•")
        return place.strip(" ,"), status.strip()
    return t, ""


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9@.]+", " ", (s or "").lower()).strip()


def match_name(want: str, got: str) -> bool:
    w, g = _norm(want), _norm(got)
    return bool(w) and (w == g or g.startswith(w + " ") or w.startswith(g + " ") and len(g) > 2)


def pick(texts: list[dict], name: str, now: dt.datetime | None = None) -> Fix:
    """From the window's static texts (in order: {"desc", "id"}), build the friend's Fix.

    The card subtitle (street-level when live) wins over the list row (often city-level),
    but only when the card is for this friend."""
    now = now or dt.datetime.now().replace(microsecond=0)
    row = next((t for t in texts if t.get("id") == CELL_ID and match_name(name, parse_cell(t["desc"])[0])), None)
    cells = [t for t in texts if t.get("id") == CELL_ID]
    if not cells:
        raise FindMyError("Find My's People list on Donna's Mac didn't load")
    if not row:
        names = [parse_cell(t["desc"])[0] for t in cells]
        raise FindMyError(f"'{name}' isn't in Find My's People list on Donna's Mac "
                          f"(people there: {', '.join(n for n in names if n) or 'none'}). "
                          "They need to share their location with Donna's Apple ID.")
    rname, place, status, dist = parse_cell(row["desc"])
    others = [t["desc"] for t in texts if t.get("id") != CELL_ID]
    for i, d in enumerate(others):
        if match_name(name, d) and i + 1 < len(others) and "•" in others[i + 1]:
            p2, s2 = parse_subtitle(others[i + 1])
            if p2:
                place, status = p2, s2 or status
            break
    me = next((t["desc"] for t in cells if t["desc"].split(",")[0].strip() == "Me"), "")
    mac = me.split(",", 1)[1].strip() if "," in me else ""
    return Fix(rname, place, status, parse_age(status, now), dist, mac, now)


# ---------------------------------------------------------------- AX layer
def _ax():
    try:
        import ApplicationServices as AS
    except ImportError as e:
        raise FindMyError("the Accessibility bindings aren't installed "
                          "(pip install pyobjc-framework-ApplicationServices)") from e
    return AS


def _attr(AS, el, key):
    err, v = AS.AXUIElementCopyAttributeValue(el, key, None)
    return v if err == 0 else None


def trusted() -> bool:
    try:
        return bool(_ax().AXIsProcessTrusted())
    except FindMyError:
        return False


def _pid() -> int | None:
    from AppKit import NSRunningApplication
    apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(BUNDLE)
    return int(apps[0].processIdentifier()) if apps and len(apps) else None


def _running():
    from AppKit import NSRunningApplication
    apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(BUNDLE)
    return apps[0] if apps and len(apps) else None


def _launch_hidden() -> None:
    # -g: don't bring it to the front (never steals focus). Not -j: a hidden
    # Find My leaves its window empty, so there'd be nothing to read.
    subprocess.run(["open", "-g", "-b", BUNDLE], capture_output=True, timeout=20)


def _unhide() -> None:
    a = _running()
    if a is not None and a.isHidden():
        a.unhide()                # shows the window without activating the app


def _start() -> int:
    _launch_hidden()
    for _ in range(40):
        time.sleep(0.5)
        if (pid := _pid()):
            return pid
    raise FindMyError("Find My isn't running on Donna's Mac and didn't start")


def _restart() -> int:
    """Quit Find My (politely) and start it again: clears a stale 'Paused'."""
    _last_restart[0] = time.monotonic()
    a = _running()
    if a is not None:
        a.terminate()
        for _ in range(30):
            time.sleep(0.5)
            if not _pid():
                break
    return _start()


def _walk(AS, el, out: list, depth: int = 0, sheet: bool = False):
    if depth > 30:
        return
    role = _attr(AS, el, "AXRole")
    if role == "AXStaticText":
        d = _attr(AS, el, "AXDescription") or _attr(AS, el, "AXValue") or ""
        if isinstance(d, str) and d.strip():
            out.append({"desc": d.strip(), "id": _attr(AS, el, "AXIdentifier") or "", "el": el})
    elif role == "AXRadioButton" and _attr(AS, el, "AXDescription") == "People":
        out.append({"desc": "", "id": "tab:People", "el": el, "sel": _attr(AS, el, "AXValue")})
    elif role == "AXButton" and sheet and (_attr(AS, el, "AXDescription") or _attr(AS, el, "AXTitle")) in DISMISS:
        out.append({"desc": "", "id": "sheet:dismiss", "el": el})
    sheet = sheet or role == "AXSheet"
    for c in _attr(AS, el, "AXChildren") or []:
        _walk(AS, c, out, depth + 1, sheet)


def _texts(AS, app) -> list[dict]:
    wins = _attr(AS, app, "AXWindows") or []
    if not wins:
        raise FindMyError("Find My is running on Donna's Mac but has no open window "
                          "(it needs one open, can be behind other windows)")
    out: list = []
    for w in wins:
        _walk(AS, w, out)
    return out


def read_window() -> list[dict]:
    """Every static text in Find My's window(s), for diagnostics: [{"desc", "id"}]."""
    AS = _ax()
    pid = _pid()
    if not pid:
        raise FindMyError("Find My isn't running on Donna's Mac")
    return [{"desc": t["desc"], "id": t["id"]} for t in _texts(AS, AS.AXUIElementCreateApplication(pid))
            if not t["id"].startswith(("tab:", "sheet:"))]


def _ready(AS, pid: int) -> list[dict]:
    """The window's texts once the People list is showing: dismisses onboarding
    sheets ("Not Now") and switches to the People tab on the way."""
    app = AS.AXUIElementCreateApplication(pid)
    deadline = time.monotonic() + LOAD_SECS
    while True:
        try:
            texts = _texts(AS, app)
        except FindMyError:
            texts = []
        acted = False
        for t in texts:
            if t["id"] == "sheet:dismiss" or (t["id"] == "tab:People" and str(t.get("sel")) != "1"):
                AS.AXUIElementPerformAction(t["el"], "AXPress")
                acted = True
                break
        if not acted and any(t["id"] == CELL_ID for t in texts):
            return texts
        if time.monotonic() > deadline:
            if not texts:
                _texts(AS, app)          # raises the "no open window" error
            return texts                 # pick() says the list didn't load
        time.sleep(1)


def _read(AS, pid: int, name: str, refresh: bool) -> Fix:
    texts = _ready(AS, pid)
    row = next((t for t in texts if t["id"] == CELL_ID and match_name(name, parse_cell(t["desc"])[0])), None)
    if row and refresh:
        AS.AXUIElementPerformAction(row["el"], "AXPress")   # select -> Find My refreshes them
        time.sleep(PRESS_WAIT)
        texts = _ready(AS, pid)
    return pick([t for t in texts if not t["id"].startswith(("tab:", "sheet:"))], name)


def lookup(name: str, refresh: bool = True) -> Fix:
    """Read `name`'s location from the Find My app now (cached CACHE_SECS).

    No current fix ("Paused" etc.) can be Find My's own stale state (seen
    2026-09-28: "Paused" until the app was restarted, then "Now"), so then
    Find My is restarted once (at most every RESTART_EVERY) and read again."""
    hit = _cache.get(name)
    if hit and time.monotonic() - hit[0] < CACHE_SECS:
        return hit[1]
    AS = _ax()
    if not AS.AXIsProcessTrusted():
        raise FindMyError("Donna doesn't have Accessibility permission on its Mac yet "
                          "(System Settings > Privacy & Security > Accessibility > python3.12)")
    pid = _pid() or _start()
    _unhide()
    try:
        fix = _read(AS, pid, name, refresh)
    except FindMyError:
        fix = None
    if (fix is None or fix.age_min is None) and time.monotonic() - _last_restart[0] > RESTART_EVERY:
        pid = _restart()
        _unhide()
        fix = _read(AS, pid, name, refresh)
    elif fix is None:
        fix = _read(AS, pid, name, refresh)      # raise the real reason
    _cache[name] = (time.monotonic(), fix)
    return fix


# ---------------------------------------------------------------- Donna-facing
def name_for(person_id: str, pref: str | None = None) -> str:
    if os.environ.get("DONNA_FINDMY") == "0":        # tests, simulators
        return ""
    try:                                             # config.json "findmy": false
        from . import settings as settingsmod
        if not settingsmod.Settings.load().findmy:
            return ""
    except Exception:
        pass
    return (pref or "").strip() or default_name(person_id)


def default_name(person_id: str) -> str:
    """The name Find My shows for this person: people.json "findmy_name";
    for the owner, their Contacts name when none is given. "" = not set up."""
    try:
        from . import persons
        cfg = persons.load()
    except Exception:
        return ""
    for p in cfg["people"]:
        if p["id"] == person_id:
            if p.get("findmy_name"):
                return p["findmy_name"]
            return p["contact"] if person_id == cfg["owner"] else ""
    return ""


def stamp(t: dt.datetime) -> str:
    return t.strftime("%-I:%M %p %a %b %-d").replace(":00 ", " ")


def describe(fix: Fix) -> str:
    who = fix.name.split()[0] if fix.name else "They"
    head = f"{who}'s location from Apple Find My (read live at {stamp(fix.read_at)})"
    if fix.age_min is None:
        return (f"{head}: NO CURRENT LOCATION. Find My shows "
                f"'{fix.status or 'no status'}' (last place shown: {fix.place or 'none'}). "
                "Don't state where they are; say Find My has no current location for them "
                "(e.g. sharing paused or phone offline).")
    when = "just now" if fix.age_min <= 1 else f"{fix.status} (about {stamp(fix.updated_at)})"
    dist = f", {fix.distance} from Donna's Mac" if fix.distance else ""
    if fix.near_mac:
        dist += f" (the Mac is at {fix.mac_place}, so they're right around there)"
    return f"{head}: {fix.place}. Updated {when}; {fix.freshness}{dist}."


def is_city_only(place: str) -> bool:
    """'Springfield, IL' (no street / landmark): coarser than a saved campus default."""
    parts = [p.strip() for p in place.split(",") if p.strip()]
    return len(parts) == 2 and bool(re.fullmatch(r"[A-Z]{2}(?: \d{5})?", parts[1])) \
        and not re.search(r"\d", parts[0])


# ---------------------------------------------------------------- diagnostics
def main(argv: list[str]) -> int:
    """python -m donna findmy [--person <id>] [--name "Name In Find My"] [--dump]"""
    import argparse
    ap = argparse.ArgumentParser(prog="python -m donna findmy")
    ap.add_argument("--person", default="", help="person id (default: the owner)")
    ap.add_argument("--name", default="", help="name as shown in Find My (default: the person's)")
    ap.add_argument("--dump", action="store_true", help="print every text in Find My's window")
    a = ap.parse_args(argv)
    print(f"Accessibility permission: {'yes' if trusted() else 'NO'}")
    print(f"Find My running: {'yes' if _pid() else 'no'}")
    try:
        if a.dump:
            for t in read_window():
                print(f"  [{t['id'] or '-'}] {t['desc']}")
        if not a.person:
            from . import persons
            a.person = persons.owner()
        name = a.name or default_name(a.person)
        if not name:
            print(f"no Find My name for {a.person}; pass --name")
            return 1
        fix = lookup(name)
        print(describe(fix))
        print(f"usable for 'near me': {'yes' if fix.usable else 'no'}")
        return 0
    except FindMyError as e:
        print(f"COULDN'T CHECK: {e}")
        return 1
