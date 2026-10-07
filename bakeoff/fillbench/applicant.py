"""The fake applicant in AJAP's own profile.json shape (bakeoff/profile.py's
Avery Chen, whose answers the forms are scored against)."""
from __future__ import annotations

import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))

# bakeoff/profile.py, loaded by path: a bare `import profile` is the standard
# library's profiler whenever that was imported first.
_spec = importlib.util.spec_from_file_location(
    "bakeoff_profile", os.path.join(os.path.dirname(HERE), "profile.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)

PROFILE_JSON = {
    "personal": {
        "first_name": "Avery", "last_name": "Chen", "full_name": "Avery Chen",
        "email": P.PROFILE["email"], "phone": P.PROFILE["phone"],
        "phone_country_code": "United States (+1)",
        "address": P.PROFILE["address_line1"], "city": P.PROFILE["city"],
        "state": P.PROFILE["state"], "zip": P.PROFILE["postal_code"],
        "country": P.PROFILE["country"], "location": P.PROFILE["location"],
        "linkedin": P.PROFILE["linkedin"], "website": P.PROFILE["website"],
    },
    "eeo": {"gender": P.PROFILE["gender"], "race": P.PROFILE["race_ethnicity"],
            "hispanic_or_latino": P.PROFILE["hispanic_or_latino"],
            "veteran_status": P.PROFILE["veteran_status"],
            "disability_status": P.PROFILE["disability_status"]},
    "work_authorization": {"work_authorization": "Yes", "needs_sponsorship": "No"},
    "education": [{"school": "State University", "degree": P.PROFILE["degree"],
                   "major": "Computer Science", "gpa": "3.8",
                   "start_date": "2023-08", "grad_date": "2027-05"}],
    "skills": {"languages": ["Python", "Java", "C++", "JavaScript"]},
    "preferences": {"start_date": P.PROFILE["available_start_date"],
                    "how_did_you_hear": "LinkedIn", "over_18": "Yes",
                    "previously_employed": "No"},
}

# The same facts as one paragraph, for an agent that is given a goal in words.
GOAL_FACTS = "\n".join("%s: %s" % (k, v) for k, v in sorted(P.PROFILE.items()))
