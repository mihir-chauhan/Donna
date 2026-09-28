"""The applied-jobs ledger in asset/, and the re-queue it prevents.

The queue's own dedupe already stops a posting being inserted twice, but the
queue is disposable — `data/` is gitignored and gets deleted. This file is the
durable half, so what it has to guarantee is: normalized keying (one entry per
posting, whichever source found it), survival of a bad write, and an actual
effect on discovery.
"""
import json

from ajap import sources
from ajap.config import AppConfig
from ajap.ledger import Ledger


def _listing(url="https://boards.greenhouse.io/acme/jobs/7", **kw):
    base = {"id": "s1", "company": "Acme", "title": "SWE Intern", "url": url,
            "source": "simplify"}
    base.update(kw)
    return base


def _ledger(tmp_path):
    return Ledger(path=str(tmp_path / "asset" / "applied.json"))


# --------------------------------------------------------------- round trip

def test_a_recorded_job_is_remembered(tmp_path):
    led = _ledger(tmp_path)
    assert led.has(_listing()["url"]) is False
    assert led.record(_listing()) is True
    assert led.has(_listing()["url"]) is True


def test_the_file_is_readable_json_with_the_useful_fields(tmp_path):
    led = _ledger(tmp_path)
    led.record(_listing(), submitted=True)
    data = json.loads(open(led.path).read())
    entry = data["applied"][0]
    assert data["count"] == 1
    assert entry["company"] == "Acme"
    assert entry["title"] == "SWE Intern"
    assert entry["submitted"] is True
    assert entry["url_norm"]


def test_the_same_posting_from_two_sources_is_one_entry(tmp_path):
    """The whole point of keying on the normalized URL: Simplify's link and a
    direct Greenhouse link are the same job."""
    led = _ledger(tmp_path)
    led.record(_listing(url="https://boards.greenhouse.io/acme/jobs/7"))
    led.record(_listing(url="https://job-boards.greenhouse.io/acme/jobs/7?utm_source=x",
                        source="ats:greenhouse", id="g1"))
    assert len(led.entries()) == 1


def test_a_skip_is_recorded_but_stays_distinguishable(tmp_path):
    led = _ledger(tmp_path)
    led.record(_listing(), submitted=False, note="not interested")
    entry = led.entries()[0]
    assert entry["submitted"] is False
    assert entry["note"] == "not interested"
    assert led.has(_listing()["url"]) is True   # still never offered again


def test_first_seen_time_survives_an_update(tmp_path):
    led = _ledger(tmp_path)
    led.record(_listing(), submitted=False)
    first = led.entries()[0]["at"]
    led.record(_listing(), submitted=True)
    assert led.entries()[0]["at"] == first
    assert led.entries()[0]["submitted"] is True


def test_a_listing_with_no_url_is_not_recorded(tmp_path):
    assert _ledger(tmp_path).record(_listing(url="")) is False


# ------------------------------------------------------------- robustness

def test_a_missing_file_reads_as_empty(tmp_path):
    assert _ledger(tmp_path).load() == {}


def test_a_corrupt_file_degrades_instead_of_crashing(tmp_path):
    """A bad ledger must not stop a run — it degrades to no protection, which is
    where things stood before the file existed."""
    led = _ledger(tmp_path)
    led.record(_listing())
    with open(led.path, "w") as fh:
        fh.write("{ this is not json")
    assert led.load() == {}
    assert led.record(_listing()) is True     # and it heals on the next write


def test_no_temp_file_is_left_behind(tmp_path):
    led = _ledger(tmp_path)
    led.record(_listing())
    import os
    assert not os.path.exists(led.path + ".tmp")


def test_import_backfills_from_an_existing_queue(store, tmp_path):
    store.upsert_listing(_listing(url="https://x.com/1", id="a"), "applied")
    store.upsert_listing(_listing(url="https://x.com/2", id="b"), "prepared")
    store.upsert_listing(_listing(url="https://x.com/3", id="c"), "queued")

    led = _ledger(tmp_path)
    assert led.import_from_store(store) == 2
    assert led.has("https://x.com/1") and led.has("https://x.com/2")
    assert led.has("https://x.com/3") is False
    assert led.import_from_store(store) == 0      # idempotent


# ------------------------------------------------------- effect on discovery

def _poll_cfg():
    """Only the (patched) Simplify source: nothing reaches the network or the
    real JobFinder database."""
    return AppConfig(enable_zshah=False, enable_ats_direct=False,
                     enable_jobfinder=False, job_types=["internship"],
                     enable_autofill_bridge=False)


def test_discovery_does_not_requeue_an_applied_posting(monkeypatch, store,
                                                       tmp_path):
    led = _ledger(tmp_path)
    led.record(_listing(url="https://x.com/applied"))

    listings = [_listing(url="https://x.com/applied", id="old"),
                _listing(url="https://x.com/fresh", id="new")]
    monkeypatch.setattr(sources, "fetch_simplify", lambda: listings)
    monkeypatch.setattr(sources, "fetch_zshah", lambda: [])
    monkeypatch.setattr(sources.filters, "matches", lambda l, c, p=None: (True, ""))

    cfg = _poll_cfg()
    summary = sources.Poller(cfg=cfg, applied_ledger=led).poll_once(store)

    assert summary["already_applied"] == 1
    assert summary["new_queued"] == 1
    queued = [r["id"] for r in store.queued_in_order()]
    assert queued == ["new"]


def test_an_empty_ledger_blocks_nothing(monkeypatch, store, tmp_path):
    monkeypatch.setattr(sources, "fetch_simplify",
                        lambda: [_listing(url="https://x.com/1", id="a")])
    monkeypatch.setattr(sources, "fetch_zshah", lambda: [])
    monkeypatch.setattr(sources.filters, "matches", lambda l, c, p=None: (True, ""))

    cfg = _poll_cfg()
    summary = sources.Poller(cfg=cfg,
                             applied_ledger=_ledger(tmp_path)).poll_once(store)
    assert summary["already_applied"] == 0
    assert summary["new_queued"] == 1


def test_old_entries_are_rekeyed_by_the_current_normalization(tmp_path):
    """An entry written under an older normalize_url must still match."""
    led = _ledger(tmp_path)
    (tmp_path / "asset").mkdir()
    (tmp_path / "asset" / "applied.json").write_text(json.dumps({"applied": [{
        "url_norm": "https://jobs.lever.co/Acme/1/apply",   # the old key
        "url": "https://jobs.lever.co/Acme/1/apply", "company": "Acme"}]}))
    assert led.has("https://jobs.lever.co/acme/1")


def test_already_applied_counts_only_new_postings(monkeypatch, store, tmp_path):
    """A posting the queue already holds is not re-counted every cycle."""
    led = _ledger(tmp_path)
    led.record(_listing(url="https://x.com/applied"))
    monkeypatch.setattr(sources, "fetch_simplify",
                        lambda: [_listing(url="https://x.com/applied", id="old")])
    monkeypatch.setattr(sources.filters, "matches", lambda l, c, p=None: (True, ""))
    poller = sources.Poller(cfg=_poll_cfg(), applied_ledger=led)
    assert poller.poll_once(store)["already_applied"] == 1
    assert poller.poll_once(store)["already_applied"] == 0


def test_a_queued_row_the_ledger_knows_is_taken_out(monkeypatch, store, tmp_path):
    store.upsert_listing(_listing(url="https://x.com/done", id="q"), "queued")
    led = _ledger(tmp_path)
    led.record(_listing(url="https://x.com/done"))
    monkeypatch.setattr(sources, "fetch_simplify", lambda: [])
    summary = sources.Poller(cfg=_poll_cfg(), applied_ledger=led).poll_once(store)
    assert summary["already_applied"] == 1
    assert store.get_listing("q")["status"] == "filtered"
