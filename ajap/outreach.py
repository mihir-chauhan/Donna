"""Reaching a person after an application is in.

A form submitted on an applicant tracking system is one of thousands. Right
after a real submission, a short note to the person who runs the team, such
as the hiring manager or its director, is read by someone who can act on it
(take the team's name from the posting, find its manager or director at
the company, prefer email over a LinkedIn message). This module prepares that note. It never sends one:

1. Applications. Only ones that were really submitted count: status
   'applied' with a "submitted ..." reason (AJAP saw a confirmation, or
   the applicant submitted it themselves) or review_state 'submitted'. When
   AJAP runs on another host, `remote_source` reads them over ssh, together
   with the applicant's own profile and background. A local asset/ folder
   may belong to another person, so it is not used unless asked for.
2. The posting is re-read from its URL (Greenhouse, Lever, Ashby and Workday
   APIs, or the page itself). Sentences that name the team, group or manager
   become the team clues.
3. Research: Claude with WebSearch/WebFetch only (the webresolve pattern)
   proposes up to three people, each with source URLs and a quote.
4. Verification here, not by the model. A person counts only when a page
   fetched now shows both their name and the company. An email counts only
   when that exact address is printed on the page cited for it. Emails are
   never guessed from a pattern. An unverified email is dropped, and the
   person's LinkedIn is offered instead, or nobody at all.
5. A short, specific note (subject + body) from the applicant's real
   background, checked for placeholders, length and boilerplate, with a
   plain template if the model's draft fails the checks.
6. Everything (contact, sources, verification, the note) is kept in
   outreach.db, one row per application. A company already contacted within
   DEDUPE_DAYS, or a person already written to, is not written to again.

Sending is Donna's job. `draft` puts the note in Outlook Drafts. The send is
the gated send_email_draft, whose approval quotes the draft's exact To,
Subject and body. `mark_sent` records it once it has gone.
"""
from __future__ import annotations

import html as _html
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
import unicodedata
from urllib.parse import urlsplit

log = logging.getLogger("ajap.outreach")

MODEL = "sonnet"
RESEARCH_TIMEOUT_SECS = 300
COMPOSE_TIMEOUT_SECS = 120
DEDUPE_DAYS = 30
MAX_CANDIDATES = 3
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# Statuses of one application's outreach row.
READY = "ready"                  # verified person + verified email: draftable
LINKEDIN_ONLY = "linkedin_only"  # verified person, no verified email
NO_CONTACT = "no_contact"        # nobody could be verified
DUPLICATE = "duplicate"          # company/person already being contacted
DRAFTED = "drafted"              # in Outlook Drafts, waiting for the approved send
SENT = "sent"
SKIPPED = "skipped"
ERROR = "error"                  # research failed (model down...): retried later
ACTIVE = (READY, LINKEDIN_ONLY, DRAFTED, SENT)


class OutreachError(Exception):
    pass


# ------------------------------------------------------------ applications
def is_submitted(app: dict) -> bool:
    """Really submitted, not only prepared or waiting for approval."""
    if app.get("status") != "applied":
        return False
    reason = str(app.get("status_reason") or "").strip().lower()
    return reason.startswith("submitted") or app.get("review_state") == "submitted"


APPS_SQL = """SELECT l.id, l.company, l.title, l.url, l.location, l.applied_at,
       l.status, l.status_reason, l.archived_at, a.review_state, a.submitted_at
FROM listings l LEFT JOIN applications a ON a.listing_id = l.id
WHERE l.status = 'applied' ORDER BY COALESCE(l.applied_at, 0) DESC LIMIT ?"""


def apps_from_conn(conn, limit: int = 500) -> list[dict]:
    cols = ["id", "company", "title", "url", "location", "applied_at", "status",
            "status_reason", "archived_at", "review_state", "submitted_at"]
    rows = conn.execute(APPS_SQL, (int(limit),)).fetchall()
    return [a for a in (dict(zip(cols, tuple(r))) for r in rows) if is_submitted(a)]


def local_source(cfg=None, limit: int = 500) -> dict:
    """This host's own AJAP store and profile (run this where AJAP runs)."""
    from . import config, profile_file
    from .db import Store
    store = Store.for_config(cfg) if cfg is not None else Store()
    try:
        apps = apps_from_conn(store.conn, limit)
    finally:
        store.close()
    path = config.profile_json_path_for(cfg) if cfg is not None else None
    profile = profile_file.load(path) if path is None or os.path.exists(path) else {}
    return {"apps": apps, "profile": profile,
            "background": _background(config.data_dir_for(cfg))}


def _background(data_dir: str, limit: int = 12000) -> str:
    """The applicant's long-form background (data/*docs/*Background*.md)."""
    import glob
    for path in sorted(glob.glob(os.path.join(data_dir, "*docs", "*ackground*.md"))):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read(limit)
        except OSError:
            continue
    return ""


# Run on the AJAP host with its venv: read-only, prints one JSON object.
REMOTE_SCRIPT = r"""
import glob, json, os, sqlite3, sys
limit = int(sys.argv[1]) if len(sys.argv) > 1 else 500
conn = sqlite3.connect("file:data/ajap.db?mode=ro", uri=True, timeout=30)
sql = %r
cols = ["id","company","title","url","location","applied_at","status",
        "status_reason","archived_at","review_state","submitted_at"]
apps = [dict(zip(cols, r)) for r in conn.execute(sql, (limit,)).fetchall()]
profile = {}
for p in ("data/asset/profile.json", "asset/profile.json"):
    if os.path.exists(p):
        profile = json.load(open(p)); break
bg = ""
for p in sorted(glob.glob("data/*docs/*ackground*.md")):
    bg = open(p, encoding="utf-8", errors="replace").read(12000); break
print(json.dumps({"apps": apps, "profile": profile, "background": bg}))
""" % APPS_SQL


def remote_source(limit: int = 500, host: str = "", remote_dir: str = "",
                  runner=None) -> dict:
    """Submitted applications, profile and background from the host where
    AJAP runs (read-only, over ssh): AJAP_OUTREACH_HOST and
    AJAP_OUTREACH_REMOTE_DIR."""
    host = host or os.environ.get("AJAP_OUTREACH_HOST", "")
    if not host:
        raise OutreachError("no remote host: set AJAP_OUTREACH_HOST or use "
                            "--source local")
    remote_dir = remote_dir or os.environ.get("AJAP_OUTREACH_REMOTE_DIR", ".")
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host,
           f"cd {remote_dir} && .venv/bin/python - {int(limit)}"]
    if runner is not None:
        out = runner(cmd, REMOTE_SCRIPT)
    else:
        done = subprocess.run(cmd, input=REMOTE_SCRIPT, text=True,
                              capture_output=True, timeout=120)
        if done.returncode != 0:
            raise OutreachError(f"couldn't read AJAP on {host}: "
                                f"{(done.stderr or done.stdout).strip()[:200]}")
        out = done.stdout
    data = json.loads(out)
    data["apps"] = [a for a in data.get("apps") or [] if is_submitted(a)]
    return data


def get_source(kind: str = "", cfg=None, limit: int = 500) -> dict:
    kind = kind or os.environ.get("AJAP_OUTREACH_SOURCE") or (
        "remote" if os.environ.get("AJAP_OUTREACH_HOST") else "local")
    if kind == "local":
        return local_source(cfg, limit)
    return remote_source(limit)


# ------------------------------------------------------------ the applicant
def applicant(profile: dict, background: str = "", expect_name: str = "") -> dict:
    """Name, school and links of the person the note is from. Refuses a
    profile that isn't theirs (expect_name)."""
    p = (profile or {}).get("personal") or {}
    name = str(p.get("full_name") or " ".join(
        x for x in (p.get("first_name"), p.get("last_name")) if x) or "").strip()
    if not name:
        raise OutreachError("the profile has no name")
    if expect_name and not _norm(name).startswith(_norm(expect_name).split(" ")[0]):
        raise OutreachError(f"the profile is {name!r}, not {expect_name!r}: "
                            "refusing to write as someone else")
    edu = ((profile.get("education") or [{}])[0]
           if isinstance(profile.get("education"), list) else {})
    school = profile.get("school") or edu.get("school") or ""
    major = profile.get("major") or edu.get("major") or ""
    grad = profile.get("grad_date") or edu.get("graduation_date") or ""
    links = [p.get(k) for k in ("linkedin", "website", "github") if p.get(k)]
    return {"name": name, "first": name.split()[0], "email": p.get("email") or "",
            "school": school, "major": major, "grad": grad, "links": links,
            "background": (background or "").strip()}


# ------------------------------------------------------------ the posting
def _get(url: str, timeout: float = 20, accept_json: bool = False):
    import requests
    headers = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}
    if accept_json:
        headers["Accept"] = "application/json"
    for attempt in (1, 2):
        try:
            return requests.get(url, headers=headers, timeout=timeout,
                                allow_redirects=True)
        except requests.ConnectionError:
            if attempt == 2:
                raise
            time.sleep(1.5)


def html_text(html: str) -> str:
    body = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html or "")
    body = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|section|article|ul)>", "\n", body)
    text = _html.unescape(re.sub(r"<[^>]+>", " ", body))
    lines = (" ".join(l.split()) for l in text.splitlines())
    return "\n".join(l for l in lines if l)


def posting_api_url(url: str) -> str:
    """The JSON endpoint behind an ATS posting link, or ''."""
    s = urlsplit(url or "")
    host, path = (s.hostname or "").lower(), s.path
    m = re.match(r"^/([^/]+)/jobs/(\d+)", path)
    if "greenhouse.io" in host and m:
        return (f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}"
                f"/jobs/{m.group(2)}")
    m = re.match(r"^/([^/]+)/([0-9a-f-]{36})", path)
    if host == "jobs.lever.co" and m:
        return f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}"
    m = re.match(r"^(?:/[a-z]{2}-[A-Z]{2})?/([^/]+)/(job/.+)$", path)
    if "myworkdayjobs.com" in host and m:
        tenant = host.split(".")[0]
        return f"https://{host}/wday/cxs/{tenant}/{m.group(1)}/{m.group(2)}"
    return ""


def _ashby(url: str, get) -> str:
    """Ashby has no per-job API: find the job on its board's list."""
    m = re.match(r"^https?://jobs\.ashbyhq\.com/([^/]+)/([0-9a-f-]{36})", url or "")
    if not m:
        return ""
    r = get(f"https://api.ashbyhq.com/posting-api/job-board/{m.group(1)}",
            accept_json=True)
    if r.status_code != 200:
        return ""
    for job in r.json().get("jobs") or []:
        if str(job.get("id")) == m.group(2) or m.group(2) in str(job.get("jobUrl") or ""):
            return "\n".join(filter(None, [job.get("title"), job.get("team")
                                           and f"Team: {job['team']}",
                                           job.get("department") and
                                           f"Department: {job['department']}",
                                           job.get("descriptionPlain")
                                           or html_text(job.get("descriptionHtml") or "")]))
    return ""


def fetch_posting(url: str, get=None) -> str:
    """The posting's text ('' when it can't be read: closed, JS-only...)."""
    get = get or _get
    api = posting_api_url(url)
    try:
        if "jobs.ashbyhq.com" in (url or ""):
            text = _ashby(url, get)
            if text:
                return text[:15000]
        if api:
            r = get(api, accept_json=True)
            if r.status_code == 200:
                d = r.json()
                info = d.get("jobPostingInfo") or {}
                parts = [d.get("title") or info.get("title") or "",
                         html_text(_html.unescape(d.get("content") or "")),
                         html_text(info.get("jobDescription") or ""),
                         d.get("descriptionPlain") or "",
                         "\n".join(html_text(x.get("content") or "")
                                   for x in d.get("lists") or [])]
                text = "\n".join(p for p in parts if p).strip()
                if len(text) > 200:
                    return text[:15000]
        r = get(url)
        if r.status_code == 200:
            return html_text(r.text)[:15000]
    except Exception as e:
        log.info("posting %s not read: %s", url, e)
    return ""


CLUE = re.compile(
    r"\b(team|group|organi[sz]ation|division|department|lab|studio|squad|"
    r"reports? (?:to|into)|hiring manager|manager|director|lead(?:s|er)?|"
    r"you(?:'| a)?ll (?:join|work)|you will (?:join|work|be part)|"
    r"join(?:ing)? (?:the|our))\b", re.I)
BOILER = re.compile(r"(equal opportunity|accommodation|benefits|401\(k\)|"
                    r"privacy|e-verify|salary range|pay range|eeo)", re.I)


def team_clues(posting: str, limit: int = 6) -> list[str]:
    """Sentences of the posting that name the team, group or manager."""
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n", posting or ""):
        s = sentence.strip(" •-*\t")
        if 25 <= len(s) <= 400 and CLUE.search(s) and not BOILER.search(s):
            if s not in out:
                out.append(s)
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------ research
RESEARCH_SYSTEM = """You find the person who most likely runs the team that \
is hiring for one specific job, using public web sources only.
1. Read the posting (fetch it if its text is not given). Note the team, \
group, product, organization and location it names.
2. Search the web for the hiring manager, the team's manager or lead, or the \
director over that team at THAT company, currently working there: LinkedIn \
public profiles (search "site:linkedin.com/in <company> <team keyword> \
manager"), the company's team or research pages, talks, papers, press \
releases, GitHub. Prefer the most specific owner of the team (manager or \
lead, then director, then VP). University recruiters or the talent team \
only when the posting itself names them. No CEO, CTO, president, founder \
or "Chief ... Officer" unless the company is a small startup (under about \
100 people); when the posting names no team, look for the engineering \
manager whose area matches the role, or return an empty list.
3. Every person needs at least one source URL that you opened (or that \
appeared in search results) showing their name AND their current employer, \
with a short verbatim quote from it.
4. Email: include one ONLY if you saw that exact address written on a \
public web page; give that page's URL in email_source_url. NEVER construct, \
guess or infer an email from a pattern (first.last@company.com and so on). \
If no page shows it, leave email empty.
5. If you cannot find a real, current person tied to this team, return an \
empty list. A wrong person is worse than none.
Reply with ONE JSON object and nothing else:
{"team": "<team or group, from the posting>", \
"candidates": [{"name": "", "title": "<their current title as the source shows it, no \
commentary>", "team": "", \
"why": "<one sentence: why this person owns this hire>", \
"linkedin_url": "", "email": "", "email_source_url": "", \
"sources": [{"url": "", "quote": ""}]}]}
At most 3 candidates, best first."""


def research_prompt(app: dict, posting: str, clues: list[str]) -> str:
    return "\n".join(filter(None, [
        f"Company: {app.get('company')}",
        f"Job title: {app.get('title')}",
        f"Location: {app.get('location')}" if app.get("location") else "",
        f"Posting URL: {app.get('url')}",
        "Team clues from the posting:\n- " + "\n- ".join(clues) if clues else "",
        "Posting text (start):\n" + posting[:5000] if posting else
        "(The posting text could not be read here; fetch the URL.)",
    ]))


def _research_run(prompt: str, timeout: float = RESEARCH_TIMEOUT_SECS) -> str:
    from . import webresolve
    return webresolve._run(prompt, "", timeout, system=RESEARCH_SYSTEM)


def parse_json(reply: str) -> dict:
    match = re.search(r"\{.*\}", reply or "", re.S)
    try:
        data = json.loads(match.group(0)) if match else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


# ------------------------------------------------------------ verification
_GENERIC = {"inc", "llc", "ltd", "corp", "corporation", "company", "co", "the",
            "technologies", "technology", "group", "holdings", "systems",
            "solutions", "services", "international", "global", "labs", "and",
            "usa", "america", "semiconductor", "semiconductors"}
EMAIL = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9@.+-]+", " ", s.lower()).split())


def company_key(company: str) -> str:
    words = [w for w in _norm(company).replace(".", " ").split() if w not in _GENERIC]
    return " ".join(words) or _norm(company)


def company_tokens(company: str) -> list[str]:
    key = company_key(company)
    words = [w for w in key.split() if len(w) >= 3]
    return words[:1] or [key.replace(" ", "")]


def name_on_page(name: str, text: str) -> bool:
    """The full name as one phrase: "First [Middle] Last" or "Last, First"."""
    words = [p for p in _norm(name).replace(".", " ").split() if len(p) >= 2]
    if len(words) < 2:
        return False
    first = r"[ -]".join(re.escape(x) for x in words[0].split("-") if x)
    last = r"[ -]".join(re.escape(x) for x in words[-1].split("-") if x)
    page = " ".join(_norm(text).replace(".", " ").split())
    middle = r"(?: (?!(?:and|or|of|the|at|with|by|for|to)\b)\S{1,20})?"
    return bool(re.search(rf"\b{first}{middle} {last}\b", page) or
                re.search(rf"\b{last} ?,? {first}\b", page))


GENERIC_MAILBOX = re.compile(
    r"^(info|careers?|jobs?|recruit\w*|talent\w*|hr|hiring|apply|contact|"
    r"hello|support|admin|press|media|team|office|university|campus|"
    r"internships?|noreply|no-reply)@", re.I)


def email_on_page(email: str, page: str) -> bool:
    """That exact address, not a longer one that contains it."""
    return bool(re.search(r"(?<![\w.%+-])" + re.escape(email) + r"(?![\w-]|\.\w)",
                          page or "", re.I))


HONORIFIC = re.compile(r"^(?:(?:dr|prof|professor|mr|mrs|ms|mx|sir)\.?\s+)+", re.I)


def person_name(name) -> str:
    """'Dr. Mei-Lin Chang' -> 'Mei-Lin Chang' (pages and greetings use the name)."""
    n = " ".join(str(name or "").split())
    n = HONORIFIC.sub("", n)
    return re.sub(r",?\s+(?:ph\.?d\.?|jr\.?|sr\.?|iii|ii)$", "", n, flags=re.I).strip()


def _name_atoms(name: str) -> tuple[list[str], list[str]]:
    """(first-name parts, last-name parts): "Mei-Lin Chang" -> (["mei",
    "lin"], ["chang"]). Middle names count with the first name."""
    words = [w for w in _norm(name).replace(".", " ").split() if w]
    if len(words) < 2:
        return [], []

    def split(w):
        return [x for x in (re.sub(r"[^a-z]", "", y) for y in w.split("-")) if x]
    return [x for w in words[:-1] for x in split(w)], split(words[-1])


def local_fits_name(email: str, name: str) -> bool:
    """Every letter of the address's local part is spelled by their name:
    whole name parts or their initials (mlchang@ for Mei-Lin Chang,
    d.whitaker@, dw7@, whitaker@ for Dana Whitaker), using a full first or last name or both
    initials. A colleague's lisa.chen@, john.smith@ or vjohnson@ is not."""
    first, last = _name_atoms(name)
    letters = re.sub(r"[^a-z]", "", email.split("@")[0].lower())
    if not first or not last or not letters:
        return False
    kinds = {w: "first" for w in first}
    kinds.update({w: "last" for w in last})
    initials = {}
    for w in first + last:
        initials.setdefault(w[0], set()).add(kinds[w])
    # spell the letters from name words and initials, remembering which kinds
    # of piece were used (one path per position is enough to decide)
    reach = {0: {frozenset()}}      # position -> distinct sets of kinds used (<= 16)
    for i in range(len(letters)):
        for used in reach.pop(i, ()):
            for w, kind in kinds.items():
                if letters.startswith(w, i):
                    reach.setdefault(i + len(w), set()).add(used | {f"full-{kind}"})
            for kind in initials.get(letters[i], ()):
                reach.setdefault(i + 1, set()).add(used | {f"init-{kind}"})
    for used in reach.get(len(letters), []):
        if {"full-first", "full-last"} & used or {"init-first", "init-last"} <= used:
            return True
    return False


def email_is_theirs(email: str, name: str, page: str, window: int = 80) -> bool:
    """The address belongs to the person: it is spelled from their name
    (local_fits_name) AND printed right next to their full name on the page
    (within `window` characters, no other address in between). Shared
    mailboxes never are."""
    if GENERIC_MAILBOX.match(email) or not local_fits_name(email, name):
        return False
    pat = re.compile(r"(?<![\w.%+-])" + re.escape(email) + r"(?![\w-]|\.\w)", re.I)
    other = re.compile(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)+")
    for m in pat.finditer(page or ""):
        before = page[max(0, m.start() - window):m.start()]
        after = page[m.end():m.end() + window]
        # only the stretch between the name and this address may count
        prev = list(other.finditer(before))
        if prev:
            before = before[prev[-1].end():]
        cut = other.search(after)
        after = after[:cut.start()] if cut else after
        if name_on_page(name, before) or name_on_page(name, after):
            return True
    return False


RESOLVE = None      # tests swap in a resolver; None = socket.getaddrinfo


def _public_url(url: str, resolve=None) -> bool:
    """Only fetch public web pages: http(s), and every address the host
    resolves to is a global one (no localhost, private, link-local...)."""
    import ipaddress
    import socket
    s = urlsplit(url or "")
    try:
        host = (s.hostname or "").lower().rstrip(".")
        port = s.port
    except ValueError:
        return False
    if s.scheme not in ("http", "https") or not host:
        return False
    try:
        infos = (resolve or RESOLVE or socket.getaddrinfo)(host, port or 443)
        addrs = {str(i[4][0]) for i in infos}
        return bool(addrs) and all(
            ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs)
    except (OSError, UnicodeError, ValueError):
        return False


def _get_public(url: str, get=None, hops: int = 5, resolve=None):
    """A GET where every hop, redirects included, is a public page; None if not."""
    from urllib.parse import urljoin
    import requests
    for _ in range(hops + 1):
        if not _public_url(url, resolve):
            return None
        if get is not None:
            return get(url)
        r = requests.get(url, headers={"User-Agent": UA,
                                       "Accept-Language": "en-US,en;q=0.9"},
                         timeout=20, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            url = urljoin(url, r.headers["location"])
            continue
        return r
    return None


def _page(url: str, cache: dict, get=None) -> str:
    if url in cache:
        return cache[url]
    text = ""
    if re.match(r"^https?://", url or ""):
        try:
            r = _get_public(url, get)
            if r is not None and r.status_code == 200:
                ctype = r.headers.get("content-type", "")
                if "pdf" in ctype or url.lower().split("?")[0].endswith(".pdf"):
                    text = pdf_text(r.content)
                else:
                    text = html_text(r.text) if "html" in ctype or not ctype else r.text
        except Exception as e:
            log.info("verify fetch %s failed: %s", url, e)
    cache[url] = text
    return text


def pdf_text(data: bytes, pages: int = 30) -> str:
    try:
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in reader.pages[:pages])
    except Exception as e:
        log.info("pdf not readable: %s", e)
        return ""


def verify(candidate: dict, company: str, cache: dict | None = None,
           get=None) -> dict:
    """What a page fetched now shows about one proposed person."""
    cache = {} if cache is None else cache
    name = person_name(candidate.get("name"))
    # page text below has "." and "-" as spaces; the company words too
    tokens = [" ".join(t.replace("-", " ").split()) for t in company_tokens(company)]
    urls = []
    li = str(candidate.get("linkedin_url") or "").strip()
    if li:
        urls.append(li)
    for s in candidate.get("sources") or []:
        u = str((s or {}).get("url") or "").strip()
        if u and u not in urls:
            urls.append(u)
    checks = []
    for url in urls[:5]:
        text = _page(url, cache, get)
        low = " " + " ".join(_norm(text).replace(".", " ").replace("-", " ").split()) + " "
        checks.append({"url": url, "fetched": bool(text),
                       "name": bool(text) and name_on_page(name, text),
                       "company": bool(text) and all(f" {t} " in low for t in tokens)})
    person_ok = any(c["name"] and c["company"] for c in checks)
    email = str(candidate.get("email") or "").strip().strip("<>.,;").lower()
    email_src = str(candidate.get("email_source_url") or "").strip()
    email_ok = False
    email_year = 0
    if email and EMAIL.match(email) and email_src:
        page = _page(email_src, cache, get)
        email_ok = email_on_page(email, page) and email_is_theirs(email, name, page)
        email_year = source_year(email_src, page, email) if email_ok else 0
    linkedin_ok = bool(re.match(r"^https?://([a-z]+\.)?linkedin\.com/in/[^/?#]+", li)) \
        and any(c["url"] == li and c["name"] for c in checks)
    return {"person_verified": person_ok, "checks": checks,
            "email": email if email_ok else "",
            "email_claimed": email if email and not email_ok else "",
            "email_source": email_src if email_ok else "",
            "email_year": email_year,
            "linkedin_verified": linkedin_ok}


EXEC = re.compile(r"\b(chief\b.*\bofficer|ceo|cto|coo|cfo|president|founder|"
                  r"co-founder|cofounder|chairman)\b", re.I)


def is_exec(title) -> bool:
    """C-suite / founder: rarely the person who owns an intern or new-grad hire."""
    return bool(EXEC.search(str(title or ""))) and not re.search(
        r"vice president|\bvp\b", str(title or ""), re.I)


def clean_title(title) -> str:
    """The model's own hedges ("per TheOrg, unverified") are not a title."""
    t = re.sub(r"\([^)]*\b(unverified|per |bio says|likely|possibly|according)[^)]*\)",
               "", str(title or ""), flags=re.I)
    return " ".join(t.split()).strip(" ,;-")


def source_year(url: str, text: str, needle: str = "") -> int:
    """The newest year a source shows (in its URL, or next to `needle` on
    the page); 0 when it shows none."""
    years = [int(y) for y in re.findall(r"(?<!\d)(20[0-3]\d)(?=\d{0,4}(?!\d))", url or "")]
    if not years and needle and text:
        i = text.lower().find(needle.lower())
        if i >= 0:
            years = [int(y) for y in re.findall(r"\b(20[0-3]\d)\b",
                                                 text[max(0, i - 600):i + 600])]
    return max(years) if years else 0


def pick(candidates: list[dict], verdicts: list[dict]):
    """The first verified person with a verified email among the first two,
    else the first verified person."""
    ok = [(c, v) for c, v in zip(candidates, verdicts) if v["person_verified"]]
    ok.sort(key=lambda cv: is_exec(cv[0].get("title")))    # stable: model order kept
    for c, v in ok[:2]:
        if v["email"]:
            return c, v
    return ok[0] if ok else (None, None)


# ------------------------------------------------------------ the note
COMPOSE_SYSTEM = """You write one short email from a student who has just \
applied for a job to the person who runs the hiring team. It must read like \
a person wrote it for this one reader, not a template.
Rules:
- 70 to 140 words in the body. Plain text, no markdown, no bullet lists.
- Open with "Hi <first name>," then say in one sentence that they just \
applied for <exact job title> at <company>.
- One or two concrete, TRUE facts from the applicant background that fit \
this team's work (use only facts given; never invent numbers, employers, \
skills or results). Connect them to the team clues.
- One sentence asking for a short chat or for the right person to talk to.
- Sign off with the applicant's name and the one-line signature given.
- Never claim a referral, a mutual contact or that you know the reader. \
Don't flatter. No "I hope this email finds you well", no "I am writing to \
express my interest", no "passionate", no attachments mentioned.
- Subject: at most 9 words, names the role, no clickbait.
Reply with ONE JSON object and nothing else: {"subject": "", "body": ""}"""

BANNED = ("hope this email finds you", "hope this finds you", "i am writing to",
          "passionate", "dear sir", "dear madam", "to whom it may concern",
          "synergy", "attached", "attachment", "rockstar", "ninja",
          "as an ai", "i'd love to pick your brain")


def signature(me: dict) -> str:
    line = ", ".join(x for x in (f"{me['major']} at {me['school']}" if me["major"]
                                 and me["school"] else me["school"],
                                 f"graduating {me['grad']}" if me["grad"] else "") if x)
    return "\n".join(filter(None, [me["name"], line, " | ".join(me["links"][:2])]))


def lint(subject: str, body: str, app: dict, contact: dict,
         facts: str | None = None) -> list[str]:
    """What is wrong with a draft. facts: the text it may take numbers from."""
    problems = []
    words = len(body.split())
    if not subject.strip():
        problems.append("no subject")
    if len(subject.split()) > 12:
        problems.append("subject too long")
    if words < 50 or words > 170:
        problems.append(f"body is {words} words (50-170)")
    if re.search(r"\[[^\]]*\]|\{[^}]*\}|<[A-Za-z ]+>|\bTODO\b|\bXX+\b", subject + body):
        problems.append("placeholder left in")
    low = (subject + " " + body).lower()
    for b in BANNED:
        if b in low:
            problems.append(f"boilerplate: {b!r}")
    if company_tokens(app.get("company") or "")[0] not in _norm(body):
        problems.append("doesn't name the company")
    first = (contact.get("name") or "").split()[0] if contact.get("name") else ""
    if first and first.lower() not in body.lower()[:80]:
        problems.append("doesn't greet the contact by name")
    if "applied" not in low:
        problems.append("doesn't say they applied")
    if facts is not None:
        known = _norm(facts)
        asks = re.sub(r"\b\d{1,2}[- ]?(?:minutes?|mins?)\b", " ", body, flags=re.I)
        for num in set(re.findall(r"\d[\d,.]*%?", asks)):
            if num.rstrip(".,") not in known:
                problems.append(f"number {num!r} is not in the background")
    return problems


def template(app: dict, contact: dict, me: dict, clues: list[str]) -> tuple[str, str]:
    """The plain fallback: honest, short, nothing invented."""
    first = (contact.get("name") or "").split()[0]
    team = f" and saw it sits with {contact['team']}" if contact.get("team") else ""
    subject = f"{app.get('title')} application - {me['name']}"
    body = (f"Hi {first},\n\n"
            f"I just applied for the {app.get('title')} role at {app.get('company')}"
            f"{team}. I'm studying {me['major'] or 'computer science'} at "
            f"{me['school'] or 'university'} and the work described in the posting "
            "lines up closely with what I have been building.\n\n"
            "If you are the right person, would you be open to a 15-minute chat? "
            "If not, I'd be grateful if you could point me to whoever is hiring "
            "for this role.\n\nThank you,\n" + signature(me))
    return subject, body


def compose_prompt(app, contact, me, clues, problems=None) -> str:
    return "\n".join(filter(None, [
        f"Company: {app.get('company')}", f"Exact job title: {app.get('title')}",
        f"Reader: {contact.get('name')}, {contact.get('title') or ''}"
        + (f" ({contact['team']})" if contact.get("team") else ""),
        "Team clues from the posting:\n- " + "\n- ".join(clues) if clues else "",
        f"Signature to end with:\n{signature(me)}",
        "Applicant background (facts you may use):\n" + me["background"][:7000]
        if me["background"] else "",
        "Your last draft failed these checks, fix them: " + "; ".join(problems)
        if problems else "",
    ]))


def compose(app: dict, contact: dict, me: dict, clues: list[str],
            runner=None) -> tuple[str, str, str]:
    """(subject, body, composed_by)."""
    run = runner or (lambda prompt: _compose_run(prompt))
    problems = None
    for _ in range(2):
        try:
            data = parse_json(run(compose_prompt(app, contact, me, clues, problems)))
        except Exception as e:
            log.info("compose failed for %s: %s", app.get("id"), e)
            break
        subject = str(data.get("subject") or "").strip()
        body = str(data.get("body") or "").strip()
        facts = " ".join([me["background"], signature(me), str(app.get("title")),
                          str(app.get("company")), " ".join(clues)])
        problems = lint(subject, body, app, contact, facts)
        if not problems:
            return subject, body, "model"
        log.info("draft for %s rejected: %s", app.get("id"), problems)
    subject, body = template(app, contact, me, clues)
    return subject, body, "template"


def _compose_run(prompt: str) -> str:
    from . import claudecode
    return claudecode.run_text(prompt, COMPOSE_SYSTEM, model=MODEL,
                               timeout=COMPOSE_TIMEOUT_SECS)


# ------------------------------------------------------------ the store
SCHEMA = """
CREATE TABLE IF NOT EXISTS outreach (
    listing_id      TEXT PRIMARY KEY,
    company         TEXT,
    company_key     TEXT,
    title           TEXT,
    url             TEXT,
    applied_at      REAL,
    submit_evidence TEXT,
    status          TEXT NOT NULL,
    reason          TEXT DEFAULT '',
    contact_name    TEXT DEFAULT '',
    contact_title   TEXT DEFAULT '',
    contact_team    TEXT DEFAULT '',
    contact_linkedin TEXT DEFAULT '',
    recipient_email TEXT DEFAULT '',
    email_source    TEXT DEFAULT '',
    subject         TEXT DEFAULT '',
    body            TEXT DEFAULT '',
    composed_by     TEXT DEFAULT '',
    team_clues      TEXT DEFAULT '[]',
    research        TEXT DEFAULT '{}',
    duplicate_of    TEXT DEFAULT '',
    draft_id        TEXT DEFAULT '',
    created_at      REAL,
    updated_at      REAL,
    drafted_at      REAL,
    sent_at         REAL
);
CREATE INDEX IF NOT EXISTS outreach_company ON outreach(company_key);
CREATE INDEX IF NOT EXISTS outreach_email ON outreach(recipient_email);
"""


def default_path() -> str:
    from . import config
    return os.environ.get("AJAP_OUTREACH_DB",
                          os.path.join(config.DATA_DIR, "outreach.db"))


class Store:
    def __init__(self, path: str = ""):
        self.path = path or default_path()
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def get(self, listing_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM outreach WHERE listing_id=?",
                              (listing_id,)).fetchone()
        return dict(r) if r else None

    def save(self, row: dict) -> dict:
        now = time.time()
        old = self.get(row["listing_id"]) or {}
        if old.get("status") in (DRAFTED, SENT) and row.get("status") not in (
                None, DRAFTED, SENT, SKIPPED):
            return old          # a note in Outlook/sent is never overwritten
        merged = {**old, **row, "updated_at": now,
                  "created_at": old.get("created_at") or now}
        cols = list(merged)
        self.conn.execute(
            f"INSERT OR REPLACE INTO outreach ({','.join(cols)}) VALUES "
            f"({','.join('?' * len(cols))})", [merged[c] for c in cols])
        self.conn.commit()
        return self.get(row["listing_id"])

    def all(self, status: str = "", limit: int = 50) -> list[dict]:
        sql, args = "SELECT * FROM outreach", []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY COALESCE(applied_at, created_at) DESC LIMIT ?"
        return [dict(r) for r in self.conn.execute(sql, args + [int(limit)])]

    def active_for_company(self, key: str, exclude: str, since: float) -> dict | None:
        r = self.conn.execute(
            f"SELECT * FROM outreach WHERE company_key=? AND listing_id<>? AND "
            f"status IN ({','.join('?' * len(ACTIVE))}) AND created_at>=? "
            "ORDER BY created_at LIMIT 1", (key, exclude, *ACTIVE, since)).fetchone()
        return dict(r) if r else None

    def same_person(self, exclude: str, email: str, linkedin: str) -> dict | None:
        for col, val in (("recipient_email", email), ("contact_linkedin", linkedin)):
            if not val:
                continue
            r = self.conn.execute(
                f"SELECT * FROM outreach WHERE lower({col})=lower(?) AND listing_id<>? "
                f"AND status IN ({','.join('?' * len(ACTIVE))}) LIMIT 1",
                (val, exclude, *ACTIVE)).fetchone()
            if r:
                return dict(r)
        return None

    def by_draft(self, draft_id: str) -> dict | None:
        """The row whose Outlook draft this is: the full id, or the 12-char
        short id Donna shows."""
        draft_id = str(draft_id or "").strip()
        if len(draft_id) < 12:
            return None
        for r in self.conn.execute(
                "SELECT * FROM outreach WHERE draft_id<>'' AND status IN (?,?)",
                (DRAFTED, SKIPPED)):
            full = r["draft_id"]
            if full == draft_id or full.endswith(draft_id) or draft_id.endswith(full):
                return dict(r)
        return None


# ------------------------------------------------------------ the pipeline
# A fresh look clears everything an earlier one found.
CLEARED = {"reason": "", "contact_name": "", "contact_title": "", "contact_team": "",
           "contact_linkedin": "", "recipient_email": "", "email_source": "",
           "subject": "", "body": "", "composed_by": "", "duplicate_of": "",
           "team_clues": "[]", "research": "{}"}


def _base_row(app: dict) -> dict:
    return {**CLEARED, "listing_id": app["id"], "company": app.get("company") or "",
            "company_key": company_key(app.get("company") or ""),
            "title": app.get("title") or "", "url": app.get("url") or "",
            "applied_at": app.get("applied_at"),
            "submit_evidence": str(app.get("status_reason") or "")[:300]}


def prepare(store: Store, app: dict, me: dict, *, force: bool = False,
            research=None, composer=None, get=None, now: float = None) -> dict:
    """One application's outreach row: existing one, a duplicate marker, or
    a fresh research + verify + compose. Never sends anything."""
    if not is_submitted(app):
        raise OutreachError(f"{app.get('company')} {app.get('title')} was not "
                            "submitted; no outreach for it")
    now = time.time() if now is None else now
    old = store.get(app["id"])
    if old and old["status"] in (DRAFTED, SENT):
        return old
    if old and old["status"] != ERROR and not force:
        return old
    row = _base_row(app)
    # even when forced: one note per company at a time
    other = store.active_for_company(row["company_key"], app["id"],
                                     now - DEDUPE_DAYS * 86400)
    if other:
        return store.save({**row, "status": DUPLICATE, "duplicate_of":
                           other["listing_id"], "reason":
                           f"{other['company']} is already being contacted "
                           f"for {other['title']} ({other['status']})"})
    posting = fetch_posting(app.get("url") or "", get=get)
    clues = team_clues(posting)
    prompt = research_prompt(app, posting, clues)
    try:
        reply = research(prompt) if research else _research_run(prompt)
    except Exception as e:
        log.warning("outreach research failed for %s: %s", app["id"], e)
        return store.save({**row, "status": ERROR, "reason":
                           f"research failed: {str(e)[:200]}",
                           "team_clues": json.dumps(clues)})
    data = parse_json(reply)
    candidates = [{**c, "name": person_name(c.get("name"))}
                  for c in (data.get("candidates") or [])
                  if isinstance(c, dict) and person_name(c.get("name"))][:MAX_CANDIDATES]
    cache: dict = {}
    verdicts = [verify(c, app.get("company") or "", cache, get) for c in candidates]
    research_log = {"team": data.get("team") or "", "candidates": [
        {**c, "verification": v} for c, v in zip(candidates, verdicts)],
        "posting_read": bool(posting)}
    contact, verdict = pick(candidates, verdicts)
    base = {**row, "team_clues": json.dumps(clues),
            "research": json.dumps(research_log)}
    if contact is None:
        why = ("no candidate came back" if not candidates else
               f"{len(candidates)} candidate(s) proposed, none could be verified "
               "on a page fetched now")
        return store.save({**base, "status": NO_CONTACT, "reason": why,
                           "subject": "", "body": ""})
    linkedin = str(contact.get("linkedin_url") or "") if verdict["linkedin_verified"] \
        else ""
    dup = store.same_person(app["id"], verdict["email"], linkedin)
    fields = {"contact_name": contact["name"].strip(),
              "contact_title": clean_title(contact.get("title")),
              "contact_team": str(contact.get("team") or data.get("team") or "").strip(),
              "contact_linkedin": linkedin,
              "recipient_email": verdict["email"],
              "email_source": verdict["email_source"]}
    if dup:
        return store.save({**base, **fields, "status": DUPLICATE,
                           "duplicate_of": dup["listing_id"],
                           "reason": f"{contact['name']} is already being contacted "
                                     f"about {dup['company']} {dup['title']}"})
    warnings = []
    this_year = time.localtime(now).tm_year
    if verdict["email"] and verdict.get("email_year") and \
            verdict["email_year"] <= this_year - 3:
        warnings.append(f"the page showing the email is from {verdict['email_year']}; "
                        "it may be out of date")
    if is_exec(fields["contact_title"]):
        warnings.append("a top executive: unlikely to own this hire, consider skipping")
    subject, body, by = compose(app, {**contact, "title": fields["contact_title"],
                                      "team": fields["contact_team"]},
                                me, clues, composer)
    status = READY if verdict["email"] else LINKEDIN_ONLY
    reason = ("email verified on a public page" if verdict["email"] else
              "no verified email" + (" (an address the model suggested was not "
                                     "printed on its cited page as theirs; dropped)"
                                     if verdict["email_claimed"] else "")
              + ": message them on LinkedIn or skip")
    if warnings:
        reason += "; WARNING: " + "; ".join(warnings)
    return store.save({**base, **fields, "status": status, "reason": reason,
                       "subject": subject, "body": body, "composed_by": by})


def pending(store: Store, apps: list[dict], limit: int = 3) -> list[dict]:
    """Submitted applications (newest first) with no outreach row yet, or a
    failed one to retry."""
    out = []
    for app in apps:
        if app.get("archived_at"):
            continue            # archived by the owner: only when named
        row = store.get(app["id"])
        if row is None or row["status"] == ERROR:
            out.append(app)
        if len(out) >= limit:
            break
    return out


def run(store: Store, source: dict, *, limit: int = 3, ids=None, force=False,
        expect_name: str = "", research=None, composer=None, get=None) -> list[dict]:
    """Prepare outreach for the newest submitted applications (or the given
    listing ids / company names)."""
    me = applicant(source.get("profile") or {}, source.get("background") or "",
                   expect_name)
    apps = source.get("apps") or []
    if ids:
        want = [str(i).strip().lower() for i in ids if str(i).strip()]
        chosen = [a for a in apps if a["id"].lower() in want or
                  _norm(a.get("company")) in [_norm(w) for w in want]]
        if not chosen:
            raise OutreachError("none of those is a submitted application: "
                                + ", ".join(ids))
        chosen = chosen[:max(1, limit)]
    else:
        chosen = pending(store, apps, limit)
    return [prepare(store, a, me, force=force, research=research,
                    composer=composer, get=get) for a in chosen]


# ------------------------------------------------------------ Outlook
def draft(store: Store, listing_id: str, drafter) -> dict:
    """Put a ready note in Outlook Drafts once. drafter(to, subject, body)
    returns the draft id. Sending stays with the approval-gated send."""
    row = store.get(listing_id)
    if row is None:
        raise OutreachError(f"no outreach prepared for {listing_id}")
    if row["status"] in (DRAFTED, SENT):
        return row
    if row["status"] != READY or not row["recipient_email"]:
        raise OutreachError(
            f"not draftable ({row['status']}): {row['reason'] or 'no verified email'}")
    dup = store.same_person(listing_id, row["recipient_email"], "")
    if dup and dup["status"] in (DRAFTED, SENT):
        raise OutreachError(f"{row['recipient_email']} already has a note "
                            f"({dup['company']} {dup['title']}, {dup['status']})")
    draft_id = drafter(row["recipient_email"], row["subject"], row["body"])
    if not draft_id:
        raise OutreachError("Outlook didn't return a draft id")
    return store.save({"listing_id": listing_id, "status": DRAFTED,
                       "draft_id": draft_id, "drafted_at": time.time()})


def mark_sent(draft_id: str, path: str = "") -> dict | None:
    """Called after an approved send_email_draft: the note went out."""
    path = path or default_path()
    if not draft_id or not os.path.exists(path):
        return None
    with Store(path) as store:
        row = store.by_draft(draft_id)
        if row is None:
            return None
        return store.save({"listing_id": row["listing_id"], "status": SENT,
                           "sent_at": time.time()})


def skip(store: Store, listing_id: str, why: str = "") -> dict:
    row = store.get(listing_id)
    if row is None:
        raise OutreachError(f"no outreach prepared for {listing_id}")
    if row["status"] == SENT:
        raise OutreachError("already sent")
    note = why or "skipped by the owner"
    if row["draft_id"]:
        note += " (its Outlook draft is still in Drafts: delete it there)"
    return store.save({"listing_id": listing_id, "status": SKIPPED, "reason": note})


def find(store: Store, ref: str) -> dict | None:
    """A row by listing id, a unique id prefix/suffix (6+ characters) or a
    company with one row. Raises when the reference is ambiguous."""
    ref = str(ref or "").strip()
    row = store.get(ref)
    if row or not ref:
        return row
    rows = store.all(limit=5000)
    hits = [r for r in rows if len(ref) >= 6 and (
        r["listing_id"].endswith(ref) or r["listing_id"].startswith(ref))] or \
        [r for r in rows if _norm(r["company"]) == _norm(ref)]
    if len(hits) > 1:
        raise OutreachError(f"{ref!r} matches {len(hits)} applications; use the "
                            "id: " + "; ".join(summary_line(r) for r in hits[:6]))
    return hits[0] if hits else None


# ------------------------------------------------------------ text
def _when(ts) -> str:
    try:
        return time.strftime("%b %d %Y", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return "?"


def linkedin_search(name: str, company: str) -> str:
    from urllib.parse import quote
    return ("https://www.linkedin.com/search/results/people/?keywords="
            + quote(f"{name} {company}"))


def summary_line(row: dict) -> str:
    who = row["contact_name"] or "-"
    if row["contact_title"]:
        who += f" ({row['contact_title']})"
    to = row["recipient_email"] or ("LinkedIn only" if row["status"] == LINKEDIN_ONLY
                                    else "")
    return (f"{row['company']} - {row['title']} [{row['status']}] {who}"
            + (f" -> {to}" if to else "") + f"  id={row['listing_id']}")


def render(row: dict) -> str:
    """Everything the owner needs to review and send one note."""
    lines = [f"{row['company']} - {row['title']}",
             f"Application: submitted {_when(row['applied_at'])}; evidence: "
             f"{(row['submit_evidence'] or '')[:140]}",
             f"Posting: {row['url']}",
             f"Status: {row['status']} - {row['reason']}"]
    if row["duplicate_of"]:
        lines.append(f"Same company/person as: {row['duplicate_of']}")
    if row["contact_name"]:
        lines.append(f"Contact: {row['contact_name']}, {row['contact_title']}"
                     + (f" ({row['contact_team']})" if row["contact_team"] else ""))
        if row["contact_linkedin"]:
            lines.append(f"LinkedIn: {row['contact_linkedin']} (profile shows their name)")
        else:
            lines.append("LinkedIn: no profile verified; search: "
                         + linkedin_search(row["contact_name"], row["company"]))
    if row["status"] in (READY, DRAFTED, SENT):
        lines.append(f"To: {row['recipient_email']} (verified: printed on "
                     f"{row['email_source']})")
    elif row["status"] == DUPLICATE:
        lines.append("To: nobody - this company/person is already being contacted; "
                     "don't contact them again.")
    elif row["contact_name"]:
        lines.append("To: no verified email - unavailable. Send it as a LinkedIn "
                     "message instead, or skip.")
    if row["subject"] and row["status"] != DUPLICATE:
        lines += [f"Subject: {row['subject']}", "Body:", row["body"]]
    clues = json.loads(row["team_clues"] or "[]")
    if clues:
        lines.append("Team clues from the posting: " + " | ".join(c[:160] for c in clues[:4]))
    research = json.loads(row["research"] or "{}")
    for c in research.get("candidates") or []:
        v = c.get("verification") or {}
        ok = [ch["url"] for ch in v.get("checks") or [] if ch.get("name") and ch.get("company")]
        lines.append(f"Checked: {c.get('name')} ({c.get('title') or '?'}) - "
                     + (f"verified on {', '.join(ok[:2])}" if ok else
                        "NOT verified (name + company not on any fetched page)"))
    if row["draft_id"]:
        lines.append(f"Outlook draft_id={row['draft_id'][-12:]}")
    if row["composed_by"] == "template":
        lines.append("(Body is the plain template: the model's draft failed checks.)")
    return "\n".join(lines)


# ------------------------------------------------------------ CLI
USAGE = """python3 main.py outreach list [--status S]
python3 main.py outreach prepare [--limit N] [--source remote|local] [--force] [<listing id|company> ...]
python3 main.py outreach show <listing id|company>
python3 main.py outreach draft <listing id|company>   # into Outlook Drafts (Donna person: --as <person id>)
python3 main.py outreach skip <listing id|company>"""


def _opt(args: list, name: str, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            val = args[i + 1]
            del args[i:i + 2]
            return val
    return default


def outlook_drafter(donna_person: str):
    """drafter(to, subject, body) -> Outlook draft id, through Donna's
    Outlook connection (a draft only; sending is the gated tool)."""
    def drafter(to, subject, body):
        from donna import capabilities
        out = capabilities.call(donna_person, "email_draft",
                                {"to": [to], "subject": subject, "body": body})
        m = re.search(r"draft_id=(\S+)", out or "")
        if not m:
            raise OutreachError(out or "no draft made")
        return capabilities._full_id(donna_person, m.group(1))
    return drafter


def _owner_id() -> str:
    try:
        from donna import persons
        return persons.owner()
    except Exception:
        return ""


def _donna_name(person_id: str) -> str:
    try:
        from donna import persons
        return persons.get(person_id).name or ""
    except Exception:
        return ""


def cli(args: list, cfg=None) -> int:
    args = list(args)
    cmd = args.pop(0) if args else ""
    status = _opt(args, "--status", "")
    limit = int(_opt(args, "--limit", 3))
    kind = _opt(args, "--source", "")
    who = _opt(args, "--as", os.environ.get("AJAP_OUTREACH_DONNA_PERSON", "")
                              or _owner_id())
    expect = _opt(args, "--name", os.environ.get("AJAP_OUTREACH_NAME", "")) \
        or _donna_name(who)
    force = "--force" in args
    args = [a for a in args if a != "--force"]
    with Store() as store:
        if cmd == "list":
            rows = store.all(status, limit=max(limit, 50))
            print("\n".join(summary_line(r) for r in rows) or "no outreach yet")
            return 0
        if cmd == "prepare":
            try:
                src = get_source(kind, cfg)
                rows = run(store, src, limit=limit, ids=args or None, force=force,
                           expect_name=expect)
            except OutreachError as e:
                print(f"prepare: {e}")
                return 1
            for r in rows:
                print(render(r), end="\n\n")
            if not rows:
                print(f"nothing new: all {len(src['apps'])} submitted applications "
                      "already have outreach" if src["apps"] else
                      "no submitted applications yet")
            return 0
        if cmd in ("show", "draft", "skip") and args:
            try:
                row = find(store, args[0])
            except OutreachError as e:
                print(e)
                return 1
            if row is None:
                print(f"no outreach for {args[0]} (run: outreach prepare {args[0]})")
                return 1
            try:
                if cmd == "draft":
                    row = draft(store, row["listing_id"], outlook_drafter(who))
                elif cmd == "skip":
                    row = skip(store, row["listing_id"], " ".join(args[1:]))
            except OutreachError as e:
                print(f"{cmd}: {e}")
                return 1
            print(render(row))
            return 0
    print(USAGE)
    return 1
