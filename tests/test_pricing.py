"""Cost accounting: what one application actually cost.

The cached-token rates are the point — billing reads at the full input rate
would overstate a cached run several times over and make the caching work look
like it did nothing.
"""
import datetime

from ajap import pricing


def test_cache_reads_are_a_tenth_of_input():
    usage = {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0}
    full = pricing.cost_usd("claude-opus-5", usage)
    cached = pricing.cost_usd("claude-opus-5", {"input": 0, "output": 0,
                                                "cache_read": 1_000_000,
                                                "cache_write": 0})
    assert full == 5.0
    assert cached == 0.5


def test_cache_writes_carry_a_premium():
    assert pricing.cost_usd("claude-opus-5", {"cache_write": 1_000_000}) == 6.25


def test_intro_pricing_applies_then_expires():
    usage = {"input": 1_000_000}
    during = pricing.cost_usd("claude-sonnet-5", usage,
                              when=datetime.date(2026, 8, 10))
    after = pricing.cost_usd("claude-sonnet-5", usage,
                             when=datetime.date(2026, 9, 1))
    assert during == 2.0, "intro rate while it runs"
    assert after == 3.0, "list rate once it ends"


def test_unknown_model_reports_nothing_rather_than_a_wrong_number():
    assert pricing.cost_usd("some-future-model", {"input": 1000}) is None
    assert pricing.fmt(None) == ""


def test_small_costs_stay_visible():
    assert pricing.fmt(0.004) == "<$0.01"
    assert pricing.fmt(0.42) == "$0.42"


def test_realistic_application_lands_in_the_expected_range():
    """~30 turns of a cached form fill on the configured default."""
    usage = {"input": 2_000, "cache_read": 880_000, "cache_write": 73_000,
             "output": 7_500}
    cost = pricing.cost_usd("claude-sonnet-5", usage,
                            when=datetime.date(2026, 8, 10))
    assert 0.20 < cost < 0.80, cost


# ------------------------------------------------------------ persistence

def test_cost_is_recorded_on_the_listing(store):
    store.upsert_listing({"id": "C1", "url": "http://x/1", "company": "C",
                          "title": "T"}, status="queued")
    store.set_status("C1", "applied", reason="submitted", cost_usd=0.41)
    row = store.conn.execute(
        "SELECT status, cost_usd FROM listings WHERE id='C1'").fetchone()
    assert row["status"] == "applied"
    assert abs(row["cost_usd"] - 0.41) < 1e-9


def test_cost_accumulates_across_a_park_and_resume(store):
    """A parked job finished on a second pass should show the total."""
    store.upsert_listing({"id": "C2", "url": "http://x/2", "company": "C",
                          "title": "T"}, status="queued")
    store.set_status("C2", "needs_review", cost_usd=0.30)
    store.set_status("C2", "applied", cost_usd=0.12)
    row = store.conn.execute(
        "SELECT cost_usd FROM listings WHERE id='C2'").fetchone()
    assert abs(row["cost_usd"] - 0.42) < 1e-9


def test_status_updates_without_a_cost_leave_it_alone(store):
    store.upsert_listing({"id": "C3", "url": "http://x/3", "company": "C",
                          "title": "T"}, status="queued")
    store.set_status("C3", "applied", cost_usd=0.25)
    store.set_status("C3", "skipped")
    row = store.conn.execute(
        "SELECT cost_usd FROM listings WHERE id='C3'").fetchone()
    assert abs(row["cost_usd"] - 0.25) < 1e-9
