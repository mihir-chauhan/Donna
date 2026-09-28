"""The window with two people: switching, isolation, shared queue, adding one.

Real Tk widgets, as in test_ui.py (whose helpers this reuses): each person has
their own database in a temporary data folder, and the tests prove every
screen shows only the selected person's data, queue edits land in both
databases, shared settings reach both people while personal ones stay put,
and adding someone makes their folder, their browser and their setup run.
"""
from __future__ import annotations

import json
import time
import types

import pytest

tk = pytest.importorskip("tkinter")

from ajap import config, people  # noqa: E402
from ajap.config import AppConfig  # noqa: E402
from ajap.gui import app as app_mod  # noqa: E402
from ajap.gui import people_dialog  # noqa: E402
from ajap.gui import widgets as w  # noqa: E402
from ajap.gui.screens import setup  # noqa: E402
from tests.test_ui import (FakeController, _clipped, drain,  # noqa: E402
                           listing, settle)

BRIDGE = types.SimpleNamespace(port=1, stop=lambda: None)


@pytest.fixture
def root():
    try:
        r = tk.Tk()
    except tk.TclError as e:                              # pragma: no cover
        pytest.skip("no display: %s" % e)
    yield r
    try:
        r.destroy()
    except tk.TclError:
        pass


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """A data and asset folder of this test's own (people.json goes there)."""
    data, asset = tmp_path / "data", tmp_path / "asset"
    data.mkdir()
    asset.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "DB_PATH", str(data / "ajap.db"))
    monkeypatch.setattr(config, "DOCS_DIR", str(data / "docs"))
    monkeypatch.setattr(config, "CONFIG_PATH", str(data / "config.json"))
    monkeypatch.setenv("AJAP_ASSET_DIR", str(asset))
    cfg = AppConfig(enable_autofill_bridge=False, auto_poll=False)
    cfg.save()
    return data


def make_app(root, household=None, cfg=None):
    """An App with no services and a FakeController per person."""
    cfg = cfg or AppConfig.load()
    instance = app_mod.App(root, cfg=cfg, household=household,
                           services=False)
    fakes = {}

    def factory(_app, person):
        return fakes.setdefault(person.id, FakeController())

    instance.controller_factory = factory
    instance.fakes = fakes
    settle(root)
    return instance


@pytest.fixture
def pair(root, folders):
    """Sam (person 1) and Alex, both set up, with different data."""
    cfg = AppConfig.load()
    household = people.Household.load(shared=cfg)
    household.add("Alex")
    household = people.Household.load(shared=cfg)
    app = make_app(root, household, cfg)
    me, alex = app.runs["me"].store, app.runs["alex"].store
    for store, name in ((me, "Sam"), (alex, "Alex")):
        store.profile_set_many({"first_name": name, "full_name": name + " X",
                                "email": name.lower() + "@x.com",
                                "phone": "1"})
        setup.mark_setup_done(store)
    app.load_household().update("me", name="Sam")
    app.reload_people()
    yield app
    app.close(force=True)


def seed_differently(app):
    me, alex = app.runs["me"].store, app.runs["alex"].store
    me.upsert_listing(listing("mine"), "queued")
    alex.upsert_listing(listing("theirs"), "queued")
    me.upsert_listing(listing("wait-me"), "awaiting_approval")
    me.save_application("wait-me", review_state="pending", answers=[])
    alex.upsert_listing(listing("wait-alex"), "awaiting_approval")
    alex.save_application("wait-alex", review_state="pending", answers=[])
    me.upsert_listing(listing("done-me"), "queued")
    me.mark_submitted("done-me")
    alex.upsert_listing(listing("done-alex"), "queued")
    alex.mark_submitted("done-alex")
    me.qa_save("Favourite colour?", "Blue")
    alex.qa_save("Favourite food?", "Pho")
    me.get_or_create_credentials("mine.example.com", "sam@x.com")
    alex.get_or_create_credentials("theirs.example.com", "alex@x.com")


def shown(app, name) -> set:
    app.show(name)
    screen = app.screens[name]
    if name == "queue":
        return set(screen.rows)
    if name == "review":
        return set(screen.entry_ids())
    if name == "applied":
        return set(screen.rows)
    if name == "answers":
        return {r["question"] for r in screen._qa_rows.values()} | set(
            screen.acct_table.tree.get_children())
    raise AssertionError(name)


# ------------------------------------------------------------ isolation

def test_switching_person_shows_only_their_data_on_every_screen(pair, root):
    seed_differently(pair)
    expected = {
        "me": {"queue": {"mine"}, "review": {"wait-me", "done-me"},
               "applied": {"done-me"},
               "answers": {"Favourite colour?", "mine.example.com"}},
        "alex": {"queue": {"theirs"},
                 "review": {"wait-alex", "done-alex"},
                 "applied": {"done-alex"},
                 "answers": {"Favourite food?", "theirs.example.com"}}}
    for pid in ("me", "alex", "me"):
        assert pair.select_person(pid)
        for screen, ids in expected[pid].items():
            assert shown(pair, screen) == ids, (pid, screen)
        pair.show("profile")
        profile = pair.screens["profile"]
        assert profile.vars["first_name"].get() == pair.runs[pid].name
        assert pair.screens["queue"].title_label.cget("text").endswith(
            pair.runs[pid].name)
    assert pair.screens["find"].title_label.cget("text") == "Find jobs"


def test_switching_with_unsaved_edits_asks_and_can_be_cancelled(pair,
                                                                 monkeypatch):
    pair.show("profile")
    pair.screens["profile"].vars["phone"].set("555")
    monkeypatch.setattr(app_mod.messagebox, "askyesno", lambda *a, **k: False)
    assert not pair.select_person("alex")
    assert pair.person_id == "me"
    monkeypatch.setattr(app_mod.messagebox, "askyesno", lambda *a, **k: True)
    assert pair.select_person("alex")
    assert pair.screens["profile"].vars["phone"].get() == "1"
    assert pair.runs["me"].store.profile_all()["phone"] == "1"


def test_sidebar_switcher_lists_everyone_with_a_colour(pair):
    switcher = pair.switcher
    assert switcher.winfo_manager() == "grid"
    assert [b.cget("text") for _d, b in switcher.rows.values()] == [
        "Sam", "Alex"]
    dots = [str(d.cget("style")) for d, _b in switcher.rows.values()]
    assert len(set(dots)) == 2
    switcher.rows["alex"][1].invoke()
    assert pair.person_id == "alex"
    assert str(switcher.rows["alex"][1].cget("style")) == "NavActive.TButton"


# --------------------------------------------------------- shared queue

def test_queue_edits_apply_to_both_people(pair, monkeypatch):
    me, alex = pair.runs["me"].store, pair.runs["alex"].store
    for store in (me, alex):
        for lid in ("a", "b", "c"):
            store.upsert_listing(listing(lid), "queued")
    queue = pair.screens["queue"]
    pair.show("queue")
    monkeypatch.setattr(w, "ask_text", lambda *a, **k:
                        "https://jobs.example.com/new-1")
    queue.add_links()
    new_id = [r["id"] for r in me.queued_in_order()][0]
    assert [r["id"] for r in alex.queued_in_order()][0] == new_id

    queue.table.tree.selection_set("b")
    queue.remove()
    for store in (me, alex):
        assert store.get_listing("b")["status"] == "skipped"

    queue.table.tree.selection_set("c")
    queue.set_priority("high")
    for store in (me, alex):
        assert store.queued_in_order()[0]["id"] == "c"

    pair.select_person("alex")
    queue.refresh()
    queue.table.tree.selection_set("a")
    queue.skip_for_person()
    assert alex.get_listing("a")["status"] == "skipped"
    assert me.get_listing("a")["status"] == "queued"
    assert "Alex" in queue.skip_person_btn.cget("text")


def test_run_now_is_for_the_selected_person_only(pair):
    me, alex = pair.runs["me"].store, pair.runs["alex"].store
    for store in (me, alex):
        for lid in ("a", "b"):
            store.upsert_listing(listing(lid), "queued")
    pair.run.bridge = BRIDGE
    assert pair.run_now("b") == "Started."
    assert me.queued_in_order()[0]["id"] == "b"
    assert alex.queued_in_order()[0]["id"] == "a"
    assert pair.fakes["me"].calls == ["start"] and "alex" not in pair.fakes


# ---------------------------------------------------------- settings

def test_shared_settings_reach_both_people_personal_ones_stay(pair, folders):
    pair.select_person("alex")
    queue = pair.screens["queue"]
    queue.hour_var.set("7")
    queue.save_pace()
    assert pair.runs["me"].cfg.max_per_hour == 7
    assert pair.runs["alex"].cfg.max_per_hour == 7
    assert AppConfig.load().max_per_hour == 7

    settings = pair.screens["settings"]
    pair.show("settings")
    _spec, _get, set_value = settings.form.fields["smtp_user"]
    set_value("alex@gmail.com")
    assert settings.save()
    assert pair.runs["alex"].cfg.smtp_user == "alex@gmail.com"
    assert pair.runs["me"].cfg.smtp_user == ""
    assert AppConfig.load().smtp_user == ""
    registry = json.loads((folders / "people.json").read_text())
    assert {p["id"]: p["smtp_user"] for p in registry["people"]} == {
        "me": "", "alex": "alex@gmail.com"}
    notes = [n.cget("text") for n, _labels in settings.person_notes]
    assert any(t.startswith("Alex's own: ") for t in notes)
    pair.select_person("me")
    assert settings.form.fields["smtp_user"][1]() == ""


def test_setup_wizard_works_on_the_selected_person(pair, folders):
    from ajap import webreview
    pair.run_setup("alex")
    wizard = pair.screens["setup"]
    assert pair.active == "setup" and pair.person_id == "alex"
    assert wizard.title_label.cget("text").endswith("Alex")
    wizard.next()
    wizard.vars["pronouns"].set("they/them")
    wizard.next()
    assert pair.runs["alex"].store.profile_all()["pronouns"] == "they/them"
    assert "pronouns" not in pair.runs["me"].store.profile_all()
    wizard.step = 6                                      # phone
    wizard._render()
    wizard.vars["password"].set("alex's password")
    wizard.vars["smtp_user"].set("alex@gmail.com")
    wizard.next()
    registry = {p["id"]: p for p in json.loads(
        (folders / "people.json").read_text())["people"]}
    assert webreview.verify_password(
        "alex's password", registry["alex"]["review_password_hash"])
    assert not registry["me"]["review_password_hash"]
    assert registry["alex"]["smtp_user"] == "alex@gmail.com"
    assert AppConfig.load().smtp_user == ""


def test_setup_for_one_person_shows_on_their_screens_only(pair, folders,
                                                          monkeypatch):
    monkeypatch.setattr(pair, "reapply_filters", lambda *a, **k: None)
    for name in ("profile", "settings"):
        pair.show(name)
    pair.run_setup("alex")
    wizard = pair.screens["setup"]
    wizard.step = [s[0] for s in wizard.steps].index("Answers")
    wizard._render()
    wizard.vars["start_date"].set("Alex's date")
    wizard.next()
    wizard.step = [s[0] for s in wizard.steps].index("Phone")
    wizard._render()
    wizard.vars["smtp_user"].set("alex@gmail.com")
    wizard.email_mode.set("when_waiting")             # shared by everyone
    wizard.next()
    assert pair.runs["alex"].store.profile_all()["start_date"] == "Alex's date"
    assert "start_date" not in pair.runs["me"].store.profile_all()

    pair.show("profile")
    assert pair.screens["profile"].vars["start_date"].get() == "Alex's date"
    pair.show("settings")
    get = {a: f[1] for a, f in pair.screens["settings"].form.fields.items()}
    assert (get["smtp_user"](), get["email_mode"]()) == ("alex@gmail.com",
                                                         "when_waiting")
    assert pair.unsaved() == []
    pair.select_person("me")
    assert pair.screens["settings"].form.fields["smtp_user"][1]() == ""
    assert pair.runs["me"].cfg.email_mode == "when_waiting"
    pair.show("profile")
    assert pair.screens["profile"].vars["start_date"].get() == ""


# --------------------------------------------------------------- home

def test_home_shows_both_people_and_runs_them_together_or_alone(pair):
    home = pair.screens["home"]
    pair.show("home")
    assert set(home.person_cards) == {"me", "alex"}
    assert home.people_row.winfo_manager() == "grid"
    assert home.tiles_row.winfo_manager() == ""
    for run in pair.runs.values():
        run.bridge = BRIDGE
    assert home.run_btn.cget("text") == "Start everyone"
    home.run_btn.invoke()
    assert pair.fakes["me"].calls == ["start"]
    assert pair.fakes["alex"].calls == ["start"]
    home.run_btn.invoke()                                # pause both
    assert pair.fakes["alex"].calls[-1] == "pause"
    home.person_cards["alex"].stop_btn.invoke()
    assert pair.fakes["alex"].calls[-1] == "stop"
    assert pair.running_for("me") and not pair.running_for("alex")
    home.person_cards["alex"].start_btn.invoke()
    assert pair.fakes["alex"].calls[-1] == "start"


def test_events_are_kept_per_person_and_tagged_in_the_log(pair):
    pair.on_controller_event({"type": "applying", "listing_id": "a",
                              "company": "Acme", "title": "SWE Intern"},
                             "alex")
    home = pair.screens["home"]
    home.refresh()
    assert home.person_cards["alex"].job.cget("text") == "Acme — SWE Intern"
    assert home.person_cards["me"].job.cget("text") == "Nothing in progress"
    assert pair.runs["me"].current == {}
    assert "Alex · Applying to SWE Intern at Acme." in home.log_text.get(
        "1.0", "end")


def test_start_names_who_cannot_start(pair):
    pair.runs["me"].bridge = BRIDGE
    assert pair.start() is True                          # Sam can
    assert "start:alex" in pair.banners.keys()
    assert "alex" not in pair.fakes


# ------------------------------------------------------ adding people

def test_adding_a_person_makes_their_browser_then_runs_their_setup(
        root, folders, monkeypatch):
    app = make_app(root)
    assert not app.multi and app.switcher.winfo_manager() == ""
    made = []

    def fake_make(name, slug=None, replace=False, **_kw):
        made.append((name, slug))
        return "/Users/x/Applications/%s.app" % name

    monkeypatch.setattr(people, "make_browser_app", fake_make)
    monkeypatch.setattr(w, "ask_text", lambda *a, **k: "Alex")
    person = people_dialog.add_person(app)
    assert person.id == "alex" and app.multi
    assert (folders / "people" / "alex" / "asset").is_dir()
    assert app.switcher.winfo_manager() == "grid"
    assert [r.name for r in app.runs.values()][1] == "Alex"
    dialog = [c for c in root.winfo_children()
              if isinstance(c, people_dialog.BrowserSetup)][0]
    dialog.make_btn.invoke()
    deadline = time.time() + 5
    while dialog.busy and time.time() < deadline:
        drain(app)
        time.sleep(0.01)
    assert made == [("AJAP Chromium 2", "alex")]
    assert "Made" in dialog.status.cget("text")
    text = " ".join(str(c.cget("text")) for c in _labels(dialog))
    assert "Assign To" in text and "Chromium Safe Storage" in text
    assert "Alex — AJAP Chromium 2" in text
    dialog.run_setup()
    assert app.person_id == "alex" and app.active == "setup"
    assert app.screens["setup"].step == 0
    app.close(force=True)


def test_removing_a_person_keeps_their_data_unless_asked(pair, folders,
                                                         monkeypatch):
    monkeypatch.setattr(people_dialog, "confirm_remove", lambda *a: False)
    assert not people_dialog.remove_person(pair, "me")   # never person 1
    pair.select_person("alex")
    assert people_dialog.remove_person(pair, "alex")
    assert not pair.multi and pair.person_id == "me"
    assert pair.switcher.winfo_manager() == ""
    assert (folders / "people" / "alex" / "ajap.db").exists()
    assert pair.screens["home"].tiles_row.winfo_manager() == "grid"


def _labels(widget):
    from tkinter import ttk
    for child in widget.winfo_children():
        if isinstance(child, ttk.Label):
            yield child
        yield from _labels(child)


# ------------------------------------------------------------- layout

@pytest.mark.parametrize("size", [app_mod.MIN_SIZE, (1470, 900)])
def test_no_screen_is_clipped_with_two_people(pair, root, size):
    seed_differently(pair)
    root.geometry("%dx%d" % size)
    settle(root, 10)
    names = list(pair.screens)
    problems = {}
    for pid in ("me", "alex"):
        pair.select_person(pid)
        problems.update({(pid, n): _clipped(pair, n) for n in names})
    assert {k: v for k, v in problems.items() if v} == {}


def test_single_person_looks_as_before(root, folders):
    app = make_app(root)
    assert list(app.runs) == ["me"] and not app.multi
    assert app.cfg is app.shared                  # config.json, as always
    assert app.switcher.winfo_manager() == ""
    assert app.screens["queue"].title_label.cget("text") == "Queue"
    home = app.screens["home"]
    app.show("home")
    assert home.tiles_row.winfo_manager() == "grid"
    assert home.current_card.winfo_manager() == "grid"
    assert home.people_row.winfo_manager() == ""
    assert not (folders / "people.json").exists()
    app.close(force=True)
