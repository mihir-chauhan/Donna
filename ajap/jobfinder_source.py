"""Postings from JobFinder, resolved to a link AJAP can actually fill.

JobFinder (the C++ collector in `JobFinder/`) finds postings on LinkedIn and
similar boards. A LinkedIn job page is not an application form — the form lives
on the company's ATS — so each posting is matched, by company and title, to one
AJAP can fill:

1. a listing already known from Simplify, zshah, a GitHub repo or a direct
   Greenhouse/Lever/Ashby poll; failing that
2. the company's own ATS board, polled live when its token is known.

A resolved posting takes the ATS link as its `url` (so the queue's URL dedupe
folds it into the existing row) and keeps the LinkedIn link as `board_url`. An
unresolved one is still listed — it was found, and may be worth applying to —
but as `needs_review` with UNRESOLVED_REASON, the reason the GUI filters on for
"apply manually".

JobFinder's database is opened read-only: it owns that file, and its
applied/not-applied flags are the operator's.
"""
from __future__ import annotations


import logging
import os
import re
import sqlite3

from . import filters

log = logging.getLogger("ajap.jobfinder_source")

SOURCE = "jobfinder"
UNRESOLVED_REASON = "apply manually — no fillable link found"
# An unresolved posting queued to be walked from its board link (the walk
# follows the board's Apply to the employer's site; see walk_board_postings).
WALK_REASON = "board posting — AJAP follows its Apply to the employer's form"
# Hosts whose job pages are not application forms.
BOARD_HOSTS = ("linkedin.com", "indeed.com", "joinhandshake.com", "glassdoor.com")

_SEASON_YEAR_RE = re.compile(
    r"\b(spring|summer|fall|autumn|winter)\b|\b20\d\d\b|['’]\d\d\b", re.I)


_COUNTRY_TAIL_RE = re.compile(r"(\s+(us|usa|u s|united states|uk|canada|remote))+$")


def title_key(title: str) -> str:
    """Comparable title: "SWE Intern, Backend (Summer 2027) - US" == "swe intern backend".

    Seasons, years and a trailing country are dropped because boards append
    them inconsistently.
    """
    text = _SEASON_YEAR_RE.sub(" ", (title or "").lower())
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return _COUNTRY_TAIL_RE.sub("", text)


def same_company(a: str, b: str) -> bool:
    """Whether two company names are the same employer, allowing for a board
    token that extends the name ("doordash" vs board "doordashusa")."""
    a, b = filters.company_key(a), filters.company_key(b)
    if not a or not b:
        return False
    short, long_ = sorted((a, b), key=len)
    return a == b or (len(short) >= 4 and long_.startswith(short))


def is_board_link(url: str) -> bool:
    return any(h in (url or "").lower() for h in BOARD_HOSTS)


def read_rows(db_path: str) -> list[dict]:
    """Active, not-yet-applied JobFinder rows. [] when the file is absent."""
    if not db_path or not os.path.exists(db_path):
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM jobs WHERE active=1 AND applied=0")]
    finally:
        conn.close()


def to_listing(row: dict) -> dict:
    """A JobFinder row in AJAP's listing shape, still pointing at the board."""
    title = row.get("title", "")
    return {
        "id": f"{SOURCE}:{row.get('source', '')}:{row.get('external_id') or row.get('id', '')}",
        "source": SOURCE,
        "company": row.get("company", ""),
        "title": title,
        "url": row.get("url", ""),
        "board_url": row.get("url", ""),
        "season": "",
        "location": row.get("location", ""),
        "sponsorship": "",
        "posted_at": row.get("posted_at", ""),
        "job_type": filters.classify_job_type(title, row.get("employment_type", "")),
    }


# Words a board token usually leaves out of a company's name.
_NAME_SUFFIXES = {"inc", "llc", "ltd", "corp", "corporation", "co", "company",
                  "incorporated", "technologies", "technology", "group",
                  "holdings", "investments", "the", "usa", "us", "labs"}


def guess_tokens(company: str) -> list[str]:
    """Board tokens a company probably uses on Greenhouse / Lever / Ashby:
    "Park Place Technologies" -> parkplacetechnologies, parkplace, park-place."""
    words = [w for w in re.split(r"[^a-z0-9]+", (company or "").lower()) if w]
    if not words:
        return []
    core = [w for w in words if w not in _NAME_SUFFIXES] or words
    out = ["".join(words), "".join(core), "-".join(core)]
    if len(core[0]) >= 5:
        out.append(core[0])
    return [t for t in dict.fromkeys(out) if len(t) >= 3][:4]


def _tokens(title: str) -> set:
    return set(title_key(title).split())


class Resolver:
    """Matches board postings to fillable listings AJAP knows or can fetch."""

    def __init__(self, known: list[dict], board_tokens: dict, pollers: dict,
                 guess: bool = True):
        # known: listings already in the store; board_tokens: company_key ->
        # [(platform, token)]; pollers: platform -> fn(token) -> listings.
        self.by_title: dict = {}
        self.by_company: dict = {}
        for listing in known:
            self._add(listing)
        self.board_tokens = board_tokens
        self.pollers = pollers
        self.guess = guess
        # Whether this company's guessed boards may be polled now; fetch()
        # remembers a miss for a week so each cycle is not dozens of 404s.
        self.may_guess = lambda company_key: True
        self._polled: set = set()
        self._guessed: set = set()

    def _add(self, listing: dict):
        if listing.get("url") and not is_board_link(listing["url"]):
            self.by_title.setdefault(title_key(listing["title"]), []).append(listing)
            self.by_company.setdefault(
                filters.company_key(listing.get("company", "")), []).append(listing)

    def match(self, company: str, title: str) -> dict | None:
        """A known fillable listing with this title at this company."""
        candidates = self.by_title.get(title_key(title), [])
        exact = [c for c in candidates
                 if filters.company_key(c["company"]) == filters.company_key(company)]
        loose = [c for c in candidates if same_company(c["company"], company)]
        return (exact or loose or [None])[0]

    def close_match(self, company: str, title: str) -> dict | None:
        """A listing at this company whose title is the same words give or
        take one ("Software Engineer - Internship" / "Software Engineer
        Intern"): boards reword titles more than they change them."""
        want = _tokens(title)
        if len(want) < 2:
            return None
        best, score = None, 0.0
        for key, rows in self.by_company.items():
            if not rows or not same_company(rows[0].get("company", ""), company):
                continue
            for row in rows:
                have = _tokens(row.get("title", ""))
                overlap = len(want & have) / max(len(want | have), 1)
                if overlap > score:
                    best, score = row, overlap
        return best if score >= 0.75 else None

    def resolve(self, listing: dict) -> str:
        """The fillable URL for a board posting, or "" when there is none."""
        company, title = listing["company"], listing["title"]
        hit = self.match(company, title)
        if hit is None:
            for platform, token in self.board_tokens.get(
                    filters.company_key(company), []):
                self._poll(platform, token)
            hit = self.match(company, title)
        if hit is None and self.guess:
            # The company's board under the token its name suggests: a board
            # AJAP has never seen a link to (TicketNest's) is still there.
            key = filters.company_key(company)
            if key not in self._guessed and self.may_guess(key):
                self._guessed.add(key)
                for token in guess_tokens(company):
                    for platform in self.pollers:
                        self._poll(platform, token, company=company)
            hit = self.match(company, title) or self.close_match(company, title)
        return hit["url"] if hit else ""

    def _poll(self, platform: str, token: str, company: str = ""):
        if (platform, token) in self._polled or platform not in self.pollers:
            return
        self._polled.add((platform, token))
        try:
            jobs = self.pollers[platform](token)
        except Exception as e:  # a dead board just means "unresolved"
            log.info("jobfinder: polling %s:%s failed: %s", platform, token, e)
            return
        for job in jobs:
            # The board may name itself by token ("robinhood"); that is the
            # company that led us here, so file it under that name.
            self._add(dict(job, company=company or token))


GUESS_AGAIN_SECS = 7 * 86400


def _guess_due(store, company_key: str) -> bool:
    """Guessed boards for this company were not polled in the last week
    (and are now marked as polled)."""
    import time
    key = "atsguess:" + company_key
    last = store.meta_get(key, "")
    try:
        if last and time.time() - float(last) < GUESS_AGAIN_SECS:
            return False
    except ValueError:
        pass
    store.meta_set(key, str(time.time()))
    return True


def web_resolve(cfg, store, listing: dict, budget: list) -> str:
    """The employer's application link found on the web (webresolve), once
    per posting — the answer, found or not, is kept in the store's meta —
    and at most `budget[0]` lookups per cycle."""
    if store is None:
        return ""
    key = "webresolve:" + listing["id"]
    seen = store.meta_get(key, "")
    if seen:
        return "" if seen == "-" else seen
    if budget[0] <= 0:
        return ""
    budget[0] -= 1
    from . import webresolve
    url = webresolve.find(listing, model=getattr(cfg, "navigator_model", ""))
    store.meta_set(key, url or "-")
    return url


def fetch(cfg, store=None, pollers: dict = None, web=None) -> list[dict]:
    """JobFinder postings as listings, each resolved where possible.

    Unresolved listings carry `_unresolved=True`; the poller inserts them as
    needs_review with UNRESOLVED_REASON. An unresolved posting AJAP already
    lists under the same company and title (another LinkedIn id for the same
    job, say, in a second city) is dropped here — it is the same job.
    """
    rows = read_rows(getattr(cfg, "jobfinder_db_path", ""))
    if not rows:
        return []
    known = store.listings_brief() if store is not None else []
    tokens: dict = {}
    if store is not None:
        for board in store.boards():
            tokens.setdefault(filters.company_key(board["token"]), []).append(
                (board["platform"], board["token"]))
    if pollers is None:
        from .sources import ATS_POLLERS
        pollers = ATS_POLLERS
    resolver = Resolver(known, tokens, pollers,
                        guess=getattr(cfg, "guess_ats_boards", True))
    if store is not None:
        resolver.may_guess = lambda company_key: _guess_due(store, company_key)
    budget = [int(getattr(cfg, "web_resolve_per_cycle", 0) or 0)]
    if web is None:
        web = lambda listing: web_resolve(cfg, store, listing, budget)  # noqa: E731

    def key(listing):
        return filters.company_key(listing["company"]), title_key(listing["title"])

    listed = {key(l) for l in known if is_board_link(l.get("url", ""))}
    out = []
    for row in rows:
        listing = to_listing(row)
        url = resolver.resolve(listing)
        if not url:
            url = web(listing)
        if url:
            listing["url"] = url
        elif key(listing) in listed and not (
                store is not None and store.get_listing(listing["id"])):
            continue  # the same job, already listed under another board link
        else:
            listed.add(key(listing))
            listing["_unresolved"] = True
        out.append(listing)
    return out
