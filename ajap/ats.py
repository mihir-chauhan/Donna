"""Which applicant-tracking system a page belongs to.

The walk itself is generic: it reads what a page shows. But two decisions are
about the *kind* of site rather than any one page: which sites are portals
(an account, several pages, their own widgets — where a new kind of mistake
is likeliest), and what to call a site when telling you about it.

    vendor("https://acme.wd5.myworkdayjobs.com/External/job/1")  -> "workday"
    vendor("https://careers.acme.com/apply")                     -> ""
"""
from __future__ import annotations


import re
from urllib.parse import urlsplit

_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")

# vendor -> the domains its pages (and its mail) live on. A host belongs to a
# vendor when it IS one of these or ends with "." + one of them: matched as
# text, "myworkdayjobs.com.evil.io" and "evil-myworkday.com" would pass.
_DOMAINS = (
    ("workday", ("myworkdayjobs.com", "myworkdaysite.com", "myworkday.com",
                 "workday.com")),
    ("icims", ("icims.com", "icims.eu")),
    ("taleo", ("taleo.net",)),
    ("successfactors", ("successfactors.com", "successfactors.eu", "sapsf.com",
                        "sapsf.eu")),
    ("oracle", ("oraclecloud.com",)),
    ("smartrecruiters", ("smartrecruiters.com",)),
    ("eightfold", ("eightfold.ai",)),
    ("jobvite", ("jobvite.com",)),
    ("brassring", ("brassring.com",)),
    ("ukg", ("ultipro.com", "ukg.com", "ukg.net")),
    ("adp", ("adp.com",)),
    ("avature", ("avature.net",)),
    ("dayforce", ("dayforcehcm.com",)),
    ("paylocity", ("paylocity.com",)),
    ("phenom", ("phenompeople.com",)),
    ("greenhouse", ("greenhouse.io",)),
    ("lever", ("lever.co",)),
    ("ashby", ("ashbyhq.com",)),
    ("bamboohr", ("bamboohr.com",)),
    ("workable", ("workable.com",)),
    ("rippling", ("rippling.com",)),
    ("recruitee", ("recruitee.com",)),
    ("linkedin", ("linkedin.com",)),
)

# Portal-style systems: an account wall, several pages, widgets of their own.
# ACCOUNT: a site on the employer's own domain (a SuccessFactors or Phenom
# career site) that still made AJAP create an account or sign in.
ACCOUNT = "account"
PORTALS = frozenset({"workday", "icims", "taleo", "successfactors", "oracle",
                     "smartrecruiters", "eightfold", "jobvite", "brassring",
                     "ukg", "adp", "avature", "dayforce", "paylocity", "phenom",
                     ACCOUNT})

NAMES = {"workday": "Workday", "icims": "iCIMS", "taleo": "Taleo",
         "successfactors": "SuccessFactors", "oracle": "Oracle",
         "smartrecruiters": "SmartRecruiters", "eightfold": "Eightfold",
         "jobvite": "Jobvite", "brassring": "BrassRing", "ukg": "UKG",
         "adp": "ADP", "avature": "Avature", "dayforce": "Dayforce",
         "paylocity": "Paylocity", "phenom": "Phenom",
         "greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby",
         "bamboohr": "BambooHR", "workable": "Workable", "rippling": "Rippling",
         "recruitee": "Recruitee", "linkedin": "LinkedIn",
         ACCOUNT: "sites that need an account"}


def is_host(host: str) -> bool:
    """Whether `host` is spelled like a host name at all."""
    return bool(_HOST_RE.fullmatch((host or "").lower().strip().rstrip(".")))


def host_vendor(host: str) -> str:
    """The vendor whose domain `host` is on, or ""."""
    host = (host or "").lower().strip().rstrip(".")
    # A real host name is letters, digits, dots and hyphens. Anything else
    # ("evil.io\\.acme.myworkdayjobs.com", which a browser reads as
    # evil.io) is on no vendor.
    if not _HOST_RE.fullmatch(host):
        return ""
    for name, domains in _DOMAINS:
        if any(host == d or host.endswith("." + d) for d in domains):
            return name
    return ""


def vendor(*urls) -> str:
    """The ATS behind the first of `urls` that is on one, or "". Decided by
    the URL's host; a SuccessFactors career site on the employer's own
    domain says so in its query (?ats=successfactors)."""
    for url in urls:
        if not url:
            continue
        try:
            parts = urlsplit(str(url))
        except ValueError:
            continue
        name = host_vendor(parts.hostname or "")
        if name:
            return name
        if "ats=successfactors" in (parts.query or "").lower():
            return "successfactors"
    return ""


# Sites whose posting carries an upload that is not the application, with the
# real form behind its Apply (Eightfold's "upload your resume to see how you
# match"). Checked on the live site; the walk presses that Apply nowhere else.
APPLY_BESIDE_UPLOAD = frozenset({"eightfold"})


def is_portal(name: str) -> bool:
    return name in PORTALS


def label(name: str) -> str:
    return NAMES.get(name, name.capitalize() if name else "")
