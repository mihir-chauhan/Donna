"""First-run setup (re-runnable): `python -m donna onboard`.

Interactive by default; `--non-interactive --from answers.json` for scripts
and tests. Writes:

    data/donna/people.json        who Donna works for (persons.py)
    data/donna/config.json        settings (merged into what's there)
    data/donna/<id>/profile.md    each person's profile (kept if it exists)
    .env                          API keys (only the keys you give; values
                                  are never printed)

answers.json (every key optional except people):

    {"people": [{"name": "Alex", "contact": "Alex Rivera",
                 "handles": ["+15555550100"], "calendar": "outlook",
                 "id": "alex", "findmy_name": "Alex Rivera",
                 "sso_user": "alex@example.edu", "profile": "free text"}],
     "owner": "alex",
     "timezone": "America/Chicago",
     "quiet_hours": {"enabled": true, "start": 0, "end": 8},
     "school_name": "State University",
     "brightspace_url": "https://school.brightspace.com",
     "home_location": {"name": "Springfield, IL", "lat": 39.8, "lon": -89.65},
     "integrations": {"findmy": true, "calls": true, "jobs": false,
                      "instagram": false},
     "env": {"GROQ_API_KEY": "..."}}

`--dry-run` validates the answers and prints what would be written
without writing anything (used by the clean-room install test).

The first person is the owner unless "owner" says otherwise; their id
defaults to "me" (AJAP's person 1), everyone else's to their name in lower
case. Nothing here signs in to anything: it prints the `python -m donna
login ...` commands to run next, and the macOS permissions to grant.
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import re
import sys

from . import persons, profile
from . import settings as settingsmod

ENV_KEYS = {
    "ANTHROPIC_API_KEY": "Anthropic API key (optional: Donna uses your "
                         "Claude Code login; AJAP's paid engines use this)",
    "OPENAI_API_KEY": "OpenAI API key (optional: AJAP's computer-use engine)",
    "GOOGLE_MAPS_API_KEY": "Google Maps API key (optional: places/hours)",
    "CEREBRAS_API_KEY": "Cerebras key (optional free model)",
    "GROQ_API_KEY": "Groq key (optional free model)",
    "GEMINI_API_KEY": "Gemini key (optional free model)",
    "OPENROUTER_API_KEY": "OpenRouter key (optional free model)",
}
# Optional integrations the wizard can switch on or off (config.json keys in
# settings_updates). Calendar/email (Outlook or Google) is per person, and
# Brightspace is on when brightspace_url is set.
INTEGRATIONS = {
    "findmy": "Apple Find My: 'where am I' / 'near me' from your live location",
    "calls": "FaceTime Audio calls with Donna (needs BlackHole, docs/CALLS.md)",
    "jobs": "the AJAP job-application helper (docs/AJAP.md)",
    "instagram": "Instagram DMs / feed reading (docs/INSTAGRAM.md)",
}
_ID_OK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class OnboardError(ValueError):
    pass


# ------------------------------------------------------------ pure parts

def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    return s[:32] or "person"


def build_people(answers: dict) -> dict:
    """people.json contents from the answers (validated)."""
    rows = answers.get("people") or []
    if not rows:
        raise OnboardError("at least one person is needed")
    people, used = [], set()
    for i, r in enumerate(rows):
        name = str(r.get("name") or "").strip()
        if not name:
            raise OnboardError(f"person {i + 1} has no name")
        pid = str(r.get("id") or "").strip().lower() or \
            ("me" if i == 0 else slug(name))
        if not _ID_OK.match(pid):
            raise OnboardError(f"bad id {pid!r} (a-z, 0-9, - and _)")
        base, n = pid, 2
        while pid in used:
            pid, n = f"{base}-{n}", n + 1
        used.add(pid)
        handles = r.get("handles") or []
        if isinstance(handles, str):
            handles = [h for h in re.split(r"[,\s]+", handles) if h]
        row = {"id": pid, "name": name.split()[0] if " " in name and
               not r.get("contact") else name,
               "contact": str(r.get("contact") or name).strip(),
               "calendar": str(r.get("calendar") or "none").lower(),
               "handles": [str(h).strip() for h in handles if str(h).strip()]}
        if r.get("findmy_name"):
            row["findmy_name"] = str(r["findmy_name"]).strip()
        people.append(row)
    owner = str(answers.get("owner") or people[0]["id"]).strip()
    try:
        return persons.validate({"version": persons.VERSION, "owner": owner,
                                 "people": people})
    except ValueError as e:
        raise OnboardError(str(e)) from e


def settings_updates(answers: dict, people: dict) -> dict:
    """The config.json keys the answers set."""
    out = {}
    tz = str(answers.get("timezone") or "").strip()
    if tz:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception as e:
            raise OnboardError(f"unknown timezone {tz!r}") from e
        out["quiet_tz"] = tz
    q = answers.get("quiet_hours")
    if isinstance(q, dict):
        if "enabled" in q:
            out["quiet_hours"] = bool(q["enabled"])
        for k, key in (("start", "quiet_start_hour"), ("end", "quiet_end_hour")):
            if k in q:
                try:
                    h = int(q[k])
                except (TypeError, ValueError):
                    raise OnboardError(f"quiet hours {k} must be a whole "
                                       "hour 0-23") from None
                if not 0 <= h <= 23:
                    raise OnboardError(f"quiet hours {k} must be 0-23")
                out[key] = h
    for k in ("school_name", "brightspace_url", "github_repo",
              "instagram_account", "agent_prefix"):
        if answers.get(k) is not None and str(answers.get(k)).strip():
            v = str(answers[k]).strip()
            if k == "brightspace_url":
                if not v.startswith("https://"):
                    raise OnboardError("brightspace_url must start with https://")
                v = v.rstrip("/")
            out[k] = v
    home = answers.get("home_location")
    if isinstance(home, dict) and home.get("name"):
        try:
            out["home_location"] = {"name": str(home["name"]),
                                    "lat": float(home["lat"]),
                                    "lon": float(home["lon"])}
        except (KeyError, TypeError, ValueError) as e:
            raise OnboardError("home_location needs name, lat and lon") from e
    integ = answers.get("integrations")
    if isinstance(integ, dict):
        unknown = set(integ) - set(INTEGRATIONS)
        if unknown:
            raise OnboardError("unknown integration(s): " + ", ".join(sorted(unknown))
                               + " (known: " + ", ".join(INTEGRATIONS) + ")")
        if "findmy" in integ:
            out["findmy"] = bool(integ["findmy"])
        if "calls" in integ:
            out["call_people"] = [people["owner"]] if integ["calls"] else []
        if "jobs" in integ:
            out["ajap_host"] = out["ajap_autostart"] = bool(integ["jobs"])
        if "instagram" in integ:
            out["instagram"] = bool(integ["instagram"])
    sso = {}
    for raw, row in zip(answers.get("people") or [], people["people"]):
        if raw.get("sso_user"):
            sso[row["id"]] = str(raw["sso_user"]).strip()
    if sso:
        out["sso_users"] = sso
    return out


def merge_config(root: str, updates: dict) -> str:
    """Write updates into data/donna/config.json, keeping everything else."""
    path = os.path.join(root, "config.json")
    try:
        with open(path) as fh:
            cur = json.load(fh) or {}
    except (OSError, ValueError):
        cur = {}
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(cur.get(k), dict):
            cur[k] = {**cur[k], **v}
        else:
            cur[k] = v
    os.makedirs(root, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(cur, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def write_env(path: str, values: dict) -> list:
    """Set KEY=value lines in .env (created 0600; other lines kept).
    Returns the key NAMES written (never the values)."""
    values = {k: str(v).strip() for k, v in (values or {}).items()
              if str(v or "").strip()}
    for k in values:
        if not re.match(r"^[A-Z][A-Z0-9_]*$", k):
            raise OnboardError(f"bad env var name {k!r}")
        if "\n" in values[k]:
            raise OnboardError(f"{k}: value has a newline")
    if not values:
        return []
    lines = []
    if os.path.exists(path):
        with open(path) as fh:
            lines = fh.read().splitlines()
    done = set()
    for i, line in enumerate(lines):
        m = re.match(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=", line)
        if m and m.group(1) in values:
            lines[i] = f"{m.group(1)}={values[m.group(1)]}"
            done.add(m.group(1))
    lines += [f"{k}={v}" for k, v in values.items() if k not in done]
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(path + ".tmp", path)
    os.chmod(path, 0o600)
    return sorted(values)


def profile_seed(row: dict, raw: dict, settings_upd: dict) -> str:
    """A starting profile.md from the answers and the template."""
    tmpl = os.path.join(settingsmod.REPO, "config", "profile.example.md")
    body = str(raw.get("profile") or "").strip()
    head = [f"# {row['contact']}", "",
            f"<!-- Donna reads this file into her prompts. Edit freely. "
            f"Written by `python -m donna onboard` on "
            f"{dt.date.today().isoformat()}. -->", ""]
    if body:
        return "\n".join(head + [body]) + "\n"
    try:
        with open(tmpl) as fh:
            t = fh.read()
    except OSError:
        t = "## About me\n\n## Projects\n\n## People who matter\n"
    t = t.replace("{{NAME}}", row["name"]).replace(
        "{{SCHOOL}}", settings_upd.get("school_name", "") or "(school or work)")
    return "\n".join(head) + "\n" + t


def plan(answers: dict) -> dict:
    """Everything apply() would write, computed without touching disk."""
    people = build_people(answers)
    upd = settings_updates(answers, people)
    bad = [k for k in (answers.get("env") or {}) if not re.fullmatch(r"[A-Z][A-Z0-9_]*", str(k))]
    if bad:
        raise OnboardError("bad .env key name(s): " + ", ".join(map(str, bad)))
    return {"people": people, "config": upd,
            "env_keys": sorted(k for k, v in (answers.get("env") or {}).items() if v),
            "owner": people["owner"], "ids": [p["id"] for p in people["people"]],
            "calendars": {p["id"]: p["calendar"] for p in people["people"]}}


def apply(answers: dict, root: str = None, env_path: str = None,
          overwrite_profiles: bool = False) -> dict:
    """Do the whole onboarding from answers. Returns what was written."""
    root = root or settingsmod.data_root()
    people = build_people(answers)
    upd = settings_updates(answers, people)
    os.makedirs(root, exist_ok=True)
    people_path = persons.dump(people, root=root)
    cfg_path = merge_config(root, upd)
    profiles = []
    for raw, row in zip(answers.get("people") or [], people["people"]):
        p = profile.path(row["id"], root)
        existed = os.path.exists(p)
        profile.write(row["id"], profile_seed(row, raw, upd), root=root,
                      overwrite=overwrite_profiles or bool(raw.get("profile")))
        profiles.append((p, "kept" if existed and not (
            overwrite_profiles or raw.get("profile")) else "written"))
        for sub in ("notes",):
            os.makedirs(os.path.join(root, row["id"], sub), exist_ok=True)
        os.makedirs(os.path.join(persons.workspace_root(), row["name"]),
                    exist_ok=True)
    env_written = write_env(env_path or os.path.join(settingsmod.REPO, ".env"),
                            answers.get("env") or {})
    return {"people": people_path, "config": cfg_path, "profiles": profiles,
            "env_keys": env_written, "owner": people["owner"],
            "ids": [p["id"] for p in people["people"]],
            "calendars": {p["id"]: p["calendar"] for p in people["people"]}}


def next_steps(result: dict, answers: dict) -> list:
    out = []
    for pid, cal in result["calendars"].items():
        if cal in ("outlook", "google"):
            out.append(f"python -m donna login {cal} --person {pid}")
    if answers.get("brightspace_url"):
        for pid in result["ids"]:
            out.append(f"python -m donna login brightspace --person {pid}"
                       "   (when you want Brightspace for them)")
    out += ["python -m donna doctor",
            "python -m donna agents install   (start Donna at login)"]
    return out


PERMISSIONS = """macOS permissions Donna needs (System Settings > Privacy & Security):
  Full Disk Access   the python Donna runs (.venv/bin/python's real binary,
                     often /opt/homebrew/Cellar/python@3.12/.../Python.app):
                     reads ~/Library/Messages/chat.db (incoming texts).
  Automation         Messages and Contacts (asked on the first send / lookup).
  Accessibility      the same python: Find My locations, FaceTime answer button.
  Microphone         "Donna Ears.app" (FaceTime calls; asked when it first runs).
Messages on this Mac must be signed in to the Apple ID Donna texts FROM (her
own Apple ID, not yours): people text that address/number to reach her."""


def permission_checks() -> list:
    """(name, ok, detail) for what can be checked without prompting."""
    out = []
    try:
        from ajap import chatdb
        status, detail = chatdb.cached_access(max_age=0.0)
        out.append(("Full Disk Access (chat.db)", status == chatdb.OK,
                    detail if status != chatdb.OK else "readable"))
    except Exception as e:
        out.append(("Full Disk Access (chat.db)", False, str(e)[:120]))
    try:
        from . import _cap_findmy
        ok = bool(_cap_findmy.trusted())
        out.append(("Accessibility", ok, "granted" if ok else
                    "not granted to this python"))
    except Exception as e:
        out.append(("Accessibility", False, f"can't check ({str(e)[:80]})"))
    return out


# ------------------------------------------------------------ interactive

def _hour(q: str, default: int) -> int:
    while True:
        v = _ask(q, str(default))
        try:
            h = int(v)
            if 0 <= h <= 23:
                return h
        except ValueError:
            pass
        print("   a whole hour from 0 to 23, please")


def _ask(prompt: str, default: str = "", secret: bool = False) -> str:
    suffix = f" [{default}]" if default and not secret else ""
    try:
        if secret:
            got = getpass.getpass(f"{prompt}{' (Enter to skip)'}: ")
        else:
            got = input(f"{prompt}{suffix}: ")
    except EOFError:
        got = ""
    return (got or "").strip() or ("" if secret else default)


def _yes(prompt: str, default: bool = False) -> bool:
    got = _ask(prompt + (" (Y/n)" if default else " (y/N)"), "")
    return default if not got else got.lower().startswith("y")


def _ask_person(i: int, existing: dict | None) -> dict:
    ex = existing or {}
    who = "you (the owner)" if i == 0 else "the second person"
    print(f"\n-- Person {i + 1}: {who}")
    name = _ask("First name Donna should use", ex.get("name", ""))
    contact = _ask("Their name in the Contacts app", ex.get("contact") or name)
    handles = _ask("Their iMessage phone number or Apple ID email "
                   "(comma-separated; blank = look it up in Contacts)",
                   ", ".join(ex.get("handles") or []))
    cal = ""
    while cal not in persons.CALENDARS:
        cal = _ask("Email + calendar account: outlook (Microsoft 365), google or none",
                   ex.get("calendar") or "none").lower()
    row = {"name": name, "contact": contact, "handles": handles,
           "calendar": cal}
    if ex.get("id"):
        row["id"] = ex["id"]
    fm = _ask("Name shown for them in Find My (blank = their Contacts name)",
              ex.get("findmy_name", ""))
    if fm:
        row["findmy_name"] = fm
    return row


def _config_has(root: str, key: str) -> bool:
    try:
        with open(os.path.join(root, "config.json")) as fh:
            return key in json.load(fh)
    except (OSError, ValueError):
        return False


def interactive(root: str) -> dict:
    print("Donna onboarding. Re-run any time; existing files are updated.\n")
    print(PERMISSIONS + "\n")
    try:
        cur = persons.load(root) if os.path.exists(
            os.path.join(root, persons.FILE_NAME)) else None
    except persons.NotConfigured:
        cur = None
    cur_people = (cur or {}).get("people") or []
    answers = {"people": [_ask_person(0, cur_people[0] if cur_people else None)]}
    if _yes("Add a second person (their own 1:1 chat with Donna)?",
            len(cur_people) > 1):
        answers["people"].append(
            _ask_person(1, cur_people[1] if len(cur_people) > 1 else None))
    if len(answers["people"]) > 1:
        ids = [str(p.get("id") or "").strip().lower() or
               ("me" if i == 0 else slug(p["name"]))
               for i, p in enumerate(answers["people"])]
        names = [p["name"] for p in answers["people"]]
        cur_owner = (cur or {}).get("owner")
        dflt = names[ids.index(cur_owner)] if cur_owner in ids else names[0]
        pick = _ask("Who is Donna's owner (gets the briefing, calls, Find My)? "
                    + " / ".join(names), dflt)
        answers["owner"] = ids[names.index(pick)] if pick in names else \
            ids[names.index(dflt)]
    s = settingsmod.Settings.load(root)
    answers["timezone"] = _ask("Timezone (IANA name)", s.quiet_tz)
    if _yes("Quiet hours (no texts overnight)?", s.quiet_hours):
        answers["quiet_hours"] = {
            "enabled": True,
            "start": _hour("Quiet from hour (0-23)", s.quiet_start_hour),
            "end": _hour("Until hour (0-23)", s.quiet_end_hour)}
    else:
        answers["quiet_hours"] = {"enabled": False}
    if _yes("Is anyone a student with Brightspace (D2L)?", bool(s.brightspace_url)):
        answers["school_name"] = _ask("School name", s.school_name)
        answers["brightspace_url"] = _ask(
            "Brightspace URL (https://<school>.brightspace.com)",
            s.brightspace_url)
        for raw in answers["people"]:
            u = _ask(f"{raw['name']}'s school SSO username (blank = none)", "")
            if u:
                raw["sso_user"] = u
    home = _ask("Default place for 'near me' (e.g. 'City Library, "
                "Springfield, IL'; blank to skip)",
                (s.home_location or {}).get("name", ""))
    if home:
        try:
            from ._cap_local import geocode
            os.environ.pop("DONNA_HOME_LOCATION", None)
            label, lat, lon = geocode(home if "," in home else home)
            answers["home_location"] = {"name": home, "lat": lat, "lon": lon}
            print(f"   found: {label} ({lat:.4f}, {lon:.4f})")
        except Exception as e:
            print(f"   couldn't look that up ({e}); set home_location in "
                  "config.json later")
    print("\nOptional integrations (change later in data/donna/config.json):")
    integ = {}
    for key, what in INTEGRATIONS.items():
        cur = {"findmy": getattr(s, "findmy", True),
               "calls": bool(s.call_people),
               # the job helper applies to real jobs: off unless chosen before
               "jobs": s.ajap_host and _config_has(root, "ajap_host"),
               "instagram": s.instagram}[key]
        integ[key] = _yes(f"  {what}?", bool(cur))
    answers["integrations"] = integ
    env = {}
    if _yes("Add API keys now (stored in .env, never shown)?", False):
        for k, what in ENV_KEYS.items():
            v = _ask(f"{k}: {what}", secret=True)
            if v:
                env[k] = v
    answers["env"] = env
    for i, raw in enumerate(answers["people"]):
        if _yes(f"Write a few lines about {raw['name']} for Donna "
                "(profile.md; you can edit the file later)?", False):
            print("Type it; finish with an empty line.")
            lines = []
            while True:
                try:
                    line = input()
                except EOFError:
                    break
                if not line.strip():
                    break
                lines.append(line)
            raw["profile"] = "\n".join(lines)
    return answers


# ------------------------------------------------------------------ CLI

def main(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="python -m donna onboard")
    ap.add_argument("--non-interactive", action="store_true")
    ap.add_argument("--from", dest="src", default="",
                    help="answers.json (with --non-interactive)")
    ap.add_argument("--overwrite-profiles", action="store_true")
    ap.add_argument("--env-file", default="", help="default: <repo>/.env")
    ap.add_argument("--dry-run", action="store_true",
                    help="validate and show what would be written; write nothing")
    a = ap.parse_args(argv)
    root = settingsmod.data_root()
    if a.non_interactive:
        if not a.src:
            print("--non-interactive needs --from answers.json")
            return 2
        try:
            with open(a.src) as fh:
                answers = json.load(fh)
        except (OSError, ValueError) as e:
            print(f"can't read {a.src}: {e}")
            return 2
    else:
        if not sys.stdin.isatty():
            print("stdin is not a terminal: use --non-interactive --from "
                  "answers.json")
            return 2
        answers = interactive(root)
    if a.dry_run:
        try:
            p = plan(answers)
        except OnboardError as e:
            print(f"onboarding failed: {e}")
            return 1
        print(f"DRY RUN: nothing written. Data folder would be {root}")
        print(f"people.json: owner {p['owner']}; people " + ", ".join(
            f"{r['id']} ({r['name']}, {r['calendar']})" for r in p["people"]["people"]))
        print("config.json keys: " + (", ".join(sorted(p["config"])) or "(none)"))
        print(".env keys: " + (", ".join(p["env_keys"]) or "(none)") + " (values not shown)")
        print("\nNext:")
        for step in next_steps({"calendars": p["calendars"], "ids": p["ids"]}, answers):
            print("  " + step)
        return 0
    try:
        res = apply(answers, root, env_path=a.env_file or None,
                    overwrite_profiles=a.overwrite_profiles)
    except OnboardError as e:
        print(f"onboarding failed: {e}")
        return 1
    print(f"\nwrote {res['people']} (owner: {res['owner']}; people: "
          f"{', '.join(res['ids'])})")
    print(f"wrote {res['config']}")
    for p, how in res["profiles"]:
        print(f"{how} {p}")
    if res["env_keys"]:
        print("set in .env: " + ", ".join(res["env_keys"]) + " (values not shown)")
    print("\n" + PERMISSIONS)
    print("\nChecks:")
    for name, ok, detail in permission_checks():
        print(f"  [{'ok' if ok else '--'}] {name}: {detail}")
    print("\nNext:")
    for step in next_steps(res, answers):
        print("  " + step)
    return 0
