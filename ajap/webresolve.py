"""The employer's own application link for a job found on a board.

A LinkedIn (or Indeed, Handshake...) posting is not an application form. The
form is on the employer's applicant tracking system — Workday, Greenhouse,
iCIMS, their own careers site — and JobFinder only knows the board link. The
cheap resolvers (jobfinder_source: known listings, the company's Greenhouse /
Lever / Ashby board) find some of them. This finds the rest the way a person
would: search the web for the posting and pick the employer's copy.

It is Claude (`claude -p`, billed to the Claude plan) with only WebSearch and
WebFetch allowed, asked for one URL. The answer is checked before it is used:
a real http(s) link, not another job board or aggregator, and on an ATS or a
host that names the company. Anything else is "not found", and the posting is
walked from its board link instead (deterministic.py follows its Apply).
"""
from __future__ import annotations


import json
import logging
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

log = logging.getLogger("ajap.webresolve")

MODEL = "sonnet"
TIMEOUT_SECS = 150

# Where the employer's form is not.
AGGREGATORS = (
    "linkedin.", "indeed.", "glassdoor.", "joinhandshake.", "ziprecruiter.",
    "simplyhired.", "prosple.", "builtin.", "careerbuilder.", "monster.",
    "jobright.", "role.com", "talents.vaia.", "diversityjobs.", "lensa.",
    "jooble.", "adzuna.", "wayup.", "ripplematch.", "levels.fyi", "dice.com",
    "freehire.", "interninsider.", "simplify.jobs", "github.com", "reddit.",
    "google.com", "bing.com", "duckduckgo.", "wellfound.", "otta.", "tealhq.",
    "jobleads.", "talent.com", "salary.com", "labboard.com",
)

# Applicant tracking systems (and career-site hosts) that hold real forms.
ATS_HOSTS = re.compile(
    r"(greenhouse\.io|lever\.co|ashbyhq\.com|myworkdayjobs\.com|"
    r"myworkdaysite\.com|myworkday\.com|icims\.com|smartrecruiters\.com|"
    r"jobvite\.com|workable\.com|taleo\.net|successfactors\.(com|eu)|"
    r"bamboohr\.com|paylocity\.com|ultipro\.com|ukg\.net|adp\.com|"
    r"oraclecloud\.com|eightfold\.ai|breezy\.hr|recruitee\.com|"
    r"teamtailor\.com|pinpointhq\.com|rippling\.com|dayforcehcm\.com|"
    r"applytojob\.com|jazzhr\.com|zohorecruit\.com|avature\.net|"
    r"phenompeople\.com|careers-page\.com|hire\.withgoogle\.com)$", re.I)

SYSTEM = """You find the employer's own online application page for a job \
posting. Use web search (and fetch pages if needed) to find THIS job — same \
employer, same title, same location if given — on the employer's applicant \
tracking system or careers site (Workday, Greenhouse, Lever, Ashby, iCIMS, \
SmartRecruiters, Taleo, SuccessFactors, Oracle, Eightfold, the company's own \
careers site...). Never answer with LinkedIn, Indeed, Glassdoor, Handshake or \
any aggregator or job board. Prefer the posting's own page (where its Apply \
button is) over a generic careers home page. The posting must be OPEN now: \
employers repost internships every year under new ids, so fetch the page \
and make sure it is this season's live posting, not an expired copy. If you \
cannot find this exact job, say so.
Reply with ONE JSON object and nothing else:
{"url": "<https link or empty>", "confidence": "high|medium|low", \
"why": "<one short sentence>"}"""


def is_aggregator(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return any(a in host for a in AGGREGATORS)


def plausible(url: str, company: str) -> bool:
    """An employer's application link, not a board's."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or is_aggregator(url):
        return False
    if ATS_HOSTS.search(host):
        return True
    # The company's own site: a host that carries a word of its name.
    words = [w for w in re.split(r"[^a-z0-9]+", (company or "").lower())
             if len(w) >= 4 and w not in _GENERIC]
    squashed = re.sub(r"[^a-z0-9]", "", (company or "").lower())
    return any(w in host for w in words) or (len(squashed) >= 4
                                             and squashed[:12] in host.replace(".", "").replace("-", ""))


_GENERIC = {"technologies", "technology", "group", "holdings", "company",
            "corporation", "incorporated", "international", "systems",
            "solutions", "services", "investments", "global", "america",
            "americas", "joint", "venture", "the"}


def command(prompt: str, model: str = "") -> list:
    return ["claude", "-p", prompt, "--system-prompt", SYSTEM,
            "--allowedTools", "WebSearch,WebFetch", "--tools", "WebSearch,WebFetch",
            "--permission-mode", "dontAsk", "--strict-mcp-config",
            "--setting-sources", "", "--output-format", "text",
            "--no-session-persistence", "--model", model or MODEL]


def find(listing: dict, model: str = "", timeout: float = TIMEOUT_SECS,
         runner=None) -> str:
    """The employer's application URL for a board listing, or ""."""
    prompt = "\n".join(filter(None, [
        f"Employer: {listing.get('company') or '?'}",
        f"Job title: {listing.get('title') or '?'}",
        f"Location: {listing.get('location')}" if listing.get("location") else "",
        f"Found on: {listing.get('board_url') or listing.get('url') or ''}",
    ]))
    try:
        reply = runner(prompt) if runner else _run(prompt, model, timeout)
    except Exception as e:                  # no answer is "not found"
        log.info("web resolve failed for %s: %s", listing.get("id"), e)
        return ""
    match = re.search(r"\{.*\}", reply or "", re.S)
    try:
        data = json.loads(match.group(0)) if match else {}
    except ValueError:
        data = {}
    url = str(data.get("url") or "").strip()
    confidence = str(data.get("confidence") or "").lower()
    # A board posting's "company" is sometimes the board itself (LabBoard
    # lists Medivo's jobs as LabBoard), so a sure answer need not carry the
    # listed name — it still may not be a board.
    sure = confidence == "high" and url.startswith("https://") \
        and not is_aggregator(url)
    if not url or confidence == "low" or not (
            sure or plausible(url, listing.get("company"))):
        log.info("web resolve: nothing usable for %s %s (%r, %s)",
                 listing.get("company"), listing.get("title"), url[:120], confidence)
        return ""
    log.info("web resolve: %s %s -> %s (%s)", listing.get("company"),
             listing.get("title"), url, confidence)
    return url


def _run(prompt: str, model: str, timeout: float) -> str:
    from . import claudecode
    if not claudecode.available():
        raise RuntimeError("the `claude` CLI is not installed")
    with tempfile.TemporaryDirectory(prefix="ajap-web-") as workdir:
        done = subprocess.run(command(prompt, model), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, cwd=workdir,
                              env=claudecode._env(), timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError((done.stderr or done.stdout or "").strip()[:300])
    return done.stdout
