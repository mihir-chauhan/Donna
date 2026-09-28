"""Load `asset/profile.json` into the profile the autofill pass actually reads.

Two representations of the same person, for two different reasons. The JSON file
is the one you edit: nested, comment-friendly, versioned next to your resume,
and holding more than any form needs (jobs, projects, coursework). The `profile`
table is flat key -> string, because that is what `ajap.fieldmap` matches form
fields against. This module is the one-way trip between them.

The mapping is explicit rather than clever. A form that gets the wrong value is
worse than one that gets none, so every key is listed here by hand and anything
absent from the file is simply not set — never guessed at.

Two conversions are worth knowing about:
  * `grad_date` becomes "May 2027" rather than "2027-05". Dropdowns offer month
    names; `expand_value` can already pull the bare year back out, so the human
    form matches strictly more options than the ISO one.
  * `school_options_priority` defaults to the exact school name, which is what
    stops "State University" selecting "State University - Eastfield" on a
    campus dropdown.
"""
from __future__ import annotations


import json
import logging
import os

log = logging.getLogger("ajap.profile_file")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_path(asset_dir: str = None) -> str:
    """The profile file in `asset_dir` (a person's asset folder; None = person
    1's, honouring AJAP_ASSET_DIR)."""
    return os.path.join(asset_dir or os.environ.get("AJAP_ASSET_DIR")
                        or os.path.join(REPO_ROOT, "asset"), "profile.json")


MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

# (section, json key, profile key). Section "" means the top level.
FIELD_MAP = [
    ("personal", "first_name", "first_name"),
    ("personal", "last_name", "last_name"),
    ("personal", "full_name", "full_name"),
    ("personal", "preferred_name", "preferred_name"),
    ("personal", "email", "email"),
    ("personal", "phone", "phone"),
    ("personal", "phone_country_code", "phone_country_code"),
    ("personal", "address", "address"),
    ("personal", "city", "city"),
    ("personal", "state", "state"),
    ("personal", "zip", "zip"),
    ("personal", "country", "country"),
    ("personal", "linkedin", "linkedin"),
    ("personal", "github", "github"),
    ("personal", "website", "website"),
    ("eeo", "gender", "gender"),
    ("eeo", "race", "race"),
    ("eeo", "hispanic_or_latino", "hispanic_or_latino"),
    ("eeo", "veteran_status", "veteran_status"),
    ("eeo", "disability_status", "disability_status"),
    ("work_authorization", "work_authorization", "work_authorization"),
    ("work_authorization", "needs_sponsorship", "needs_sponsorship"),
    ("personal", "pronouns", "pronouns"),
    # Standing answers to the screening questions most forms ask. The "No"
    # defaults (previously employed, relatives, referral, non-compete) are
    # flagged for review instead when your resume mentions the company.
    ("preferences", "start_date", "start_date"),
    ("preferences", "willing_to_relocate", "willing_to_relocate"),
    ("preferences", "work_arrangement", "work_arrangement"),
    ("preferences", "how_did_you_hear", "how_did_you_hear"),
    ("preferences", "over_18", "over_18"),
    ("preferences", "previously_employed", "previously_employed"),
    ("preferences", "relatives_at_company", "relatives_at_company"),
    ("preferences", "referred", "referred"),
    ("preferences", "non_compete", "non_compete"),
]

# From education[0] — the current or most recent school.
EDUCATION_MAP = [
    ("school", "school"),
    ("degree", "degree"),
    ("major", "major"),
    ("gpa", "gpa"),
]

# Blank here means a form question nobody can answer from the file. Called out
# because the failure is silent: the field is simply left for review, and on a
# required EEO question that is the difference between a finished form and a
# parked one.
WORTH_WARNING = ["gender", "race", "veteran_status", "disability_status",
                 "work_authorization", "needs_sponsorship"]


def pretty_month(value: str) -> str:
    """'2027-05' -> 'May 2027'. Anything else is passed through untouched."""
    text = str(value or "").strip()
    parts = text.split("-")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        month = int(parts[1])
        if 1 <= month <= 12:
            return f"{MONTHS[month - 1]} {parts[0]}"
    return text


def load(path: str = None) -> dict:
    """Parse the file. Raises with a usable message rather than a traceback."""
    path = path or default_path()
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise FileNotFoundError(f"no profile file at {path}")
    except ValueError as e:
        raise ValueError(f"{path} is not valid JSON: {e}")


def to_profile(data: dict) -> dict:
    """Flatten the file into the key -> string map fieldmap consumes."""
    out = {}
    for section, key, target in FIELD_MAP:
        value = (data.get(section) or {}).get(key)
        if value not in (None, ""):
            out[target] = str(value).strip()

    education = (data.get("education") or [{}])[0]
    for key, target in EDUCATION_MAP:
        value = education.get(key)
        if value not in (None, ""):
            out[target] = str(value).strip()
    if education.get("grad_date"):
        out["grad_date"] = pretty_month(education["grad_date"])

    # An exact preferred option, so a campus dropdown cannot drift to a
    # different campus of the same university.
    priority = education.get("school_options_priority") or education.get("school")
    if priority:
        out["school_options_priority"] = str(priority).strip()

    # Not a form field, but the agent engines answer free-text questions from
    # it, and it costs nothing to carry across.
    skills = data.get("skills") or {}
    if skills:
        joined = ", ".join(v for group in skills.values() for v in group)
        if joined:
            out["strength_areas"] = joined[:600]
    return out


def resume_path(data: dict, asset_dir: str = None) -> str | None:
    """Absolute path to the resume named in the file, if it is really there.

    A relative name is anchored to the repo ("asset/Resume.pdf"). For another
    person (`asset_dir` given) it is looked for in their asset folder first —
    by the same relative path, then by file name — so a copied profile.json
    that still says "asset/Resume.pdf" finds that person's own resume and
    never person 1's.
    """
    rel = (data.get("documents") or {}).get("resume")
    if not rel:
        return None
    if os.path.isabs(rel):
        candidates = [rel]
    else:
        primary = not asset_dir or (os.path.abspath(asset_dir) == os.path.abspath(
            os.path.dirname(default_path())))
        candidates = [os.path.join(REPO_ROOT, rel)] if primary else []
        if asset_dir:
            candidates += [os.path.join(asset_dir, rel),
                           os.path.join(asset_dir, os.path.basename(rel))]
    return next((p for p in candidates if os.path.exists(p)), None)


def apply_to_store(store, data: dict = None, path: str = None,
                   asset_dir: str = None) -> dict:
    """Write the file into the database. Returns a summary for the caller.

    Only ever adds or overwrites the keys the file actually carries, so a field
    typed into the GUI and absent from the JSON survives a load. `asset_dir`
    is the person's asset folder (cfg.asset_dir); None means person 1's.
    """
    path = path or default_path(asset_dir)
    data = data if data is not None else load(path)
    values = to_profile(data)
    for key, value in values.items():
        store.profile_set(key, value)

    warnings = [k for k in WORTH_WARNING if not values.get(k)]
    docs = []
    resume = resume_path(data, asset_dir)
    if resume:
        if resume not in {d["path"] for d in store.docs()}:
            store.add_doc("resume", os.path.basename(resume), resume)
        docs.append(resume)
    else:
        named = (data.get("documents") or {}).get("resume")
        warnings.append(f"resume not found at {named!r}" if named
                        else "no resume named in documents.resume")

    log.info("profile: %d field(s) set, %d document(s)", len(values), len(docs))
    return {"fields": values, "count": len(values), "documents": docs,
            "warnings": warnings, "path": path}
