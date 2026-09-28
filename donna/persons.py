"""The people Donna works for: configuration, not code.

data/donna/people.json (written by `python -m donna onboard`, or by the
import tool when moving from another Mac):

    {"version": 1, "owner": "alex", "people": [
      {"id": "alex", "name": "Alex", "contact": "Alex Rivera",
       "calendar": "outlook", "handles": ["+15555550100"],
       "findmy_name": "Alex Rivera"},
      {"id": "me", "name": "Sam", "contact": "Sam Lee", "calendar": "google"}]}

  id           stable id: data/donna/<id>/ holds their memory, AJAP person id
  name         first name Donna uses (also their workspace ~/Donna/<name>)
  contact      their name in the Contacts app (handles are resolved from it)
  calendar     "outlook" | "google" | "none"
  handles      optional phone numbers / Apple ID emails that are theirs
  findmy_name  optional name shown in Find My (default: contact)

"owner" is the person the proactive loop, FaceTime calls, Find My,
Instagram and workout calls serve. One person is fine; with two or more
each gets their own 1:1 chat and nothing leaks between them.

This Mac's Messages is signed into Donna's own Apple ID. Each person's chat
is an ordinary 1:1 chat between Donna and their handle: their messages
arrive is_from_me=0 from that handle, and every is_from_me=1 row is Donna's
own outgoing text. Group chats and anyone else are ignored.

Without people.json the names in AJAP's data/people.json registry are used
(id + name; contact = name); without either, NotConfigured says to run the
onboarding. DONNA_PEOPLE_FILE points at another file (tests).
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field

VERSION = 1
CALENDARS = ("outlook", "google", "none")
FILE_NAME = "people.json"


class NotConfigured(RuntimeError):
    """No people.json (and no AJAP registry to fall back on)."""


@dataclass(frozen=True)
class Person:
    id: str
    name: str            # what Donna calls them
    contact: str         # their name in the Contacts app
    workspace: str       # where Donna builds things for them
    calendar: str = "none"
    handles: tuple = field(default_factory=tuple)
    findmy_name: str = ""


def workspace_root() -> str:
    """~/Donna (DONNA_WORKSPACE_ROOT overrides: tests, the simulator)."""
    return os.environ.get("DONNA_WORKSPACE_ROOT") or \
        os.path.expanduser("~/Donna")


def path(root: str = None) -> str:
    """Where people.json is read from."""
    if root is None and os.environ.get("DONNA_PEOPLE_FILE"):
        return os.environ["DONNA_PEOPLE_FILE"]
    from . import settings as settingsmod
    return os.path.join(root or settingsmod.data_root(), FILE_NAME)


# ------------------------------------------------------------ parsing

def validate(raw: dict) -> dict:
    """people.json contents, checked and normalised (raises ValueError)."""
    if not isinstance(raw, dict):
        raise ValueError("people.json must be a JSON object")
    people = raw.get("people")
    if not isinstance(people, list) or not people:
        raise ValueError("people.json needs a non-empty \"people\" list")
    out, seen = [], set()
    for p in people:
        if not isinstance(p, dict):
            raise ValueError("each person must be an object")
        pid = str(p.get("id") or "").strip()
        name = str(p.get("name") or "").strip()
        if not pid or not name:
            raise ValueError("each person needs an \"id\" and a \"name\"")
        if pid in seen:
            raise ValueError(f"duplicate person id {pid!r}")
        if "/" in pid or pid.startswith("."):
            raise ValueError(f"bad person id {pid!r}")
        seen.add(pid)
        cal = str(p.get("calendar") or "none").strip().lower()
        if cal not in CALENDARS:
            raise ValueError(f"{pid}: calendar must be one of "
                             f"{', '.join(CALENDARS)}")
        handles = p.get("handles") or []
        if isinstance(handles, str):
            handles = [handles]
        out.append({"id": pid, "name": name,
                    "contact": str(p.get("contact") or name).strip(),
                    "calendar": cal,
                    "handles": [str(h).strip() for h in handles
                                if str(h).strip()],
                    "findmy_name": str(p.get("findmy_name") or "").strip()})
    owner = str(raw.get("owner") or out[0]["id"]).strip()
    if owner not in seen:
        raise ValueError(f"owner {owner!r} is not one of the people")
    return {"version": int(raw.get("version") or VERSION), "owner": owner,
            "people": out}


def dump(cfg: dict, root: str = None) -> str:
    """Write people.json (validated, atomically). Returns the path."""
    cfg = validate(cfg)
    p = path(root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    data = {"version": cfg["version"], "owner": cfg["owner"], "people": []}
    for person in cfg["people"]:
        row = {k: person[k] for k in ("id", "name", "contact", "calendar")}
        if person["handles"]:
            row["handles"] = person["handles"]
        if person["findmy_name"]:
            row["findmy_name"] = person["findmy_name"]
        data["people"].append(row)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, p)
    reset()
    return p


def _from_ajap() -> dict | None:
    """Fallback: the people in AJAP's data/people.json registry."""
    try:
        from ajap import config as ajap_config
        reg = os.path.join(ajap_config.DATA_DIR, "people.json")
        with open(reg, encoding="utf-8") as fh:
            raw = json.load(fh) or {}
    except Exception:
        return None
    people = [{"id": str(p.get("id") or ""),
               "name": str(p.get("name") or p.get("id") or "").split()[0]
               if (p.get("name") or p.get("id")) else "",
               "contact": str(p.get("imessage_contact") or p.get("name")
                              or "")}
              for p in raw.get("people") or [] if p.get("id")]
    if not people:
        return None
    try:
        return validate({"people": people})
    except ValueError:
        return None


_lock = threading.Lock()
_cache: dict = {}


def reset() -> None:
    """Forget the cached config (after writing people.json; tests)."""
    with _lock:
        _cache.clear()


def load(root: str = None) -> dict:
    """The validated config: {"version", "owner", "people": [...]}.
    Re-read when the file changes."""
    p = path(root)
    try:
        mtime = os.stat(p).st_mtime_ns
    except OSError:
        mtime = None
    key = (p, mtime)
    with _lock:
        if key in _cache:
            return _cache[key]
    if mtime is not None:
        try:
            with open(p, encoding="utf-8") as fh:
                cfg = validate(json.load(fh))
        except (OSError, ValueError) as e:
            raise NotConfigured(f"{p} is not valid ({e}); fix it or run "
                                "`python -m donna onboard`") from e
    else:
        cfg = _from_ajap()
        if cfg is None:
            raise NotConfigured(
                f"No people configured ({p} is missing). Run "
                "`python -m donna onboard` to set up who Donna works for.")
    with _lock:
        _cache.clear()
        _cache[key] = cfg
    return cfg


def configured(root: str = None) -> bool:
    try:
        load(root)
        return True
    except NotConfigured:
        return False


# ------------------------------------------------------------ lookups

def ids() -> tuple:
    return tuple(p["id"] for p in load()["people"])


def owner() -> str:
    """The person proactive features, calls, Find My and Instagram serve."""
    return load()["owner"]


def get(person_id: str) -> Person:
    for p in load()["people"]:
        if p["id"] == person_id:
            return Person(p["id"], p["name"], p["contact"],
                          os.path.join(workspace_root(), p["name"]),
                          p["calendar"], tuple(p["handles"]),
                          p["findmy_name"] or p["contact"])
    raise KeyError(f"no person {person_id!r} in {path()}")


def others(person_id: str) -> list:
    """Everyone else Donna works for (may be empty)."""
    return [get(pid) for pid in ids() if pid != person_id]


def other(person_id: str) -> Person | None:
    """The first other person, or None when Donna works for one person."""
    rest = others(person_id)
    return rest[0] if rest else None


def calendar_route(person_id: str) -> str:
    """"outlook" | "google" | "none" for this person."""
    try:
        return get(person_id).calendar
    except KeyError:
        return "none"


def by_name(name: str) -> str:
    """The id of the person called `name` (first name or contact), or ''."""
    low = str(name or "").strip().lower()
    for p in load()["people"]:
        if low in (p["id"].lower(), p["name"].lower(), p["contact"].lower()):
            return p["id"]
    return ""


def __getattr__(name: str):
    # Read on use, so a re-onboarded people.json is picked up without
    # restarting (and modules can still say persons.IDS / persons.OWNER).
    if name == "IDS":
        return ids()
    if name == "OWNER":
        return owner()
    if name == "PEOPLE":
        return {pid: get(pid) for pid in ids()}
    raise AttributeError(name)
