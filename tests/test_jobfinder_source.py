"""Tests for ajap.jobfinder_source — a throwaway JobFinder database per test."""
import sqlite3

import pytest

from ajap import jobfinder_source as jf
from ajap import sources
from ajap.config import AppConfig
from ajap.ledger import Ledger

LINKEDIN = "https://www.linkedin.com/jobs/view/{}"


@pytest.fixture
def jobfinder_db(tmp_path):
    path = tmp_path / "jobs.db"
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE jobs (
        id TEXT PRIMARY KEY, source TEXT, external_id TEXT, title TEXT,
        company TEXT, location TEXT, url TEXT, employment_type TEXT DEFAULT '',
        posted_at TEXT DEFAULT '', applied INTEGER DEFAULT 0,
        active INTEGER DEFAULT 1)""")
    rows = [
        ("a", "linkedin", "1", "Software Engineering Intern (Summer 2027)",
         "Robinhood", "NYC", LINKEDIN.format(1), 0, 1),
        ("b", "linkedin", "2", "Data Intern, Summer 2027 - US", "Acme",
         "Remote", LINKEDIN.format(2), 0, 1),
        ("c", "linkedin", "3", "Robotics Intern 2027", "Nowhere Inc",
         "Boston", LINKEDIN.format(3), 0, 1),
        ("d", "linkedin", "4", "Robotics Intern 2027", "Nowhere Inc",
         "Austin", LINKEDIN.format(4), 0, 1),        # same job, second city
        ("e", "linkedin", "5", "Old Intern", "X", "", LINKEDIN.format(5), 1, 1),
        ("f", "linkedin", "6", "Gone Intern", "X", "", LINKEDIN.format(6), 0, 0),
    ]
    conn.executemany("INSERT INTO jobs (id, source, external_id, title, company, "
                     "location, url, applied, active) VALUES (?,?,?,?,?,?,?,?,?)",
                     rows)
    conn.commit()
    conn.close()
    return str(path)


def _cfg(db_path, **kw):
    kw.setdefault("guess_ats_boards", False)
    return AppConfig(enable_jobfinder=True, jobfinder_db_path=db_path,
                     enable_simplify=False, enable_zshah=False,
                     enable_ats_direct=False, enable_autofill_bridge=False,
                     terms=["Summer 2027"], **kw)


def test_title_key_ignores_seasons_years_and_a_country_tail():
    assert jf.title_key("SWE Intern, Backend (Summer 2027) - US") == \
        jf.title_key("SWE Intern - Backend")
    assert jf.title_key("Data Intern '27") == "data intern"


def test_same_company_allows_a_board_token_suffix():
    assert jf.same_company("DoorDash", "doordashusa")
    assert jf.same_company("Goldman Sachs", "goldmansachs")
    assert not jf.same_company("IBM", "ibmx")      # too short to prefix-match
    assert not jf.same_company("Acme", "Zeta")
    assert not jf.same_company("", "Acme")


def test_reads_only_open_unapplied_rows_and_never_writes(jobfinder_db):
    rows = jf.read_rows(jobfinder_db)
    assert {r["id"] for r in rows} == {"a", "b", "c", "d"}
    with pytest.raises(sqlite3.OperationalError):
        conn = sqlite3.connect(f"file:{jobfinder_db}?mode=ro", uri=True)
        conn.execute("DELETE FROM jobs")


def test_a_missing_database_is_simply_empty(tmp_path):
    assert jf.fetch(_cfg(str(tmp_path / "nope.db"))) == []


def test_listing_shape(jobfinder_db):
    l = jf.to_listing(jf.read_rows(jobfinder_db)[0])
    assert l["id"] == "jobfinder:linkedin:1"
    assert l["source"] == "jobfinder"
    assert l["board_url"] == LINKEDIN.format(1)
    assert l["job_type"] == "internship"


def test_resolves_against_known_listings_and_live_boards(jobfinder_db, store):
    # Acme is known from a repo source; Robinhood only through its board.
    store.upsert_listing({"id": "simplify:9", "source": "simplify",
                          "company": "Acme", "title": "Data Intern",
                          "url": "https://jobs.lever.co/acme/9"}, "queued")
    store.upsert_board("greenhouse", "robinhood")
    polled = []

    def poll_greenhouse(token):
        polled.append(token)
        return [{"company": "Robinhood Markets", "url":
                 "https://boards.greenhouse.io/robinhood/jobs/77",
                 "title": "Software Engineering Intern"}]

    out = {l["id"]: l for l in jf.fetch(_cfg(jobfinder_db), store,
                                        {"greenhouse": poll_greenhouse})}
    assert out["jobfinder:linkedin:2"]["url"] == "https://jobs.lever.co/acme/9"
    assert out["jobfinder:linkedin:1"]["url"] == \
        "https://boards.greenhouse.io/robinhood/jobs/77"
    assert out["jobfinder:linkedin:1"]["board_url"] == LINKEDIN.format(1)
    assert polled == ["robinhood"]
    # unresolved, and the second city's copy is folded into the first
    assert out["jobfinder:linkedin:3"]["_unresolved"] is True
    assert "jobfinder:linkedin:4" not in out


def test_poll_inserts_unresolved_postings_for_manual_application(
        jobfinder_db, store, tmp_path):
    poller = sources.Poller(cfg=_cfg(jobfinder_db, walk_board_postings=False),
                            applied_ledger=Ledger(str(tmp_path / "l.json")))
    summary = poller.poll_once(store)
    parked = store.get_listing("jobfinder:linkedin:3")
    assert parked["status"] == "needs_review"
    assert parked["status_reason"] == jf.UNRESOLVED_REASON
    assert parked["board_url"] == LINKEDIN.format(3)
    assert store.review_items(parked["id"])[0]["kind"] == "blocker"
    assert summary["by_source"]["jobfinder"]["review"] == 3   # a, b, c
    # a second poll changes nothing
    again = poller.poll_once(store)
    assert again["new_review"] == 0 and again["new_queued"] == 0

    # once the job turns up on a fillable board, the manual park is retired
    store.upsert_listing({"id": "simplify:3", "source": "simplify",
                          "company": "Nowhere", "title": "Robotics Intern",
                          "url": "https://jobs.ashbyhq.com/nowhere/3"}, "queued")
    poller.poll_once(store)
    assert store.get_listing("jobfinder:linkedin:3")["status"] == "skipped"
    assert store.review_items("jobfinder:linkedin:3") == []
    # ...and the fillable link is what is queued in its place.
    assert store.get_listing("simplify:3")["status"] == "queued"


def test_unresolved_board_postings_are_queued_to_be_walked(
        jobfinder_db, store, tmp_path):
    """No known ATS link is no longer "apply manually": the walk opens the
    board posting and follows its Apply to the employer's form."""
    poller = sources.Poller(cfg=_cfg(jobfinder_db),
                            applied_ledger=Ledger(str(tmp_path / "l.json")))
    poller.poll_once(store)
    row = store.get_listing("jobfinder:linkedin:3")
    assert row["status"] == "queued"
    assert row["status_reason"] == jf.WALK_REASON
    assert row["url"] == LINKEDIN.format(3)
    assert store.review_items(row["id"]) == []


def test_postings_parked_before_are_requeued_for_the_walk(
        jobfinder_db, store, tmp_path):
    ledger = Ledger(str(tmp_path / "l.json"))
    sources.Poller(cfg=_cfg(jobfinder_db, walk_board_postings=False),
                   applied_ledger=ledger).poll_once(store)
    assert store.get_listing("jobfinder:linkedin:3")["status"] == "needs_review"
    sources.Poller(cfg=_cfg(jobfinder_db), applied_ledger=ledger).poll_once(store)
    row = store.get_listing("jobfinder:linkedin:3")
    assert row["status"] == "queued" and row["status_reason"] == jf.WALK_REASON
    assert store.review_items(row["id"]) == []


def test_guess_tokens():
    assert jf.guess_tokens("TicketNest") == ["ticketnest"]
    assert jf.guess_tokens("Park Place Technologies")[:3] == [
        "parkplacetechnologies", "parkplace", "park-place"]
    assert jf.guess_tokens("") == []


def test_guessed_board_resolves_a_posting_no_link_pointed_to(store):
    polled = []

    def greenhouse(token):
        polled.append(token)
        if token != "ticketnest":
            raise RuntimeError("404")
        return [{"company": "TicketNest", "title": "Software Engineer - Internship",
                 "url": "https://job-boards.greenhouse.io/ticketnest/jobs/7100314"}]

    resolver = jf.Resolver([], {}, {"greenhouse": greenhouse})
    listing = {"company": "TicketNest", "title": "Software Engineer - Internship"}
    assert resolver.resolve(listing) == \
        "https://job-boards.greenhouse.io/ticketnest/jobs/7100314"
    assert polled == ["ticketnest"]
    # a reworded title still finds it; the board is not polled again
    assert resolver.resolve({"company": "TicketNest",
                             "title": "Software Engineer Internship"}).endswith("7100314")
    assert polled == ["ticketnest"]


def test_web_resolve_runs_once_per_posting_within_a_budget(store):
    cfg = AppConfig()
    calls = []
    from ajap import webresolve

    def find(listing, model=""):
        calls.append(listing["id"])
        return "https://birchtech.wd5.myworkdayjobs.com/BirchTech/job/R7031"

    real = webresolve.find
    webresolve.find = find
    try:
        budget = [1]
        a = {"id": "jobfinder:linkedin:1", "company": "Birch Technology", "title": "Intern"}
        b = {"id": "jobfinder:linkedin:2", "company": "Birch Technology", "title": "Intern"}
        assert jf.web_resolve(cfg, store, a, budget).endswith("R7031")
        assert jf.web_resolve(cfg, store, b, budget) == ""        # out of budget
        assert jf.web_resolve(cfg, store, a, [5]).endswith("R7031")   # cached
        assert calls == ["jobfinder:linkedin:1"]
    finally:
        webresolve.find = real
