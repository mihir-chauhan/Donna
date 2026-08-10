"""Listing discovery.

Every source is polled on one interval (default five hours) and feeds one queue:

1. SimplifyJobs/Summer2027-Internships — structured listings.json (dev branch).
   SimplifyJobs/New-Grad-Positions too, when new-grad roles are wanted.
2. zshah101 Automated-List — data/internships.csv, rebuilt upstream every 30 min.
3. Direct ATS polling — a local re-implementation of what the Automated-List
   repo's engine does: we derive Greenhouse/Lever/Ashby board tokens from the
   repos' data, then hit those boards' public JSON APIs ourselves. This is what
   lets AJAP see new postings without waiting for an upstream GitHub Action.
4. Any GitHub repo the operator pastes (github_source) and JobFinder's LinkedIn
   finds (jobfinder_source), resolved to fillable links where possible.

The same posting reached through several of these is inserted once: the queue
dedupes on normalized URL (db.normalize_url), and the applied-jobs ledger keeps
anything already dealt with out for good.

When several people share this Mac (people.py), a cycle fetches every source
once and files each posting into every person's database — the queue is
shared — while the screens that depend on who you are (the citizenship /
clearance skip, the applied ledger) run per person.
"""
from __future__ import annotations


import csv
import io
import logging
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from . import config, filters, github_source, jobfinder_source, ledger
from .db import Store, normalize_url

log = logging.getLogger("ajap.sources")

UA = {"User-Agent": "AJAP/0.1 (personal internship application assistant)"}
TIMEOUT = 25

SIMPLIFY_NEW_GRAD_URL = (
    "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions"
    "/dev/.github/scripts/listings.json"
)

# The embed form (boards.greenhouse.io/embed/job_app?for=acme) is checked first:
# the plain pattern would otherwise read its path and call the board "embed".
GREENHOUSE_EMBED_RE = re.compile(r"greenhouse\.io/embed/job_app\?(?:.*&)?for=([A-Za-z0-9_-]+)")
GREENHOUSE_URL_RE = re.compile(
    r"(?:job-boards|boards)\.greenhouse\.io/(?!embed\b)([A-Za-z0-9_-]+)")
LEVER_URL_RE = re.compile(r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_-]+)")
ASHBY_URL_RE = re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.-]+)")

UNRESOLVED_STATUS = "needs_review"


# ---------------------------------------------------------------- repo sources

def fetch_simplify(url: str = None, source: str = "simplify",
                   job_type: str = "internship") -> list[dict]:
    resp = requests.get(url or config.SIMPLIFY_LISTINGS_URL, headers=UA,
                        timeout=TIMEOUT)
    resp.raise_for_status()
    return github_source.listings_from_simplify(resp.json(), source,
                                                job_type=job_type)


def fetch_simplify_new_grad() -> list[dict]:
    return fetch_simplify(SIMPLIFY_NEW_GRAD_URL, "simplify_newgrad", "new_grad")


def fetch_zshah() -> list[dict]:
    resp = requests.get(config.ZSHAH_CSV_URL, headers=UA, timeout=TIMEOUT)
    resp.raise_for_status()
    out = []
    for row in csv.DictReader(io.StringIO(resp.text)):
        title = row.get("title", "")
        season = row.get("season", "") or row.get("seasons", "")
        out.append({
            "id": f"zshah:{row.get('id', '')}",
            "source": "zshah",
            "company": row.get("company", ""),
            "title": title,
            "url": row.get("url", ""),
            "season": season,
            "location": row.get("location", ""),
            "sponsorship": row.get("sponsorship", ""),
            "posted_at": row.get("posted_at", ""),
            "job_type": filters.classify_job_type(
                title, f"{season} {row.get('program', '')}") or "internship",
            "_raw_id": row.get("id", ""),
        })
    return out


# ------------------------------------------------------------ board discovery

def discover_board(listing: dict) -> tuple[str, str] | None:
    """(platform, token) from a listing's id or URL, if it's a pollable ATS."""
    raw_id = listing.get("_raw_id", "")
    parts = raw_id.split(":")
    if len(parts) == 3 and parts[0] in ("greenhouse", "lever", "ashby"):
        return parts[0], parts[1]
    url = listing.get("url", "")
    for regex, platform in ((GREENHOUSE_EMBED_RE, "greenhouse"),
                            (GREENHOUSE_URL_RE, "greenhouse"),
                            (LEVER_URL_RE, "lever"),
                            (ASHBY_URL_RE, "ashby")):
        m = regex.search(url)
        if m:
            return platform, m.group(1)
    return None


def prettify_company(token: str) -> str:
    """A readable company name from a board token: "jane-street" -> "Jane Street".

    Only a fallback — a token with no separators ("goldmansachs") cannot be
    split reliably, so the name a repo listing gave the same board is preferred
    (Poller.board_names), and filters compare company names squashed anyway.
    """
    words = [w for w in re.split(r"[-_.\s]+", token or "") if w]
    return " ".join(w if w.isupper() else w[:1].upper() + w[1:] for w in words)


# ------------------------------------------------------------- direct ATS poll

def _ats_listing(platform: str, token: str, job_id, company: str, **fields) -> dict:
    base = {"id": f"ats:{platform}:{token}:{job_id}", "source": f"ats:{platform}",
            "company": company or prettify_company(token), "season": "",
            "sponsorship": ""}
    base.update(fields)
    base["job_type"] = filters.classify_job_type(base.get("title", ""))
    return base


def poll_greenhouse(token: str, company: str = "") -> list[dict]:
    resp = requests.get(
        f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
        headers=UA, timeout=TIMEOUT)
    resp.raise_for_status()
    return [_ats_listing(
        "greenhouse", token, job["id"], company or job.get("company_name", ""),
        title=job.get("title", ""), url=job.get("absolute_url", ""),
        location=(job.get("location") or {}).get("name", ""),
        posted_at=job.get("updated_at", ""))
        for job in resp.json().get("jobs", [])]


def poll_lever(token: str, company: str = "") -> list[dict]:
    resp = requests.get(
        f"https://api.lever.co/v0/postings/{token}?mode=json",
        headers=UA, timeout=TIMEOUT)
    resp.raise_for_status()
    return [_ats_listing(
        "lever", token, job.get("id", ""), company,
        title=job.get("text", ""),
        url=job.get("hostedUrl") or job.get("applyUrl", ""),
        location=(job.get("categories") or {}).get("location", ""),
        posted_at=str(job.get("createdAt", "")))
        for job in resp.json()]


def poll_ashby(token: str, company: str = "") -> list[dict]:
    resp = requests.get(
        f"https://api.ashbyhq.com/posting-api/job-board/{token}",
        headers=UA, timeout=TIMEOUT)
    resp.raise_for_status()
    return [_ats_listing(
        "ashby", token, job.get("id", ""), company,
        title=job.get("title", ""),
        url=job.get("jobUrl") or job.get("applyUrl") or "",
        location=job.get("location", ""), posted_at=job.get("publishedAt", ""))
        for job in resp.json().get("jobs", [])]


ATS_POLLERS = {"greenhouse": poll_greenhouse, "lever": poll_lever, "ashby": poll_ashby}


# ------------------------------------------------------------- re-filtering

def reclassify_existing(store: Store, cfg: config.AppConfig) -> dict:
    """Re-run the current filters over listings that haven't been acted on yet,
    moving them between 'queued' and 'filtered' as the rules now dictate. Leaves
    applying/applied/skipped/failed/needs_review untouched, and never re-queues
    a row filtered for a reason the filters cannot re-derive (the applied
    ledger, Simplify's degree list). Also backfills job_type on rows that
    predate it. Call after changing filter settings (or the profile's
    needs_sponsorship answer) so the queue reflects them without waiting for
    a new poll. A re-queued row takes its place by queue order (priority 0)."""
    moved_to_filtered, moved_to_queued = 0, 0
    profile = store.profile_all()
    for listing in store.listings_by_status("queued", "filtered"):
        if not listing.get("job_type"):
            # Rows from before job types existed: classify once, so the
            # queue can be filtered by type.
            job_type = filters.listing_job_type(listing)
            if job_type:
                store.set_job_type(listing["id"], job_type)
                listing["job_type"] = job_type
        if listing["status"] == "filtered" and \
                filters.is_sticky_reason(listing.get("status_reason")):
            continue
        ok, reason = filters.matches(listing, cfg, profile)
        want = "queued" if ok else "filtered"
        if want != listing["status"]:
            store.set_status(listing["id"], want, reason=reason)
            if ok:
                store.set_priority(listing["id"], 0)
            moved_to_filtered += want == "filtered"
            moved_to_queued += want == "queued"
        elif not ok and reason != listing.get("status_reason"):
            store.set_status(listing["id"], "filtered", reason=reason)
    return {"to_filtered": moved_to_filtered, "to_queued": moved_to_queued}



def reclassify_household(household, shared: config.AppConfig = None) -> dict:
    """reclassify_existing for every person, each against their own profile
    (so a sponsorship answer moves only that person's rows). {id: result}."""
    out = {}
    for person_id, cfg in household.configs(shared).items():
        store = household.require(person_id).store()
        try:
            out[person_id] = reclassify_existing(store, cfg)
        finally:
            store.close()
    return out


# --------------------------------------------------------------------- poller

class _Target:
    """One person's side of a discovery cycle: their database, the config
    their profile-dependent screens run with, their applied ledger and the
    counts for their summary. Everyone in a cycle sees the same listings."""

    def __init__(self, person_id: str, store: Store, cfg: config.AppConfig,
                 applied_ledger: ledger.Ledger, errors: list):
        self.person_id = person_id
        self.store = store
        self.cfg = cfg
        self.ledger = applied_ledger
        self.tally = _Tally(errors)
        # Read once per cycle rather than once per listing: a poll compares
        # tens of thousands of postings against them. The profile's
        # needs_sponsorship answer decides whether citizens-only postings are
        # filtered — for this person only.
        self.applied_urls: set = set()
        self.profile: dict = {}
        self.deduped: list = []

    def prepare(self):
        """Refresh what the cycle compares against, and tidy the queue."""
        # The durable record of what has already been dealt with, refreshed at
        # the top of every cycle so a job finished mid-poll is honored next time.
        self.applied_urls = self.ledger.urls()
        self.profile = self.store.profile_all()
        self.tally.already += self._drop_ledgered_from_queue()
        # Stored url_norm values from an older normalize_url would miss today's
        # duplicates; recompute once per normalization version and fold them.
        if self.store.refresh_url_norms():
            self.deduped = self.store.dedupe_listings()

    def already_applied(self, listing: dict) -> bool:
        return normalize_url(listing.get("url", "")) in self.applied_urls

    def _drop_ledgered_from_queue(self) -> int:
        """Filter queued rows the ledger says were already dealt with (e.g. the
        ledger was restored after the queue was rebuilt)."""
        moved = 0
        for listing in self.store.listings_by_status("queued"):
            if self.already_applied(listing):
                self.store.set_status(listing["id"], "filtered",
                                      reason="already applied (ledger)")
                moved += 1
        return moved

    def summary(self, started: float) -> dict:
        summary = self.tally.summary()
        summary.update(deduped=len(self.deduped), at=time.time(),
                       duration_secs=round(time.time() - started, 1),
                       counts=self.store.counts())
        return summary


class Poller:
    """Background discovery loop feeding the application queue.

    poll_once(store) runs a cycle for one database; poll_household(household)
    fetches every source once and files what it found into each person's
    database, filtered against that person's profile and ledger. Both are
    safe to call on their own — from a "Refresh now" button, with or without
    the loop running. Cycles never overlap: a call made while one is in
    progress waits for it and returns its result.

    The loop polls `household` when given one; otherwise, with the default
    store, the registry on disk decides (data/people.json with more than one
    person -> the household; without it, person 1's database as always).
    """

    def __init__(self, store_factory=Store, cfg: config.AppConfig = None,
                 on_update=None, applied_ledger=None, household=None):
        self.store_factory = store_factory
        self.cfg = cfg or config.AppConfig.load()
        self.on_update = on_update or (lambda summary: None)
        self.household = household
        self._stop = threading.Event()
        # Set to cut the wait between cycles short. On a five-hour cadence a
        # "refresh now" button is not a convenience — without it, adding a
        # source or widening a filter shows no effect until the afternoon.
        self._wake = threading.Event()
        self._cycle_lock = threading.Lock()
        self._thread = None
        self.last_poll_at = 0.0
        self.last_summary = None
        self.last_household = None     # {person id: summary}, household cycles
        self.ledger = (applied_ledger if applied_ledger is not None
                       else ledger.Ledger(config.ledger_path_for(self.cfg)))
        # (platform, token) -> the company name a repo listing gave that board,
        # so direct-poll listings read "Goldman Sachs", not "goldmansachs".
        self.board_names: dict = {}

    # ------------------------------------------------------------ the loop

    def start(self):
        self._thread = threading.Thread(target=self._run, name="ajap-poller",
                                        daemon=True)
        self._thread.start()

    def stop(self):
        # _stop before _wake, always: the loop clears _wake and then re-checks
        # _stop, so setting them in this order can never leave a stopped poller
        # asleep for the rest of the interval.
        self._stop.set()
        self._wake.set()

    def poll_now(self):
        """Run the next cycle immediately instead of waiting out the interval.
        Only wakes a running loop; without one, call poll_once() directly."""
        self._wake.set()

    def next_poll_at(self) -> float:
        """Epoch seconds when the next cycle is due; 0 before the first one."""
        if not self.last_poll_at:
            return 0.0
        return self.last_poll_at + float(self.cfg.poll_interval_secs)

    def _scheduled_household(self):
        """The household the loop polls, or None for the single store."""
        if self.household is not None:
            return self.household
        if self.store_factory is not Store:
            return None
        from . import people
        try:
            household = people.Household.load(shared=self.cfg)
        except (OSError, ValueError) as e:
            log.warning("could not read the people registry: %s", e)
            return None
        return household if len(household.people) > 1 else None

    def _run(self):
        store = None
        while not self._stop.is_set():
            try:
                household = self._scheduled_household()
                if household is not None:
                    summary = household_summary(self.poll_household(household))
                else:
                    store = store or self.store_factory()
                    summary = self.poll_once(store)
                self.on_update(summary)
            except Exception:
                log.exception("poll cycle failed")
            finally:
                # Set even when the cycle raised: the interval is "how often we
                # try", and a source that is down should not turn into a busy
                # loop against it.
                self.last_poll_at = time.time()
            self._wake.clear()
            if self._stop.is_set():
                break
            self._wake.wait(self.cfg.poll_interval_secs)

    # ------------------------------------------------------------- a cycle

    def _cancel_event(self, cancel):
        if cancel is not None:
            return cancel
        in_loop = threading.current_thread() is self._thread
        return self._stop if in_loop else threading.Event()

    def _exclusive(self, run, last):
        """run() unless a cycle is already going; then wait for it and return
        its result (last()), or run once it is done if it was the other kind."""
        if self._cycle_lock.acquire(blocking=False):
            try:
                return run()
            finally:
                self._cycle_lock.release()
        with self._cycle_lock:
            result = last()
            return result if result is not None else run()

    def poll_once(self, store: Store = None, cancel: threading.Event = None) -> dict:
        """Run one discovery cycle for one database and return its summary.

        `store` defaults to a fresh one from store_factory (sqlite connections
        are per-thread). `cancel` stops the direct board polling early; inside
        the background loop it defaults to stop().
        """
        cancel = self._cancel_event(cancel)

        def run():
            target = _Target("", store or self.store_factory(), self.cfg,
                             self.ledger, [])
            summary = self._cycle([target], cancel)[""]
            self.last_summary = summary
            self.last_poll_at = time.time()
            return summary
        return self._exclusive(run, lambda: self.last_summary)

    def poll_household(self, household, cancel: threading.Event = None) -> dict:
        """One discovery cycle for everyone: every source fetched once, then
        each posting filed into each person's database — filtered with that
        person's profile (a citizens-only posting is filtered only for whoever
        needs sponsorship) and kept out by that person's ledger. Returns
        {person id: summary}."""
        cancel = self._cancel_event(cancel)

        def run():
            targets = []
            errors: list = []
            try:
                for person_id, cfg in household.configs(self.cfg).items():
                    person = household.require(person_id)
                    targets.append(_Target(
                        person_id, person.store(), cfg,
                        ledger.Ledger(config.ledger_path_for(cfg)), errors))
                results = self._cycle(targets, cancel)
            finally:
                for target in targets:
                    target.store.close()
            self.last_household = results
            self.last_summary = results.get(household.primary.id)
            self.last_poll_at = time.time()
            return results
        return self._exclusive(run, lambda: self.last_household)

    def _fetchers(self) -> list:
        cfg = self.cfg
        wanted = set(cfg.job_types or [])
        fetchers = []
        if cfg.enable_simplify:
            fetchers.append(("simplify", fetch_simplify))
            if "new_grad" in wanted:
                fetchers.append(("simplify_newgrad", fetch_simplify_new_grad))
        if cfg.enable_zshah:
            fetchers.append(("zshah", fetch_zshah))
        for repo in cfg.github_repos or []:
            fetchers.append((f"github:{repo}",
                             lambda repo=repo: github_source.fetch(repo)))
        return fetchers

    def _cycle(self, targets: list, cancel: threading.Event) -> dict:
        """Fetch every source once and ingest it for every target.
        {person id: summary}; the first target leads the board schedule and
        the JobFinder matching."""
        cfg = self.cfg
        started = time.time()
        errors = targets[0].tally.errors
        for target in targets:
            target.prepare()

        for name, fetch in self._fetchers():
            try:
                listings = fetch()
            except Exception as e:
                errors.append(f"{name}: {e}")
                continue
            for listing in listings:
                board = discover_board(listing)
                if board and listing.get("company"):
                    self.board_names.setdefault(board, listing["company"])
                for target in targets:
                    ok = self._ingest(target, listing)
                    if board:
                        target.store.upsert_board(*board, matched=ok)

        if cfg.enable_ats_direct:
            self._poll_ats(targets, cancel)

        if getattr(cfg, "enable_jobfinder", False):
            try:
                found = jobfinder_source.fetch(cfg, targets[0].store,
                                               self._pollers())
                for listing in found:
                    for target in targets:
                        self._settle_resolved(target.store, listing, target.cfg)
                        self._ingest(target, listing)
            except Exception as e:
                errors.append(f"jobfinder: {e}")

        results = {t.person_id: t.summary(started) for t in targets}
        for person_id, summary in results.items():
            log.info("poll cycle%s: %s", f" ({person_id})" if person_id else "",
                     {k: v for k, v in summary.items() if k != "by_source"})
        return results

    def _ingest(self, target: _Target, listing: dict) -> bool:
        """Filter one listing for one person and insert it if unseen there.
        Returns the filter verdict."""
        store, tally = target.store, target.tally
        ok, reason = filters.matches(listing, target.cfg, target.profile)
        applied = ok and target.already_applied(listing)
        if applied:
            ok, reason = False, "already applied (ledger)"
        status = "queued" if ok else "filtered"
        if ok and listing.get("_unresolved"):
            if getattr(target.cfg, "walk_board_postings", True):
                status, reason = "queued", jobfinder_source.WALK_REASON
            else:
                status, reason = UNRESOLVED_STATUS, jobfinder_source.UNRESOLVED_REASON
        source = listing.get("source", "")
        tally.fetched[source] += 1
        if store.upsert_listing(listing, status, reason):
            tally.inserted(source, status, listing.get("job_type", ""))
            tally.already += applied
            if status == UNRESOLVED_STATUS:
                store.add_review_item(
                    listing["id"], jobfinder_source.UNRESOLVED_REASON,
                    context=listing.get("board_url", ""), kind="blocker")
        return ok

    @staticmethod
    def _settle_resolved(store: Store, listing: dict, cfg=None):
        """A JobFinder posting parked as "apply manually" that now resolves to
        a fillable link: the fillable listing takes over, so retire the park."""
        row = store.get_listing(listing["id"])
        if not row or row["status"] != UNRESOLVED_STATUS or \
                row["status_reason"] != jobfinder_source.UNRESOLVED_REASON:
            return
        store.clear_review_items(row["id"])
        if listing.get("_unresolved"):
            if not getattr(cfg, "walk_board_postings", True):
                return
            # Parked as "apply manually" before the walk could follow a
            # board's Apply: back in the queue, to be walked from its board.
            store.set_status(row["id"], "queued",
                             reason=jobfinder_source.WALK_REASON)
            return
        # Resolved: the fillable link takes the parked row's place. (The row
        # keeps its id, so inserting the resolved listing would be a no-op
        # and the job would silently never be applied to.)
        store.replace_listing(row["id"], listing["url"],
                              company=listing.get("company", ""),
                              title=listing.get("title", ""))

    def _pollers(self) -> dict:
        return {p: (lambda token, fn=fn, p=p: fn(
            token, self.board_names.get((p, token), "")))
            for p, fn in ATS_POLLERS.items()}

    def _poll_ats(self, targets: list, cancel: threading.Event):
        """Poll the first target's scheduled boards once; record the result
        and file the jobs for everyone."""
        cfg = self.cfg
        lead = targets[0]
        errors = lead.tally.errors
        boards = [b for b in lead.store.boards_to_poll(cfg.ats_board_cap)
                  if b["platform"] in ATS_POLLERS]
        pollers = self._pollers()

        def fetch(board):
            return board, pollers[board["platform"]](board["token"])

        def record(platform, token, ok):
            counts = []
            for target in targets:
                # Someone added after this board was found has no row for it.
                target.store.upsert_board(platform, token)
                counts.append(target.store.record_board_result(platform, token,
                                                               ok=ok))
            return counts[0]

        with ThreadPoolExecutor(max_workers=cfg.ats_workers) as pool:
            futures = {pool.submit(fetch, b): b for b in boards}
            for fut in as_completed(futures):
                if cancel.is_set():
                    break
                platform, token = futures[fut]["platform"], futures[fut]["token"]
                try:
                    _board, jobs = fut.result()
                except Exception as e:
                    failures = record(platform, token, ok=False)
                    errors.append(
                        f"{platform}:{token}: {str(e)[:100]}"
                        + (f" (failed {failures}x)" if failures > 1 else ""))
                    continue
                record(platform, token, ok=True)
                for target in targets:
                    matched = False
                    for listing in jobs:
                        matched |= self._ingest(target, listing)
                    if matched:
                        target.store.upsert_board(platform, token, matched=True)


def household_summary(results: dict) -> dict:
    """One summary for a household cycle, for callers that show one: the
    first person's (the queue is shared, so its counts read the same for
    everyone) with every person's under "by_person"."""
    if not results:
        return {}
    first = next(iter(results.values()))
    return dict(first, by_person=results)


class _Tally:
    """Counts for one person's summary of a cycle. `errors` may be shared:
    a source that fails, fails for everyone."""

    def __init__(self, errors: list = None):
        self.fetched = Counter()
        self.by_source = defaultdict(Counter)
        self.by_job_type = Counter()
        self.new = Counter()
        self.already = 0
        self.errors: list = errors if errors is not None else []

    def inserted(self, source: str, status: str, job_type: str):
        self.by_source[source][status] += 1
        self.new[status] += 1
        if status == "queued":
            self.by_job_type[job_type or "unknown"] += 1

    def summary(self) -> dict:
        by_source = {}
        for source in set(self.fetched) | set(self.by_source):
            new = self.by_source.get(source, Counter())
            by_source[source] = {
                "fetched": self.fetched[source], "queued": new["queued"],
                "filtered": new["filtered"], "review": new[UNRESOLVED_STATUS]}
        return {"new_queued": self.new["queued"],
                "new_filtered": self.new["filtered"],
                "new_review": self.new[UNRESOLVED_STATUS],
                "already_applied": self.already, "errors": self.errors,
                "by_source": by_source, "by_job_type": dict(self.by_job_type)}
