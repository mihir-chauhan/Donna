"""Who AJAP applies for: one person, or several sharing this Mac.

Several people can run from one AJAP at once — the same queue, the same
discovery and the same Claude text engine — while everything that is *about* a person
stays theirs alone: profile, resume, Q&A memory, credentials, applications and
recaps, the applied ledger, cover letters, their own browser (a renamed copy of
Chromium, so macOS can pin each person's windows to their own desktop), that
browser's profile and extension copy, a bridge port, their Gmail and their
review-page password.

The registry is data/people.json:

    {"people": [{"id": "me", "name": "Sam", "data_dir": "", "asset_dir": "",
                 "browser_app": "Chromium", "bridge_port": 38765, ...},
                {"id": "alex", "name": "Alex", "data_dir": "people/alex",
                 "asset_dir": "people/alex/asset",
                 "browser_app": "AJAP Chromium 2", "bridge_port": 38767, ...}]}

Paths are relative to the data folder (so the whole folder can move); blank
means person 1's historical place (data/ and asset/).

Without that file there is exactly one, implicit, person "me" whose settings
are the ones in config.json and whose files are where they have always been —
single-person AJAP behaves exactly as before. The file is written the first
time a second person is added (or anything else is saved per person); from
then on each entry owns its person's email/review-password fields, and person
1's values are carried over from config.json at that moment.

How the rest of AJAP uses this:

    household = people.Household.load()
    for person in household.people:
        cfg = person.config(shared)       # effective per-person AppConfig
        store = person.store()            # == Store.for_config(cfg)
        bridge = Bridge.for_config(cfg)   # the person's port and extension

and everything below that finds its files through config.*_for(cfg).
"""
from __future__ import annotations

import copy
import json
import logging
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
from dataclasses import dataclass, field, fields

from . import config

log = logging.getLogger("ajap.people")

PRIMARY_ID = "me"
REGISTRY_NAME = "people.json"
FIRST_BRIDGE_PORT = config.AppConfig.autofill_port      # 38765, person 1
DEFAULT_BROWSER = "Chromium"
BROWSER_COPY_PREFIX = "AJAP Chromium"
CHROMIUM_APP = "/Applications/Chromium.app"
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
              "LaunchServices.framework/Support/lsregister")
PLISTBUDDY = "/usr/libexec/PlistBuddy"

# Person field -> the AppConfig field it overrides in that person's config.
PERSON_OWNED = {
    "browser_app": "browser_app",
    "chrome_profile": "chrome_profile",
    "bridge_port": "autofill_port",
    "email_enabled": "email_enabled",
    "smtp_user": "smtp_user",
    "smtp_password": "smtp_password",
    "notify_email": "notify_email",
    "review_password_hash": "review_password_hash",
    # Not in the first list of per-person settings, but both are facts about
    # one person: the account email used on portals and the LaTeX resume.
    "account_email": "account_email",
    "resume_source_path": "resume_source_path",
    # How AJAP reaches this person: Messages (default) or email, and whom.
    "notify_channel": "notify_channel",
    "imessage_contact": "imessage_contact",
    "imessage_handle": "imessage_handle",
    "imessage_assistant": "imessage_assistant",
    # The inbox AJAP reads for sign-up codes and links is this person's own.
    "inbox_enabled": "inbox_enabled",
    "imap_host": "imap_host",
    "imap_user": "imap_user",
    "imap_password": "imap_password",
}

# The Contacts name each person's messages go to when none is set: their
# "contact" in Donna's data/donna/people.json when Donna is installed next to
# AJAP (blank otherwise). Change it in Settings (Messages).


def default_message_contact(person_id: str) -> str:
    try:
        from donna import persons
        return persons.get(person_id or PRIMARY_ID).contact
    except Exception:
        return ""

PORT_FILE_NAME = "bridge_port.json"
# Written into every extension copy; sync_extension_dir only ever replaces a
# folder carrying it, so it can never wipe a folder it did not make.
COPY_MARKER = ".ajap-extension-copy"


def registry_path() -> str:
    """data/people.json, resolved per call (tests redirect DATA_DIR)."""
    return os.path.join(config.DATA_DIR, REGISTRY_NAME)


def _resolve(path: str) -> str:
    """A people.json path made absolute (relative ones are inside data/)."""
    if not path:
        return ""
    return path if os.path.isabs(path) else os.path.join(config.DATA_DIR, path)


def _relative(path: str, default: str = None) -> str:
    """How a path is written to people.json: blank when it is `default`,
    relative to the data folder when inside it, absolute otherwise."""
    if not path or (default and os.path.abspath(path) == os.path.abspath(default)):
        return ""
    rel = os.path.relpath(os.path.abspath(path), os.path.abspath(config.DATA_DIR))
    return os.path.abspath(path) if rel.startswith("..") else rel


# ------------------------------------------------------------------ person


@dataclass
class Person:
    id: str
    name: str = ""
    data_dir: str = ""        # absolute, resolved
    asset_dir: str = ""       # absolute, resolved
    browser_app: str = DEFAULT_BROWSER
    chrome_profile: str = ""
    bridge_port: int = FIRST_BRIDGE_PORT
    email_enabled: bool = False
    smtp_user: str = ""
    smtp_password: str = ""
    notify_email: str = ""
    review_password_hash: str = ""
    account_email: str = ""
    resume_source_path: str = ""
    notify_channel: str = "imessage"
    imessage_contact: str = ""      # blank = default_message_contact(id)
    imessage_handle: str = ""
    imessage_assistant: str = ""    # blank = assistant.policy default
    inbox_enabled: bool = False
    imap_host: str = ""
    imap_user: str = ""
    imap_password: str = ""
    # True for the stand-in person when people.json does not exist: their
    # settings ARE config.json's, so config() applies no overrides at all.
    implicit: bool = field(default=False, compare=False, repr=False)

    def __post_init__(self):
        self.data_dir = self.data_dir or (
            config.DATA_DIR if self.is_primary
            else os.path.join(config.DATA_DIR, "people", self.id))
        self.asset_dir = self.asset_dir or (
            config.asset_dir_for(None) if self.is_primary
            else os.path.join(self.data_dir, "asset"))
        self.notify_channel = self.notify_channel or "imessage"
        self.imessage_contact = (self.imessage_contact
                                 or default_message_contact(self.id))

    @property
    def is_primary(self) -> bool:
        return self.id == PRIMARY_ID

    # ------------------------------------------------------------- paths

    @property
    def db_path(self) -> str:
        return os.path.join(self.data_dir, "ajap.db")

    @property
    def docs_dir(self) -> str:
        return os.path.join(self.data_dir, "docs")

    @property
    def cover_letters_dir(self) -> str:
        return os.path.join(self.data_dir, "cover_letters")

    @property
    def browser_profile_dir(self) -> str:
        return os.path.join(self.data_dir, "browser-profile")

    @property
    def extension_dir(self) -> str:
        """Person 1 loads the repo's extension/ directly (as always); everyone
        else a synced copy with its own bridge_port.json."""
        if self.is_primary:
            return config.EXTENSION_DIR
        return os.path.join(self.data_dir, "extension")

    @property
    def port_file(self) -> str:
        return os.path.join(self.extension_dir, PORT_FILE_NAME)

    @property
    def ledger_path(self) -> str:
        return os.path.join(self.asset_dir, "applied.json")

    @property
    def profile_json_path(self) -> str:
        return os.path.join(self.asset_dir, "profile.json")

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.docs_dir, self.asset_dir):
            os.makedirs(path, exist_ok=True)

    # ---------------------------------------------------------- wiring

    def store(self):
        """This person's database. The caller closes it."""
        from .db import Store
        self.ensure_dirs()
        return Store(db_path=self.db_path, data_dir=self.data_dir)

    def config(self, shared: config.AppConfig) -> config.AppConfig:
        """The config this person runs with: a copy of the shared config with
        their own settings applied and the runtime path fields filled in.
        `shared` is not modified."""
        cfg = copy.deepcopy(shared)
        if not self.implicit:
            for mine, theirs in PERSON_OWNED.items():
                setattr(cfg, theirs, getattr(self, mine))
        cfg.person_id = self.id
        cfg.person_name = self.name
        cfg.data_dir = self.data_dir
        cfg.asset_dir = self.asset_dir
        cfg.browser_profile_dir = self.browser_profile_dir
        cfg.extension_dir = self.extension_dir
        return cfg

    # ------------------------------------------------------ persistence

    def to_json(self) -> dict:
        out = {f.name: getattr(self, f.name) for f in fields(self)
               if f.name != "implicit"}
        if self.is_primary:
            out["data_dir"] = _relative(self.data_dir, config.DATA_DIR)
            out["asset_dir"] = _relative(self.asset_dir, config.asset_dir_for(None))
        else:
            out["data_dir"] = _relative(self.data_dir)
            out["asset_dir"] = _relative(self.asset_dir)
        return out

    @classmethod
    def from_json(cls, raw: dict) -> "Person":
        known = {f.name for f in fields(cls)} - {"implicit"}
        values = {k: v for k, v in (raw or {}).items() if k in known}
        pid = str(values.get("id") or "").strip()
        if not pid:
            raise ValueError("a person in people.json has no id")
        values["id"] = pid
        # Blank paths are filled in by __post_init__ (the defaults).
        for key in ("data_dir", "asset_dir"):
            values[key] = _resolve(values.get(key, ""))
        values["bridge_port"] = int(values.get("bridge_port") or FIRST_BRIDGE_PORT)
        return cls(**values)


def _profile_name(person: Person) -> str:
    """A display name for the implicit person: their profile, else "Me".
    Read-only — never creates or migrates the database."""
    if os.path.exists(person.db_path):
        try:
            conn = sqlite3.connect(f"file:{person.db_path}?mode=ro", uri=True)
            try:
                rows = dict(conn.execute(
                    "SELECT key, value FROM profile WHERE key IN "
                    "('preferred_name','first_name','full_name')").fetchall())
            finally:
                conn.close()
            for key in ("preferred_name", "first_name", "full_name"):
                if (rows.get(key) or "").strip():
                    return rows[key].strip()
        except sqlite3.Error:
            pass
    try:
        with open(person.profile_json_path, encoding="utf-8") as fh:
            personal = (json.load(fh) or {}).get("personal") or {}
        for key in ("preferred_name", "first_name", "full_name"):
            if str(personal.get(key) or "").strip():
                return str(personal[key]).strip()
    except (OSError, ValueError, AttributeError):
        pass
    return "Me"


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug[:32].strip("-") or "person"


# --------------------------------------------------------------- household


class Household:
    """The registry. add/update/remove write people.json immediately."""

    def __init__(self, people: list, path: str = None, explicit: bool = False,
                 shared: config.AppConfig = None):
        self.people = list(people)
        self.path = path or registry_path()
        # False: people.json does not exist and `people` is the implicit "me".
        self.explicit = explicit
        self._shared = shared

    @classmethod
    def load(cls, path: str = None,
             shared: config.AppConfig = None) -> "Household":
        """Read people.json; without it, the implicit single person "me"
        built from `shared` (default: config.json)."""
        path = path or registry_path()
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh) or {}
            people = [Person.from_json(p) for p in raw.get("people") or []]
            if not any(p.is_primary for p in people):
                raise ValueError(f"{path} has no person {PRIMARY_ID!r}")
            people.sort(key=lambda p: not p.is_primary)    # person 1 first
            return cls(people, path, explicit=True, shared=shared)
        shared = shared if shared is not None else config.AppConfig.load()
        me = Person(PRIMARY_ID, implicit=True,
                    **{mine: getattr(shared, theirs)
                       for mine, theirs in PERSON_OWNED.items()})
        me.name = _profile_name(me)
        return cls([me], path, explicit=False, shared=shared)

    def save(self, path: str = None) -> None:
        """Write people.json atomically. The first save turns the implicit
        person into a real entry, taking their settings from config.json."""
        path = path or self.path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        for person in self.people:
            person.implicit = False
        data = {"people": [p.to_json() for p in self.people]}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
        self.path, self.explicit = path, True

    # ---------------------------------------------------------- lookups

    @property
    def primary(self) -> Person:
        return next(p for p in self.people if p.is_primary)

    @property
    def ids(self) -> list:
        return [p.id for p in self.people]

    def get(self, person_id: str) -> Person | None:
        return next((p for p in self.people if p.id == person_id), None)

    def require(self, person_id: str) -> Person:
        person = self.get(person_id)
        if person is None:
            raise KeyError(f"no person {person_id!r} (have: "
                           f"{', '.join(self.ids)})")
        return person

    def configs(self, shared: config.AppConfig = None) -> dict:
        """{person id: effective config} for everyone, in order."""
        shared = shared or self.shared_config()
        return {p.id: p.config(shared) for p in self.people}

    def shared_config(self) -> config.AppConfig:
        """The shared settings (config.json) this household was loaded with."""
        if self._shared is None:
            self._shared = config.AppConfig.load()
        return self._shared

    # ---------------------------------------------------------- changes

    def _next_port(self) -> int:
        # The review page's port, and its default in case it moves back.
        taken = {p.bridge_port for p in self.people}
        taken |= {int(getattr(self.shared_config(), "review_port", 0) or 0),
                  config.AppConfig.review_port}
        port = FIRST_BRIDGE_PORT
        while port in taken:
            port += 1
        return port

    def _next_browser(self) -> str:
        taken = {p.browser_app for p in self.people}
        n = len(self.people) + 1
        while f"{BROWSER_COPY_PREFIX} {n}" in taken:
            n += 1
        return f"{BROWSER_COPY_PREFIX} {n}"

    def _new_id(self, name: str) -> str:
        base = slugify(name)
        if base == PRIMARY_ID:
            base = "person"
        pid, n = base, 2
        while self.get(pid) is not None:
            pid, n = f"{base}-{n}", n + 1
        return pid

    def add(self, name: str) -> Person:
        """A new, empty person: an id from the name, their own folder under
        data/people/<id>/, the next free bridge port (skipping everyone
        else's and the review page's) and "AJAP Chromium <n>" as their
        browser. Saves people.json. The browser copy itself is made by
        make_browser_app(person.browser_app, slug=person.id)."""
        name = (name or "").strip()
        if not name:
            raise ValueError("a person needs a name")
        person = Person(self._new_id(name), name=name,
                        browser_app=self._next_browser(),
                        bridge_port=self._next_port())
        person.ensure_dirs()
        self.people.append(person)
        self.save()
        log.info("added person %s (%s) on port %s with %s", person.id, name,
                 person.bridge_port, person.browser_app)
        return person

    def update(self, person_id: str, **values) -> Person:
        """Change a person's own settings (name, browser_app, bridge_port,
        email fields, ...). Saves people.json."""
        person = self.require(person_id)
        allowed = {"name", *PERSON_OWNED}
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"not a person setting: {', '.join(sorted(unknown))}")
        for key, value in values.items():
            setattr(person, key, value)
        self.save()
        return person

    def remove(self, person_id: str, delete_data: bool = False) -> Person:
        """Take a person out of the registry. Their folder is kept unless
        `delete_data` — and person 1 can never be removed."""
        person = self.require(person_id)
        if person.is_primary:
            raise ValueError("person 1 cannot be removed")
        self.people.remove(person)
        self.save()
        if delete_data and os.path.isdir(person.data_dir):
            shutil.rmtree(person.data_dir, ignore_errors=True)
        return person


# ------------------------------------------------------------ module helpers


def effective_config(person_id: str = None,
                     shared: config.AppConfig = None,
                     household: Household = None) -> config.AppConfig:
    """The config one person runs with (default: person 1)."""
    shared = shared if shared is not None else config.AppConfig.load()
    household = household or Household.load(shared=shared)
    person = household.require(person_id) if person_id else household.primary
    return person.config(shared)


def save_config(cfg, path: str = None) -> bool:
    """AppConfig.save() for a per-person config. Returns False when there is
    no people.json (or no such person) and the caller should save normally.

    Writes the person-owned fields to their people.json entry, and every other
    field to config.json with the person-owned ones left as they are there.
    """
    household = Household.load()
    person = household.get(getattr(cfg, "person_id", "")) \
        if household.explicit else None
    if person is None:
        return False
    for mine, theirs in PERSON_OWNED.items():
        setattr(person, mine, getattr(cfg, theirs))
    household.save()
    on_disk = config.AppConfig.load(path)
    shared = copy.deepcopy(cfg)
    for theirs in PERSON_OWNED.values():
        setattr(shared, theirs, getattr(on_disk, theirs))
    shared.write(path)
    return True


# --------------------------------------------------------------- extension


def _manifest_version(extension_dir: str) -> str:
    try:
        with open(os.path.join(extension_dir, "manifest.json")) as fh:
            return str(json.load(fh).get("version", ""))
    except (OSError, ValueError):
        return ""


def sync_extension_dir(dest: str, source: str = None) -> bool:
    """Make `dest` a copy of the repo's extension when it is missing or its
    manifest version differs. The copy's bridge_port.json is kept. Returns
    whether anything was copied. A copy of the source onto itself is a no-op.

    Only the version is compared: bump manifest.json's version to ship an
    extension change to everyone's copy (the same rule that clears the
    browser's cached worker, see browser.drop_stale_worker_cache).
    """
    source = source or config.EXTENSION_DIR
    if os.path.abspath(dest) == os.path.abspath(source):
        return False
    wanted = _manifest_version(source)
    if not wanted:
        log.warning("no extension to copy at %s", source)
        return False
    if os.path.isdir(dest) and _manifest_version(dest) == wanted:
        return False
    if os.path.isdir(dest) and os.listdir(dest) \
            and not os.path.exists(os.path.join(dest, COPY_MARKER)):
        log.warning("%s is not an extension copy AJAP made — left alone", dest)
        return False
    port_file = os.path.join(dest, PORT_FILE_NAME)
    port = None
    if os.path.exists(port_file):
        with open(port_file, "rb") as fh:
            port = fh.read()
    staging = dest.rstrip(os.sep) + ".syncing"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    shutil.copytree(source, staging,
                    ignore=shutil.ignore_patterns(PORT_FILE_NAME, COPY_MARKER,
                                                 ".DS_Store"))
    if port is not None:
        with open(os.path.join(staging, PORT_FILE_NAME), "wb") as fh:
            fh.write(port)
    with open(os.path.join(staging, COPY_MARKER), "w") as fh:
        fh.write(source)
    shutil.rmtree(dest, ignore_errors=True)
    os.replace(staging, dest)
    log.info("extension copy at %s updated to v%s", dest, wanted)
    return True


def sync_extension(person: Person) -> bool:
    """Keep this person's extension copy current. See sync_extension_dir."""
    return sync_extension_dir(person.extension_dir)


def is_managed_extension(path: str) -> bool:
    """Whether `path` is an extension copy AJAP keeps (inside the data
    folder), as opposed to the repo's extension/ or a folder someone else
    owns (a test harness's copy) that must be left exactly as it is."""
    try:
        rel = os.path.relpath(os.path.abspath(path),
                              os.path.abspath(config.DATA_DIR))
    except ValueError:
        return False
    return not rel.startswith("..") and rel != "."


def sync_managed_extension(path: str) -> bool:
    """sync_extension_dir for a managed copy; never raises (logs instead)."""
    if not path or not is_managed_extension(path):
        return False
    try:
        return sync_extension_dir(path)
    except OSError as e:
        log.warning("could not update the extension copy at %s: %s", path, e)
        return False


# ----------------------------------------------------------- browser copies


def bundle_id_for(slug: str) -> str:
    return "org.chromium.Chromium.ajap-" + slugify(slug)


def browser_copy_path(name: str, dest_dir: str = None) -> str:
    dest_dir = dest_dir or os.path.expanduser("~/Applications")
    return os.path.join(dest_dir, f"{name}.app")


def make_browser_app(name: str, slug: str = None, source: str = CHROMIUM_APP,
                     dest_dir: str = None, replace: bool = False,
                     run=subprocess.run) -> str:
    """Copy Chromium to ~/Applications/<name>.app as a separate macOS app.

    Its own CFBundleIdentifier is what lets the Dock's "Options > Assign To:
    Desktop N" pin each person's browser to their own desktop, and lets
    AppleScript ("tell application <name>") reach exactly one person's
    windows. Renamed, re-signed ad hoc (the copy's Info.plist changed, which
    breaks the original signature) and registered with LaunchServices so
    `open -a <name>` finds it at once. An existing copy is kept unless
    `replace`. Returns the app's path; raises RuntimeError on failure.
    """
    if not os.path.isdir(source):
        raise RuntimeError(f"{source} not found — install Chromium first "
                           f"(brew install --cask chromium)")
    dest = browser_copy_path(name, dest_dir)
    bundle_id = bundle_id_for(slug or name)

    def step(cmd: list, what: str, check: bool = True):
        out = run(cmd, capture_output=True, text=True)
        if check and out.returncode != 0:
            raise RuntimeError(f"{what} failed: "
                               f"{(out.stderr or out.stdout or '').strip()}")
        return out

    if os.path.exists(dest) and replace:
        shutil.rmtree(dest)
    if not os.path.exists(dest):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        step(["ditto", source, dest], "copying Chromium")
    plist = os.path.join(dest, "Contents", "Info.plist")
    for key, value in (("CFBundleIdentifier", bundle_id),
                       ("CFBundleName", name), ("CFBundleDisplayName", name)):
        if step([PLISTBUDDY, "-c", f"Set :{key} {value}", plist],
                f"setting {key}", check=False).returncode != 0:
            step([PLISTBUDDY, "-c", f"Add :{key} string {value}", plist],
                 f"adding {key}")
    # A copy made from a downloaded app inherits its quarantine flag, and
    # Gatekeeper would then refuse the re-signed copy. Best effort.
    step(["xattr", "-cr", dest], "clearing quarantine", check=False)
    step(["codesign", "--force", "--deep", "--sign", "-", dest], "re-signing")
    step([LSREGISTER, "-f", dest], "registering with LaunchServices",
         check=False)
    log.info("browser copy %s ready (%s)", dest, bundle_id)
    return dest


def app_bundle_id(app_path: str) -> str:
    try:
        with open(os.path.join(app_path, "Contents", "Info.plist"), "rb") as fh:
            return str(plistlib.load(fh).get("CFBundleIdentifier") or "")
    except (OSError, ValueError, plistlib.InvalidFileException):
        return ""
