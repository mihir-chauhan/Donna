"""Two people on one Mac, working at once: shared discovery and queue edits,
and one independent worker stack per person (crew.Crew).

The promises under test: a discovery cycle fetches each source once and files
every posting for both people, skipping per person only what is about that
person (sponsorship, their ledger); a queue edit lands in both databases under
the same ids and in the same order; two workers run truly in parallel, each on
its own bridge, database, browser app and ledger, and nothing one writes ever
reaches the other. Without data/people.json nothing changes.
"""
import json
import threading
import time

import pytest

from ajap import (bridge as bridge_mod, browser, config, controller as
                  controller_mod, crew as crew_mod, notify, people, queueops,
                  sources)
from ajap.config import AppConfig

from .pipeline_fakes import ScriptBridge, URL, form, posting


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fresh data folder, asset folder and repo extension for one test."""
    data, asset, ext = tmp_path / "data", tmp_path / "asset", tmp_path / "ext"
    for d in (data, asset, ext):
        d.mkdir()
    (ext / "manifest.json").write_text(json.dumps({"version": "1.0.0"}))
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "DB_PATH", str(data / "ajap.db"))
    monkeypatch.setattr(config, "DOCS_DIR", str(data / "docs"))
    monkeypatch.setattr(config, "CONFIG_PATH", str(data / "config.json"))
    monkeypatch.setattr(config, "EXTENSION_DIR", str(ext))
    monkeypatch.setattr(browser, "EXTENSION_DIR", str(ext))
    monkeypatch.setattr(bridge_mod, "EXTENSION_DIR", str(ext))
    monkeypatch.setattr(bridge_mod, "PORT_FILE", str(ext / "bridge_port.json"))
    monkeypatch.setenv("AJAP_ASSET_DIR", str(asset))
    return tmp_path


POLL = dict(enable_zshah=False, enable_ats_direct=False, enable_jobfinder=False,
            enable_autofill_bridge=False, terms=["Summer 2027"],
            job_types=["internship"], skip_workday=True)


def _household(**shared):
    """Person 1 ("me") and Alex, with `shared` as config.json."""
    AppConfig(**dict(POLL, **shared)).save()
    household = people.Household.load()
    household.add("Alex")
    return people.Household.load()


def _listing(lid, url=None, **kw):
    base = {"id": lid, "source": "simplify", "company": "Acme",
            "title": "Software Engineering Intern", "season": "Summer 2027",
            "job_type": "internship",
            "url": url or f"https://jobs.lever.co/acme/{lid}"}
    base.update(kw)
    return base


def _status(household, person_id, listing_id):
    store = household.require(person_id).store()
    try:
        row = store.get_listing(listing_id)
        return row and (row["status"], row["status_reason"])
    finally:
        store.close()


def _queue(household, person_id):
    store = household.require(person_id).store()
    try:
        return [r["id"] for r in store.queued_in_order(order="found")]
    finally:
        store.close()


def _with_store(household, person_id, fn):
    store = household.require(person_id).store()
    try:
        return fn(store)
    finally:
        store.close()


# --------------------------------------------------------------- discovery


def test_a_household_cycle_fetches_once_and_files_for_everyone(home,
                                                               monkeypatch):
    household = _household()
    _with_store(household, "me",
                lambda s: s.profile_set("needs_sponsorship", "Yes"))
    _with_store(household, "alex",
                lambda s: s.profile_set("needs_sponsorship", "No"))
    # Alex already applied to "done" (their ledger only).
    from ajap.ledger import Ledger
    Ledger(household.require("alex").ledger_path).record(
        _listing("done"), submitted=True)
    fetched = []

    def fetch():
        fetched.append(1)
        return [_listing("ok"),
                _listing("cit", sponsorship="U.S. Citizenship is Required"),
                _listing("done"),
                _listing("wd", url="https://acme.wd5.myworkdayjobs.com/x/job/1")]

    monkeypatch.setattr(sources, "fetch_simplify", fetch)
    results = sources.Poller(cfg=household.shared_config()).poll_household(
        household)

    assert fetched == [1], "each source is fetched once per cycle"
    assert set(results) == {"me", "alex"}
    for pid in ("me", "alex"):
        assert _status(household, pid, "ok")[0] == "queued"
        # Workday is filtered for everyone.
        assert _status(household, pid, "wd") == ("filtered",
                                                 "Workday not supported yet")
    # Citizenship: filtered only for the person who needs sponsorship.
    assert _status(household, "me", "cit") == ("filtered",
                                               "requires U.S. citizenship")
    assert _status(household, "alex", "cit")[0] == "queued"
    # The ledger is per person.
    assert _status(household, "me", "done")[0] == "queued"
    assert _status(household, "alex", "done") == ("filtered",
                                                  "already applied (ledger)")
    assert results["me"]["new_queued"] == 2 and results["alex"]["new_queued"] == 2
    assert results["alex"]["already_applied"] == 1


def test_reclassify_moves_only_the_person_whose_profile_changed(home,
                                                                monkeypatch):
    household = _household()
    monkeypatch.setattr(sources, "fetch_simplify", lambda: [
        _listing("cit", title="Software Intern (Secret clearance)")])
    sources.Poller(cfg=household.shared_config()).poll_household(household)
    assert _status(household, "alex", "cit")[0] == "queued"

    _with_store(household, "alex",
                lambda s: s.profile_set("needs_sponsorship", "Yes"))
    moved = sources.reclassify_household(household)
    assert moved["alex"]["to_filtered"] == 1 and moved["me"]["to_filtered"] == 0
    assert _status(household, "alex", "cit")[0] == "filtered"
    assert _status(household, "me", "cit")[0] == "queued"


def test_the_scheduled_loop_polls_the_household_only_when_there_is_one(home):
    AppConfig(**POLL).save()
    poller = sources.Poller(cfg=AppConfig.load())
    assert poller._scheduled_household() is None     # no people.json
    household = _household()
    assert poller._scheduled_household().ids == household.ids


def test_the_scheduled_loop_reports_a_household_cycle(home, monkeypatch):
    household = _household()
    monkeypatch.setattr(sources, "fetch_simplify", lambda: [_listing("ok")])
    got = threading.Event()
    summaries = []
    poller = sources.Poller(cfg=household.shared_config(),
                            household=household,
                            on_update=lambda s: (summaries.append(s), got.set()))
    poller.start()
    assert got.wait(5)
    poller.stop()
    assert set(summaries[0]["by_person"]) == {"me", "alex"}
    assert summaries[0]["new_queued"] == 1
    assert _status(household, "alex", "ok")[0] == "queued"


def test_a_single_person_household_cycle_is_the_old_cycle(home, monkeypatch):
    AppConfig(**POLL).save()
    household = people.Household.load()
    assert not household.explicit
    monkeypatch.setattr(sources, "fetch_simplify", lambda: [_listing("ok")])
    results = sources.Poller(cfg=AppConfig.load()).poll_household(household)
    assert list(results) == ["me"]
    from ajap.db import Store
    store = Store()             # person 1's database, where it always was
    assert store.get_listing("ok")["status"] == "queued"
    store.close()


# -------------------------------------------------------------- queue edits


def test_added_links_get_the_same_id_and_place_for_everyone(home):
    household = _household()
    # Person 1 already knows one posting under its discovery id.
    _with_store(household, "me", lambda s: s.upsert_listing(
        _listing("simplify:1", url="https://jobs.lever.co/acme/known"), "queued"))
    added = queueops.add_links(household, ["https://jobs.lever.co/acme/new",
                                           "https://jobs.lever.co/acme/known",
                                           "not a url"])
    assert added == 2
    for pid in ("me", "alex"):
        queue = _queue(household, pid)
        assert queue[1] == "simplify:1", "a known posting keeps its id"
        assert queue[0].startswith("manual:")
    assert _queue(household, "me") == _queue(household, "alex")


def test_removed_jobs_are_skipped_for_everyone_still_queued(home):
    household = _household()
    for pid in ("me", "alex"):
        _with_store(household, pid, lambda s: [
            s.upsert_listing(_listing("a"), "queued"),
            s.upsert_listing(_listing("b"), "queued")])
    _with_store(household, "alex",
                lambda s: s.set_status("a", "applied"))
    assert queueops.remove(household, ["a", "b"]) == 3
    assert _status(household, "me", "a") == ("skipped", queueops.REMOVED_REASON)
    assert _status(household, "alex", "a")[0] == "applied"
    assert _status(household, "alex", "b") == ("skipped",
                                               queueops.REMOVED_REASON)


def test_a_replaced_link_has_one_id_everywhere(home):
    household = _household()
    for pid in ("me", "alex"):
        _with_store(household, pid, lambda s: s.upsert_listing(
            _listing("old", url="https://www.linkedin.com/jobs/view/1"),
            "queued"))
    # Alex already found the new posting through discovery.
    _with_store(household, "alex", lambda s: s.upsert_listing(
        _listing("ats:1", url="https://jobs.lever.co/acme/real"), "filtered",
        "no include keyword matched"))
    new = queueops.replace(household, "old", "https://jobs.lever.co/acme/real")
    assert new["id"] == "ats:1"
    for pid in ("me", "alex"):
        assert _status(household, pid, "ats:1")[0] == "queued"
        assert _status(household, pid, "old")[0] == "skipped"


def test_reordering_keeps_both_queues_in_one_order(home):
    household = _household()
    for pid in ("me", "alex"):
        _with_store(household, pid, lambda s: [
            s.upsert_listing(_listing(lid), "queued") for lid in "abcd"])
    queueops.send_to_front(household, "c")
    assert queueops.move(household, "c", +1)
    queueops.send_to_back(household, ["a"])
    queueops.set_priority(household, "d", 50)
    me = _queue(household, "me")
    assert me[0] == "d" and me[-1] == "a"
    assert me == _queue(household, "alex")
    assert queueops.move(household, me[0], -1) is False   # already at the top


def test_dedupe_runs_for_everyone(home):
    household = _household()
    for pid in ("me", "alex"):
        _with_store(household, pid, lambda s: [
            s.upsert_listing(_listing("a"), "queued"),
            s.conn.execute("INSERT INTO listings (id, source, url, url_norm, status)"
                           " SELECT 'a2', source, url, url_norm, 'queued' FROM "
                           "listings "
                           "WHERE id='a'"),
            s.conn.commit()])
    assert queueops.dedupe(household) == 2


def test_queue_edits_with_one_person_are_the_store_methods(home):
    AppConfig(**POLL).save()
    household = people.Household.load()
    assert queueops.add_links(household, ["https://jobs.lever.co/acme/1"]) == 1
    from ajap.db import Store, manual_listing_id, normalize_url
    store = Store()
    lid = manual_listing_id(normalize_url("https://jobs.lever.co/acme/1"))
    assert store.get_listing(lid)["status"] == "queued"
    store.close()


# -------------------------------------------------------------------- crew


def _crew_config(**kw):
    base = dict(engine="autofill", enable_autofill_bridge=True,
                page_load_secs=0, autofill_wait_secs=1, use_local_ai=False,
                cover_letter_engine="off", email_enabled=False,
                max_per_hour=0, max_per_day=0, keep_awake=False,
                submit_mode="auto", notify_on_ready=False,
                approval_warmup_count=0,    # auto from the first job here
                enable_zshah=False, enable_ats_direct=False,
                enable_jobfinder=False)
    base.update(kw)
    return base


@pytest.fixture
def fake_browser(monkeypatch):
    """Every browser call, with the app it was aimed at."""
    calls = []
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    monkeypatch.setattr(controller_mod.browser, "open_url",
                        lambda url, **kw: calls.append(("open", url,
                                                        kw.get("app"))) or True)
    monkeypatch.setattr(controller_mod.browser, "open_window",
                        lambda url, **kw: calls.append(("open", url,
                                                        kw.get("app"))) or True)
    monkeypatch.setattr(controller_mod.browser, "close_windows_for",
                        lambda needle, app=None: calls.append(
                            ("close", needle, app)) or 1)
    monkeypatch.setattr(controller_mod.browser, "focus_tab",
                        lambda needle, app=None: calls.append(
                            ("focus", needle, app)) or True)
    monkeypatch.setattr(notify, "ping", lambda *a, **k: True)
    monkeypatch.setattr(controller_mod, "SUBMIT_CONFIRM_SECS", 2.0)
    monkeypatch.setattr(controller_mod, "TAB_PROBE_SECS", 1.0)
    return calls


def _email_form(email):
    return form(filled=[{"label": "Email", "value": email, "source": "profile",
                         "flagged": False, "required": True, "index": 0}])


def _until(check, secs=15.0):
    deadline = time.time() + secs
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def test_crew_gives_each_person_their_own_stack(home, fake_browser):
    household = _household(**_crew_config())
    made = []

    def bridge_factory(cfg, person):
        made.append((person.id, cfg.autofill_port, cfg.extension_dir,
                     cfg.browser_app))
        return ScriptBridge([])

    events = []
    crew = crew_mod.Crew(household, lambda: None, lambda: None,
                         on_event=lambda pid, e: events.append((pid, e)),
                         bridge_factory=bridge_factory)
    me, alex = crew.controller("me"), crew.controller("alex")
    assert me is crew.controller("me"), "controllers are kept"
    assert me.bridge is crew.bridge("me") and alex.bridge is crew.bridge("alex")
    assert me.bridge is not alex.bridge
    assert {m[1] for m in made} == {38765, 38767}
    assert made[1][2] == household.require("alex").extension_dir
    assert made[1][3] == "AJAP Chromium 2"
    assert me._db_path() != alex._db_path()
    assert alex._db_path() == household.require("alex").db_path
    assert me.ledger.path != alex.ledger.path
    assert me.keep_awake is not alex.keep_awake
    assert crew.bridge_error("alex") == ""

    crew.start()
    assert crew.is_running("me") and crew.is_running("alex")
    crew.stop("alex")
    assert _until(lambda: not crew.is_running("alex"))
    assert crew.is_running("me"), "stopping one person leaves the other running"
    crew.pause("me")
    crew.resume("me")
    crew.shutdown()
    assert not crew.is_running("me")
    assert {pid for pid, e in events if e["type"] == "started"} == {"me", "alex"}
    assert all(e["person_id"] == pid for pid, e in events)
    assert ("me", "paused") in [(pid, e["type"]) for pid, e in events]


def test_a_bridge_that_cannot_start_is_reported_per_person(home):
    household = _household(**_crew_config())

    class Taken:
        bind_error = "port 38767 is already owned by another running copy"

        def start(self):
            return False

    crew = crew_mod.Crew(household, lambda: None, lambda: None,
                         bridge_factory=lambda cfg, person:
                         ScriptBridge([]) if person.id == "me" else Taken())
    assert crew.bridge("alex") is None
    assert "already owned" in crew.bridge_error("alex")
    assert crew.controller("alex").bridge is None
    assert crew.controller("alex").bridge_error == crew.bridge_error("alex")
    assert crew.bridge("me") is not None
    crew.shutdown()


def test_two_people_apply_in_parallel_without_sharing_anything(home,
                                                               fake_browser):
    household = _household(**_crew_config())
    emails = {"me": "me@example.com", "alex": "alex@example.com"}
    listings = [_listing("L1", url=URL),
                _listing("L2", url="https://boards.greenhouse.io/acme/jobs/2")]
    inside = {"me": 0, "alex": 0}
    overlapped = threading.Event()

    def slow(pid):
        # Both workers inside a job at the same moment proves they run in
        # parallel rather than taking turns.
        def on_command(name, payload):
            if name == "autofill_now":
                inside[pid] += 1
                if all(inside.values()):
                    overlapped.set()
                overlapped.wait(2.0)
        return on_command

    bridges = {pid: ScriptBridge([posting(), _email_form(emails[pid])],
                                 on_command=slow(pid)) for pid in emails}
    for pid in emails:
        _with_store(household, pid, lambda s: [
            s.upsert_listing(l, "queued") for l in listings])
    events = []
    crew = crew_mod.Crew(household, lambda: None, lambda: None,
                         on_event=lambda pid, e: events.append((pid, e)),
                         bridge_factory=lambda cfg, person: bridges[person.id])
    crew.start()

    def all_applied():
        return all(_status(household, pid, l["id"])[0] == "applied"
                   for pid in emails for l in listings)

    try:
        assert _until(all_applied), [
            (pid, l["id"], _status(household, pid, l["id"]))
            for pid in emails for l in listings]
    finally:
        crew.shutdown()
    assert overlapped.is_set(), "the two workers never ran at the same time"

    for pid, email in emails.items():
        def answers(store):
            return [a["value"] for l in listings
                    for a in store.application(l["id"])["answers"]]
        assert set(_with_store(household, pid, answers)) == {email}
        count = _with_store(household, pid, lambda s: s.applies_since(3600))
        assert count == 2, "each person's pace is counted in their own log"
        # Each bridge was armed only with its own person's jobs.
        assert {j["url"] for j in bridges[pid].jobs} == {l["url"] for l in listings}
    # Each person's tabs were opened and closed in their own browser only.
    apps = {"me": "Chromium", "alex": "AJAP Chromium 2"}
    closes = [c for c in fake_browser if c[0] == "close"]
    assert len(closes) == 4
    assert {c[2] for c in closes} == set(apps.values())
    from ajap.ledger import Ledger
    for pid in emails:
        entries = Ledger(household.require(pid).ledger_path).entries()
        assert len(entries) == 2
    submitted = [(pid, e["listing_id"]) for pid, e in events
                 if e["type"] == "submitted"]
    assert sorted(submitted) == sorted((pid, l["id"]) for pid in emails
                                       for l in listings)


def test_a_screen_driving_engine_runs_for_one_person_at_a_time(home,
                                                               fake_browser):
    household = _household(**_crew_config(engine="api"))
    events = []
    crew = crew_mod.Crew(household, lambda: None, lambda: None,
                         on_event=lambda pid, e: events.append((pid, e)),
                         bridge_factory=lambda cfg, person: ScriptBridge([]))
    started = crew.start()
    try:
        assert started == ["me"]
        assert not crew.is_running("alex")
        refused = [e for pid, e in events if pid == "alex" and e["type"] == "error"]
        assert "one person" in refused[0]["message"]
    finally:
        crew.shutdown()


def test_reload_restarts_only_the_person_who_changed(home, fake_browser):
    household = _household(**_crew_config())
    crew = crew_mod.Crew(household, lambda: None, lambda: None,
                         bridge_factory=lambda cfg, person: ScriptBridge([]))
    crew.start()
    me, alex = crew.controller("me"), crew.controller("alex")
    try:
        household.update("alex", browser_app="AJAP Chromium 9")
        restarted = crew.reload(people.Household.load(),
                                shared=AppConfig.load())
        assert restarted == ["alex"]
        assert crew.controller("me") is me
        assert crew.controller("alex") is not alex
        assert crew.controller("alex").cfg.browser_app == "AJAP Chromium 9"
        assert _until(lambda: crew.is_running("alex") and not alex.is_running)
        assert crew.is_running("me")
    finally:
        crew.shutdown()


def test_the_pace_limit_counts_each_persons_own_starts(home):
    household = _household(**_crew_config(max_per_hour=1))
    crew = crew_mod.Crew(household, lambda: None, lambda: None,
                         bridge_factory=lambda cfg, person: ScriptBridge([]))
    _with_store(household, "me", lambda s: s.log_apply_start("L1"))
    try:
        me, alex = crew.controller("me"), crew.controller("alex")
        assert _with_store(household, "me", me._pace_until)
        assert _with_store(household, "alex", alex._pace_until) is None
        assert me.cfg.max_per_hour == alex.cfg.max_per_hour == 1
    finally:
        crew.shutdown()
