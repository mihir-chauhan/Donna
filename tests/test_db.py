"""Tests for ajap.db — normalization, Store CRUD, Q&A memory, credentials, boards."""
import pytest

from ajap.db import normalize_question, normalize_url


def _listing(id="src:1", url="https://example.com/jobs/1", **kw):
    base = {"id": id, "source": "src", "company": "Acme",
            "title": "SWE Intern", "url": url}
    base.update(kw)
    return base


# ---------------------------------------------------------------- normalize_url

def test_normalize_url_strips_www_tracking_and_trailing_slash():
    assert (normalize_url("https://www.example.com/jobs/123/?utm_source=x&utm_campaign=y")
            == "https://example.com/jobs/123")


def test_normalize_url_keeps_meaningful_params():
    assert (normalize_url("https://example.com/a?id=42&utm_medium=email")
            == "https://example.com/a?id=42")


def test_normalize_url_unifies_greenhouse_hosts():
    a = normalize_url("https://job-boards.greenhouse.io/acme/jobs/1")
    b = normalize_url("http://boards.greenhouse.io/acme/jobs/1/")
    assert a == b == "https://boards.greenhouse.io/jobs/1"


@pytest.mark.parametrize("a,b", [
    # Simplify's embedded Ashby form vs the board's own link, token case differs
    ("https://jobs.ashbyhq.com/Chatterly/1a2b3c4d/application?embed=true",
     "https://jobs.ashbyhq.com/chatterly/1a2b3c4d"),
    # Lever's /apply page vs the posting
    ("https://jobs.lever.co/ShiftWorks/5e6f7a8b/apply",
     "https://jobs.lever.co/shiftworks/5e6f7a8b"),
    # a company-domain gh_jid link vs the Greenhouse board link
    ("https://careers.withwaymo.com/jobs?gh_jid=8224900",
     "https://job-boards.greenhouse.io/waymo/jobs/8224900"),
    ("https://boards.greenhouse.io/figma/jobs/6143238004?gh_jid=6143238004",
     "https://boards.greenhouse.io/figma/jobs/6143238004"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=55",
     "https://boards.greenhouse.io/acme/jobs/55"),
    # Workday's locale segment
    ("https://hartwell.wd12.myworkdayjobs.com/en-US/external_careers/job/X_R-1",
     "https://hartwell.wd12.myworkdayjobs.com/external_careers/job/X_R-1"),
    # parameter order and tracking noise
    ("https://x.com/job?b=2&a=1&utm_source=gh&lang=en-us",
     "https://x.com/job?a=1&b=2"),
])
def test_normalize_url_folds_the_same_posting(a, b):
    assert normalize_url(a) == normalize_url(b)


def test_normalize_url_keeps_different_postings_apart():
    assert normalize_url("https://jobs.lever.co/acme/1") != \
        normalize_url("https://jobs.lever.co/acme/2")
    assert normalize_url("https://x.com/jobs?gh_jid=1") != \
        normalize_url("https://x.com/jobs?gh_jid=2")


def test_normalize_url_empty():
    assert normalize_url("") == ""


def test_normalize_question():
    assert normalize_question("  What's your   GPA?? ") == "what s your gpa"
    assert normalize_question("Hello, World!") == "hello world"


# --------------------------------------------------------------------- listings

def test_upsert_listing_dedupes_by_id(store):
    assert store.upsert_listing(_listing(), "queued") is True
    assert store.upsert_listing(_listing(), "queued") is False
    assert store.counts() == {"queued": 1}


def test_upsert_listing_dedupes_by_url_norm(store):
    assert store.upsert_listing(
        _listing(id="a:1", url="https://www.acme.com/j/1/"), "queued") is True
    # different id, same posting after URL normalization
    assert store.upsert_listing(
        _listing(id="b:2", url="http://acme.com/j/1?utm_source=li"), "queued") is False
    assert store.counts() == {"queued": 1}


def test_set_status_by_status_and_counts(store):
    store.upsert_listing(_listing(id="s:1", url="https://x.com/1"), "queued")
    store.upsert_listing(_listing(id="s:2", url="https://x.com/2"), "queued")
    store.set_status("s:1", "applied", reason="submitted", notes="conf #42")

    assert store.counts() == {"queued": 1, "applied": 1}

    applied = store.listings_by_status("applied")
    assert len(applied) == 1
    assert applied[0]["id"] == "s:1"
    assert applied[0]["status_reason"] == "submitted"
    assert applied[0]["notes"] == "conf #42"
    assert applied[0]["applied_at"] is not None

    both = store.listings_by_status("applied", "queued")
    assert {r["id"] for r in both} == {"s:1", "s:2"}


# ------------------------------------------------------------------ Q&A memory

def test_qa_exact_hit(store):
    store.qa_save("What is your GPA?", "3.9")
    assert store.qa_lookup("what is your gpa") == "3.9"


def test_qa_fuzzy_hit_default_threshold(store):
    store.qa_save("what is your gpa", "3.9")
    # "what s your gpa" vs "what is your gpa" -> ratio ~0.97 >= 0.90 default
    assert store.qa_lookup("what's your gpa?") == "3.9"


def test_qa_miss_returns_none(store):
    store.qa_save("what is your gpa", "3.9")
    assert store.qa_lookup("do you require visa sponsorship") is None


def test_qa_all_and_delete(store):
    store.qa_save("q one", "a1")
    store.qa_save("q two", "a2")
    rows = store.qa_all()
    assert {(r["question"], r["answer"]) for r in rows} == {
        ("q one", "a1"), ("q two", "a2")}

    store.qa_delete("Q One!")  # normalizes to the same key
    rows = store.qa_all()
    assert [(r["question"], r["answer"]) for r in rows] == [("q two", "a2")]


def test_qa_save_updates_existing(store):
    store.qa_save("what is your gpa", "3.5")
    store.qa_save("What is your GPA?", "3.9")  # same normalized key
    assert store.qa_lookup("what is your gpa") == "3.9"
    assert len(store.qa_all()) == 1


# ----------------------------------------------------------------- credentials

def test_credentials_stable_and_strong(store):
    c1 = store.get_or_create_credentials("Jobs.Acme.com", "me@example.com")
    c2 = store.get_or_create_credentials("jobs.acme.com", "me@example.com")
    assert c1["password"] == c2["password"]
    assert c1["site"] == c2["site"] == "jobs.acme.com"
    assert c1["email"] == "me@example.com"

    pw = c1["password"]
    assert len(pw) >= 12
    assert any(ch.isupper() for ch in pw)
    assert any(ch.islower() for ch in pw)
    assert any(ch.isdigit() for ch in pw)

    c3 = store.get_or_create_credentials("jobs.other.com", "me@example.com")
    assert c3["password"] != pw


# ---------------------------------------------------------------------- boards

def test_boards_upsert_and_poll_least_recently_polled_first(store):
    store.upsert_board("lever", "zeta", matched=False)
    store.upsert_board("greenhouse", "acme", matched=True)

    boards = store.boards_to_poll(10)
    assert boards[0] == {"platform": "greenhouse", "token": "acme"}
    assert {(b["platform"], b["token"]) for b in boards} == {
        ("greenhouse", "acme"), ("lever", "zeta")}

    # among never-matched boards, least-recently-polled first
    store.upsert_board("ashby", "ramp", matched=False)
    store.mark_board_polled("lever", "zeta")
    boards = store.boards_to_poll(10)
    unmatched = [b for b in boards if b["platform"] != "greenhouse"]
    assert unmatched[0]["platform"] == "ashby"
    assert unmatched[1]["platform"] == "lever"

    # cap respected
    assert len(store.boards_to_poll(1)) == 1


def test_boards_to_poll_does_not_starve_the_tail(store):
    """Ordering by productivity alone polled the same boards every cycle."""
    for i in range(6):
        store.upsert_board("greenhouse", f"hot{i}", matched=True)
    for i in range(6):
        store.upsert_board("lever", f"cold{i}", matched=False)
    seen = set()
    for _ in range(4):
        batch = store.boards_to_poll(4)
        assert len(batch) == 4
        # half the slots are reserved for boards that have produced matches
        assert sum(b["platform"] == "greenhouse" for b in batch) >= 2
        for b in batch:
            seen.add(b["token"])
            store.record_board_result(b["platform"], b["token"], ok=True)
    assert seen == {f"hot{i}" for i in range(6)} | {f"cold{i}" for i in range(6)}


def test_a_board_that_keeps_failing_is_benched(store):
    from ajap import db
    store.upsert_board("greenhouse", "gone", matched=False)
    store.upsert_board("greenhouse", "fine", matched=False)
    for n in range(1, db.BOARD_MAX_FAILURES + 1):
        assert store.record_board_result("greenhouse", "gone", ok=False) == n
    tokens = [b["token"] for b in store.boards_to_poll(10)]
    assert tokens == ["fine"]
    # a week on it gets one more try, and a success clears the count
    store.conn.execute("UPDATE boards SET last_polled=0 WHERE token='gone'")
    assert "gone" in [b["token"] for b in store.boards_to_poll(10)]
    assert store.record_board_result("greenhouse", "gone", ok=True) == 0


def test_refresh_url_norms_recomputes_once_and_exposes_duplicates(store):
    store.upsert_listing(_listing("a", "https://jobs.lever.co/acme/1"), "queued")
    store.conn.execute(
        "INSERT INTO listings (id, source, url, url_norm, status, discovered_at) "
        "VALUES ('b', 'simplify', 'https://jobs.lever.co/Acme/1/apply', "
        "'stale-norm', 'queued', 9e12)")
    store.conn.execute("DELETE FROM meta WHERE key='url_norm_version'")
    assert store.refresh_url_norms() == 1
    assert store.refresh_url_norms() == 0          # once per version
    assert [r["id"] for r in store.dedupe_listings()] == ["b"]


def test_load_env_precedence(tmp_path, monkeypatch):
    from ajap import config
    p = tmp_path / ".env"
    p.write_text('export ANTHROPIC_API_KEY="sk-ant-x"\n# c\nBAR=baz\n')
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("BAR", "real")
    config.load_env(str(p))
    import os
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-x"  # filled from .env
    assert os.environ["BAR"] == "real"                    # real env not overwritten


# ------------------------------------------------------------ profile writing

def test_profile_set_many_writes_every_field(store):
    store.profile_set_many({"full_name": "Ada", "email": "ada@example.com"})
    assert store.profile_all() == {"full_name": "Ada",
                                   "email": "ada@example.com"}


def test_profile_set_many_overwrites_and_leaves_the_rest(store):
    store.profile_set("full_name", "Ada")
    store.profile_set("phone", "555-0100")
    store.profile_set_many({"full_name": "Ada Lovelace"})
    assert store.profile_all() == {"full_name": "Ada Lovelace",
                                   "phone": "555-0100"}


def test_profile_set_many_on_nothing_is_a_no_op(store):
    store.profile_set("full_name", "Ada")
    assert store.profile_set_many({}) == 0
    assert store.profile_all() == {"full_name": "Ada"}


def test_profile_delete_removes_one_field(store):
    store.profile_set_many({"full_name": "Ada", "nickname": "A"})
    store.profile_delete("nickname")
    assert store.profile_all() == {"full_name": "Ada"}


def test_deleting_a_field_that_is_not_there_is_harmless(store):
    store.profile_delete("nothing_like_this")
    assert store.profile_all() == {}


def test_a_saved_profile_is_visible_to_another_connection(store, tmp_path):
    """The worker thread opens its own Store; that is what must see the save."""
    from ajap.db import Store

    store.profile_set_many({"full_name": "Ada"})
    other = Store(db_path=store.db_path)
    try:
        assert other.profile_all()["full_name"] == "Ada"
    finally:
        other.close()


def test_the_database_is_in_wal_mode(store):
    """Readers (the window) must not block behind writers (the poller)."""
    mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
