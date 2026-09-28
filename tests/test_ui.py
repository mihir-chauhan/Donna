"""GUI tests: every screen builds, fits, and does what its buttons say.

These drive real Tk widgets rather than mocks: the bugs worth catching here
are geometry (a button off the right edge) and wiring (a button that writes
nothing), and only a real widget reports either. Without a display the whole
module skips. Nothing runs `mainloop`; `root.update()` settles layout and the
App's event queue is drained by hand, so every test stays in control.
"""
from __future__ import annotations

import csv
import json
import time
import types

import pytest

tk = pytest.importorskip("tkinter")
from tkinter import ttk  # noqa: E402

from ajap import config  # noqa: E402
from ajap.config import AppConfig  # noqa: E402
from ajap.db import Store  # noqa: E402
from ajap.gui import app as app_mod  # noqa: E402
from ajap.gui import widgets as w  # noqa: E402
from ajap.gui.screens import queue as queue_mod  # noqa: E402


def settle(root, times=6):
    for _ in range(times):
        root.update_idletasks()
        root.update()


def drain(app):
    """Run what the Tk timer would: every queued event, then a tick."""
    while not app.events.empty():
        app._dispatch(app.events.get_nowait())
    app._periodic()


class FakeController:
    """Records what the GUI asks of the controller (see CONTRACT)."""

    def __init__(self):
        self.calls = []
        self.is_running = False

    def start(self):
        self.calls.append("start")
        self.is_running = True

    def stop(self):
        self.calls.append("stop")
        self.is_running = False

    def pause(self):
        self.calls.append("pause")

    def resume(self):
        self.calls.append("resume")

    def skip_current(self):
        self.calls.append("skip")

    def run_now(self, listing_id):
        self.calls.append(("run_now", listing_id))

    def approve(self, listing_id):
        self.calls.append(("approve", listing_id))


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
def app(root, tmp_path, monkeypatch):
    """A real App on its own database and config, with no services running."""
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "ajap.db"))
    monkeypatch.setattr(config, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(config, "DOCS_DIR", str(tmp_path / "docs"))
    cfg = AppConfig(enable_autofill_bridge=False, auto_poll=False)
    cfg.save()
    store = Store(str(tmp_path / "ajap.db"))
    instance = app_mod.App(root, store=store, cfg=cfg, services=False)
    fake = FakeController()
    instance.controller_factory = lambda _app, _person: fake
    instance.fake = fake
    settle(root)
    yield instance
    store.close()


def listing(lid, url=None, **kw):
    row = {"id": lid, "source": "simplify", "company": "Co " + lid,
           "title": "SWE Intern", "url": url or "https://jobs.x.com/" + lid,
           "job_type": "internship"}
    row.update(kw)
    return row


def queue_of(store, order="found"):
    return [r["id"] for r in store.queued_in_order(order=order)]


def seed_review(store):
    """One application awaiting approval and one job that needs you."""
    store.upsert_listing(listing("a"), "awaiting_approval")
    store.save_application("a", cover_letter="Dear Acme,", review_state="pending",
                           answers=[{"label": "Why us?", "value": "Because",
                                     "source": "model", "flagged": True,
                                     "required": True},
                                    {"label": "Email", "value": "a@b.c",
                                     "source": "profile", "flagged": False,
                                     "required": True}])
    store.upsert_listing(listing("b"), "needs_review", reason="CAPTCHA")
    store.add_review_item("b", "Solve the CAPTCHA", kind="captcha")
    store.add_review_item("b", "Years of Python?", kind="question")


# ------------------------------------------------------------------ layout

def _clipped(app, name):
    """Widgets of one screen that are cut off: off the right edge, or given
    less width than their text needs."""
    root = app.root
    app.show(name)
    settle(root)
    right = root.winfo_rootx() + root.winfo_width()
    bad = []

    def walk(widget):
        yield widget
        for child in widget.winfo_children():
            yield from walk(child)

    for widget in walk(app.screens[name]):
        if not widget.winfo_ismapped():
            continue
        scroll = widget
        while scroll is not None and not isinstance(scroll, w.ScrollFrame):
            scroll = scroll.master
        edge = (scroll.winfo_rootx() + scroll.winfo_width()) if scroll \
            else right
        if widget.winfo_rootx() + widget.winfo_width() > edge + 1:
            bad.append(("off the edge", str(widget)))
        if isinstance(widget, (ttk.Button, ttk.Label, ttk.Checkbutton,
                               ttk.Radiobutton, ttk.Menubutton)):
            text = str(widget.cget("text"))
            wraps = isinstance(widget, ttk.Label) and \
                str(widget.cget("wraplength")) not in ("", "0")
            if text and not wraps and \
                    widget.winfo_width() + 2 < widget.winfo_reqwidth():
                bad.append(("squeezed", text))
    return bad


@pytest.mark.parametrize("size", [app_mod.MIN_SIZE, app_mod.PREFERRED_SIZE,
                                  (1470, 900)])
def test_no_screen_is_clipped_at_any_supported_size(app, root, size):
    seed_review(app.store)
    app.store.upsert_listing(listing("done"), "queued")
    app.store.mark_submitted("done")
    root.geometry("%dx%d" % size)
    settle(root, 10)
    problems = {name: _clipped(app, name) for name in app.screens}
    assert {k: v for k, v in problems.items() if v} == {}


def test_every_screen_is_reachable_from_the_sidebar(app, root):
    for name, button in app.nav.items():
        button.invoke()
        settle(root, 2)
        assert app.active == name
        assert app.screens[name].winfo_ismapped()
        assert str(button.cget("style")) == "NavActive.TButton"


def test_the_sidebar_counts_what_waits(app):
    seed_review(app.store)
    app.store.upsert_listing(listing("q"), "queued")
    app.update_chrome()
    assert app.nav["review"].cget("text").endswith("2")
    assert app.nav["queue"].cget("text").endswith("1")


def test_the_theme_follows_the_appearance(root):
    from ajap.gui import theme
    for dark in (False, True):
        t = theme.Theme(dark=dark).apply(root)
        assert ttk.Style(root).lookup("Primary.TButton", "background") == \
            t.c["accent"]
        assert str(root.cget("background")) == t.c["bg"]


# ------------------------------------------------------------------ home

def test_the_big_button_starts_pauses_and_resumes(app):
    app.store.profile_set("full_name", "A B")
    app.bridge = types.SimpleNamespace(port=1, stop=lambda: None)
    home = app.screens["home"]
    assert home.run_btn.cget("text") == "Start applying"
    home.run_btn.invoke()
    assert app.fake.calls == ["start"] and app.run_state == "running"
    assert home.run_btn.cget("text") == "Pause"
    home.run_btn.invoke()
    assert app.fake.calls[-1] == "pause"
    assert home.run_btn.cget("text") == "Resume"
    home.run_btn.invoke()
    assert app.fake.calls[-1] == "resume"
    app.stop()
    # The controller is kept so approvals are still submitted between runs.
    assert app.fake.calls[-1] == "stop" and not app.running


def test_start_is_refused_with_a_reason_not_a_silent_no_op(app):
    app.store.profile_set("full_name", "A B")
    assert app.start() is False                    # no extension bridge
    assert "start" in app.banners.keys()
    assert app.fake.calls == []
    app.bridge = types.SimpleNamespace(port=1, stop=lambda: None)
    app.store.conn.execute("DELETE FROM profile")
    assert app.start() is False                    # empty profile
    assert app.fake.calls == []


def test_controller_events_update_the_job_card_and_log_in_words(app):
    app.on_controller_event({"type": "applying", "listing_id": "a",
                             "company": "Acme", "title": "SWE Intern"})
    home = app.screens["home"]
    home.refresh()
    assert home.job_title.cget("text") == "Acme — SWE Intern"
    log = home.log_text.get("1.0", "end")
    assert "Applying to SWE Intern at Acme." in log
    assert "applying" not in log.split("Applying")[0]
    app.on_controller_event({"type": "submitted", "listing_id": "a",
                             "company": "Acme", "title": "SWE Intern"})
    assert app.current == {}


def test_auto_submit_asks_before_turning_on(app, monkeypatch):
    home = app.screens["home"]
    monkeypatch.setattr(home_messagebox(), "askyesno", lambda *a, **k: False)
    home.mode_var.set("auto")
    home._set_mode()
    assert app.cfg.submit_mode == "manual"
    monkeypatch.setattr(home_messagebox(), "askyesno", lambda *a, **k: True)
    home.mode_var.set("auto")
    home._set_mode()
    assert AppConfig.load().submit_mode == "auto"


def home_messagebox():
    from ajap.gui.screens import home
    return home.messagebox


def test_a_question_is_answered_inline_not_in_a_modal(app):
    reply = __import__("queue").Queue()
    app.events.put(("ask", {"question": "Years of Python?", "context": "",
                            "reply": reply}))
    drain(app)
    home = app.screens["home"]
    assert home.ask_card.winfo_manager() == "grid"
    home.ask_var.set("3")
    home._answer()
    assert reply.get_nowait() == "3"
    assert app.pending_asks == []
    assert home.ask_card.winfo_manager() == ""


def test_background_work_reports_back_on_the_tk_thread(app):
    results = []
    app.run_bg(lambda: 41 + 1, lambda r, e: results.append((r, e)))
    deadline = time.time() + 5
    while not results and time.time() < deadline:
        drain(app)
        time.sleep(0.01)
    assert results == [(42, None)]


def test_closing_stops_the_run_and_releases_waiting_questions(app, root):
    app.store.profile_set("full_name", "A B")
    app.bridge = types.SimpleNamespace(port=1, stop=lambda: None)
    app.start()
    reply = __import__("queue").Queue()
    app.pending_asks.append({"question": "q", "reply": reply})
    app.close(force=True)
    assert app.fake.calls[-1] == "stop"
    assert reply.get_nowait() == ""


def test_closing_with_unsaved_settings_asks_first(app, monkeypatch):
    asked = []
    monkeypatch.setattr(app_mod.messagebox, "askyesno",
                        lambda *a, **k: asked.append(a) or False)
    settings = app.screens["settings"]
    settings.form.fields["answers_model"][2]("other-model")
    app.close()
    assert asked and "settings" in asked[0][1]
    assert app.root.winfo_exists()


# ------------------------------------------------------------------ queue

def test_pasted_links_go_to_the_front_in_order(app):
    app.store.upsert_listing(listing("old"), "queued")
    result = queue_mod.queue_links(app.store, ["https://a.com/1",
                                               "https://a.com/2"])
    assert result["added"] == 2
    rows = app.store.queued_in_order()
    assert [r["url"] for r in rows[:2]] == ["https://a.com/1",
                                            "https://a.com/2"]
    assert rows[-1]["id"] == "old"


def test_the_queue_pages_and_searches(app):
    for i in range(queue_mod.PAGE_SIZE + 5):
        app.store.upsert_listing(listing("j%03d" % i,
                                         company="Acme" if i == 7 else "Co"),
                                 "queued")
    q = app.screens["queue"]
    app.show("queue")
    assert len(q.table.tree.get_children()) == queue_mod.PAGE_SIZE
    assert "page 1 of 2" in q.count_label.cget("text")
    q.next_btn.invoke()
    assert len(q.table.tree.get_children()) == 5
    assert q.table.tree.set(q.table.tree.get_children()[0], "pos") == \
        str(queue_mod.PAGE_SIZE + 1)
    q.search_var.set("Acme")
    q._filter_changed()
    assert q.table.tree.get_children() == ("j007",)


def test_queue_edits_reorder_prioritise_remove_and_replace(app, monkeypatch):
    app.cfg.queue_order = "found"
    store = app.store
    for lid in ("a", "b", "c", "d"):
        store.upsert_listing(listing(lid), "queued")
    q = app.screens["queue"]
    app.show("queue")
    tree = q.table.tree

    tree.selection_set("c")
    q.move(-1)
    assert queue_of(store) == ["a", "c", "b", "d"]

    tree.selection_set("d")
    q.set_priority("high")
    assert queue_of(store)[0] == "d"
    tree.selection_set("d")
    q.set_priority("low")
    assert queue_of(store)[-1] == "d"

    tree.selection_set("b")
    q.remove()
    assert "b" not in queue_of(store)
    assert store.get_listing("b")["status"] == "skipped"   # not re-added

    monkeypatch.setattr(w, "ask_text", lambda *a, **k: "https://new.com/job")
    tree.selection_set("c")
    before = queue_of(store).index("c")
    q.replace()
    order = queue_of(store)
    assert "c" not in order
    assert store.get_listing(order[before])["url"] == "https://new.com/job"


def test_run_now_starts_the_run_with_that_job_first(app):
    app.store.profile_set("full_name", "A B")
    app.bridge = types.SimpleNamespace(port=1, stop=lambda: None)
    for lid in ("a", "b"):
        app.store.upsert_listing(listing(lid), "queued")
    q = app.screens["queue"]
    app.show("queue")
    q.table.tree.selection_set("b")
    q.run_now()
    assert queue_of(app.store)[0] == "b"
    assert app.fake.calls == ["start"]
    q.table.tree.selection_set("a")
    q.run_now()
    assert app.fake.calls[-1] == ("run_now", "a")


def test_pace_limits_save_to_the_config(app):
    q = app.screens["queue"]
    q.hour_var.set("5")
    q.day_var.set("20")
    q.save_pace()
    saved = AppConfig.load()
    assert (saved.max_per_hour, saved.max_per_day) == (5, 20)
    q.hour_var.set("lots")
    q.save_pace()
    assert AppConfig.load().max_per_hour == 5
    assert "whole numbers" in q.message.cget("text")


# ------------------------------------------------------------------ review

def test_review_lists_both_kinds_and_shows_the_recap(app):
    seed_review(app.store)
    r = app.screens["review"]
    app.show("review")
    assert r.entry_ids("review") == ["a"]
    assert r.entry_ids("at_mac") == ["b"]         # the CAPTCHA needs you
    assert r.selected == "a"                      # approvals come first
    assert r.cover.get("1.0", "end").strip() == "Dear Acme,"
    tree = r.answer_table.tree
    assert tree.item("0", "tags") == ("flag",)    # model-written: check it
    assert r.primary.cget("text") == "Approve & submit"
    r.list.tree.selection_set("b")
    r._select()
    assert r.primary.cget("text") == "Continue"
    assert r.question_vars                        # the question is answerable


def test_approving_saves_edits_and_marks_it_approved(app):
    seed_review(app.store)
    r = app.screens["review"]
    app.show("review")
    r.cover.delete("1.0", "end")
    r.cover.insert("1.0", "Dear Acme team,")
    r.answers[0].update(value="Your robots", source="user", flagged=False)
    r.approve()
    saved = app.store.application("a")
    assert saved["review_state"] == "approved"
    assert saved["cover_letter"] == "Dear Acme team,"
    assert saved["answers"][0]["value"] == "Your robots"
    assert saved["answers"][0]["source"] == "user"


def test_approving_while_running_goes_through_the_controller(app):
    seed_review(app.store)
    app.controller = app.fake
    app.fake.is_running = True
    r = app.screens["review"]
    app.show("review")
    r.approve()
    assert ("approve", "a") in app.fake.calls


def test_request_changes_records_the_note(app, monkeypatch):
    seed_review(app.store)
    monkeypatch.setattr(w, "ask_text", lambda *a, **k: "Mention robotics")
    r = app.screens["review"]
    app.show("review")
    r.request_changes()
    saved = app.store.application("a")
    assert saved["review_state"] == "changes_requested"
    assert saved["review_note"] == "Mention robotics"


def test_submitted_myself_moves_it_to_applied(app, monkeypatch):
    from ajap.gui.screens import review
    seed_review(app.store)
    monkeypatch.setattr(review.messagebox, "askyesno", lambda *a, **k: True)
    r = app.screens["review"]
    app.show("review")
    r.submitted_myself()
    assert app.store.get_listing("a")["status"] == "applied"
    assert [row["id"] for row in app.store.applied_history()] == ["a"]
    assert "a" not in r.list.tree.get_children()


def test_skip_and_continue_finish_a_job_that_needs_you(app, monkeypatch):
    from ajap.gui.screens import review
    seed_review(app.store)
    app.store.upsert_listing(listing("c"), "needs_review", reason="login")
    r = app.screens["review"]
    app.show("review")

    r.list.tree.selection_set("b")
    r._select()
    next(iter(r.question_vars.values())).set("5 years")
    app.controller, app.fake.is_running = app.fake, True
    r.continue_job()
    assert app.store.get_listing("b")["status"] == "queued"
    assert ("run_now", "b") in app.fake.calls
    assert app.store.qa_lookup("Years of Python?") == "5 years"

    monkeypatch.setattr(review.messagebox, "askyesno", lambda *a, **k: True)
    r.list.tree.selection_set("c")
    r._select()
    r.skip_job()
    assert app.store.get_listing("c")["status"] == "skipped"


def test_an_answer_is_edited_in_place(app, root):
    seed_review(app.store)
    r = app.screens["review"]
    app.show("review")
    settle(root)
    tree = r.answer_table.tree
    x, y, _w, _h = tree.bbox("0", "value")
    r._edit_answer(types.SimpleNamespace(x=x + 2, y=y + 2))
    editor = [c for c in tree.winfo_children() if isinstance(c, ttk.Entry)][0]
    editor.delete(0, "end")
    editor.insert(0, "Because of the robots")
    editor.focus_force()
    settle(root)
    # Tk delivers key events only to the focused window, and macOS withholds
    # focus while another app is in front; the editor also commits on focus
    # loss, which is the path to take then.
    editor.event_generate("<Return>" if root.focus_get() == editor
                          else "<FocusOut>")
    assert r.answers[0]["value"] == "Because of the robots"
    assert r.answers[0]["source"] == "user"
    assert tree.item("0", "tags") == ""           # no longer flagged
    assert r.unsaved()


# ------------------------------------------------------------------ applied

def test_outcomes_are_editable_and_export_to_csv(app, tmp_path):
    app.store.upsert_listing(listing("a"), "queued")
    app.store.mark_submitted("a")
    screen = app.screens["applied"]
    app.show("applied")
    screen.table.tree.selection_set("a")
    screen._render()
    screen.outcome_var.set("Interviewing")
    screen.set_outcome()
    assert app.store.get_listing("a")["outcome"] == "interviewing"
    path = screen.export_csv(str(tmp_path / "out.csv"))
    rows = list(csv.reader(open(path)))
    assert rows[0][:2] == ["applied", "company"]
    assert rows[1][1] == "Co a" and rows[1][4] == "Interviewing"


# ------------------------------------------------------------------ settings

def test_settings_save_round_trips_and_refuses_bad_numbers(app):
    s = app.screens["settings"]
    fields = s.form.fields
    fields["answers_model"][2]("haiku")
    fields["cover_letter_engine"][2]("off")
    fields["review_port"][2]("not a port")
    assert s.save() is False
    assert AppConfig.load().answers_model == "sonnet"
    fields["review_port"][2]("40000")
    assert s.save() is True
    saved = AppConfig.load()
    assert (saved.answers_model, saved.cover_letter_engine,
            saved.review_port) == ("haiku", "off", 40000)
    assert app.cfg.review_port == 40000           # the shared object too
    fields["answers_model"][2]("changed")
    s.revert()
    assert fields["answers_model"][1]() == "haiku"


def test_choices_show_words_but_save_codes(app):
    s = app.screens["settings"]
    spec, getter, setter = s.form.fields["checkbox_mode"]
    setter("consent")
    shown = [c for c in walk(s) if isinstance(c, ttk.Combobox)
             and c.get() == spec.choices["consent"]]
    assert shown and getter() == "consent"


def walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from walk(child)


# ------------------------------------------------------------------ find

def test_find_settings_save_types_seasons_schedule_and_repos(app):
    f = app.screens["find"]
    f.type_vars["coop"].set(False)
    f.season_vars["Fall 2027"].set(True)
    f.other_seasons.set("Winter 2028")
    f.schedule_var.set("Once a day")
    f.repo_var.set("https://github.com/me/jobs")
    f.add_repo()
    f.save()
    saved = AppConfig.load()
    assert saved.job_types == ["internship", "new_grad"]
    assert "Fall 2027" in saved.terms and "Winter 2028" in saved.terms
    assert (saved.auto_poll, saved.poll_interval_secs) == (True, 86400)
    # New-grad roles come from the job type (SimplifyJobs' new-grad list is
    # fetched whenever "New grad" is ticked), not from a separate repo entry.
    assert saved.github_repos == ["https://github.com/me/jobs"]
    f.schedule_var.set("Manual only")
    f.save()
    assert AppConfig.load().auto_poll is False


def test_find_jobs_now_runs_one_search_whatever_the_schedule(app, monkeypatch):
    from ajap import sources
    calls = []

    class FakePoller:
        def __init__(self, cfg=None, **_kw):
            self.cfg = cfg

        def poll_once(self, store):
            calls.append(store)
            return {"new_queued": 3, "new_filtered": 9, "errors": [],
                    "by_source": {"simplify": {"queued": 3, "filtered": 9}},
                    "counts": {}}

    monkeypatch.setattr(sources, "Poller", FakePoller)
    assert app.cfg.auto_poll is False
    f = app.screens["find"]
    f.find_now()
    assert str(f.find_btn.cget("state")) == "disabled"
    deadline = time.time() + 5
    while app.find_busy and time.time() < deadline:
        drain(app)
        time.sleep(0.01)
    assert len(calls) == 1
    text = f.results.cget("text")
    assert "3 new jobs queued" in text and "SimplifyJobs" in text
    assert str(f.find_btn.cget("state")) == "normal"


# ------------------------------------------------------------------ profile

def test_profile_edits_save_and_custom_fields_come_and_go(app, monkeypatch):
    from ajap.gui.screens import profile
    p = app.screens["profile"]
    p.vars["full_name"].set("  Ada Lovelace ")
    assert p.unsaved()
    p.save()
    assert app.store.profile_all()["full_name"] == "Ada Lovelace"
    assert not p.unsaved()
    p.new_key.set("Shirt size")
    p.new_value.set("M")
    p.add_field()
    assert app.store.profile_all()["shirt_size"] == "M"
    monkeypatch.setattr(profile.messagebox, "askyesno", lambda *a, **k: True)
    p.remove_field("shirt_size")
    assert "shirt_size" not in app.store.profile_all()


def test_uploading_a_resume_replaces_the_old_one(app, tmp_path, monkeypatch):
    from ajap.gui.screens import profile
    monkeypatch.setattr(profile.messagebox, "askyesno", lambda *a, **k: True)
    p = app.screens["profile"]
    for name in ("old.pdf", "new.pdf"):
        path = tmp_path / name
        path.write_bytes(b"%PDF")
        p.upload("resume", str(path))
    resumes = [d for d in app.store.docs() if d["kind"] == "resume"]
    assert [d["label"] for d in resumes] == ["new.pdf"]


def test_extra_context_is_added_listed_and_removed(app, tmp_path):
    p = app.screens["profile"]
    app.cfg.data_dir = str(tmp_path / "person")
    good = tmp_path / "saved.txt"
    good.write_text("Tell us about a time you led a team.\n\n"
                    + "I captained the robotics team of twelve. " * 10)
    doc = p.add_context(str(good))
    assert doc and doc["words"] > 50
    assert "1 document" in p.context_note.cget("text")
    assert app.store.docs() == []        # never an uploadable document
    scan = tmp_path / "scan.pdf"
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(612, 792)
    with open(scan, "wb") as fh:
        writer.write(fh)
    assert p.add_context(str(scan))["warning"]
    assert "no extractable text" in p.context_note.cget("text")
    p.context.tree.selection_set([str(doc["id"])])
    p.remove_context()
    assert [d["label"] for d in app.store.context_docs()] == ["scan.pdf"]


def test_import_overwrites_from_profile_json(app, monkeypatch, tmp_path):
    from ajap import profile_file
    from ajap.gui.screens import profile
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({"personal": {"full_name": "From File",
                                             "email": "f@f.f"}}))
    monkeypatch.setattr(profile_file, "default_path",
                        lambda asset_dir=None: str(path))
    monkeypatch.setattr(profile.messagebox, "askyesno", lambda *a, **k: True)
    p = app.screens["profile"]
    p.vars["full_name"].set("Typed but unsaved")
    p.import_file()
    assert app.store.profile_all()["full_name"] == "From File"
    assert p.vars["full_name"].get() == "From File"


# ------------------------------------------------------------------ answers

def test_saved_answers_and_accounts_are_editable(app, monkeypatch):
    from ajap.gui.screens import answers
    a = app.screens["answers"]
    a.qa_q.set("Are you 18 or older?")
    a.qa_a.insert("1.0", "Yes")
    a.qa_save()
    assert app.store.qa_lookup("Are you 18 or older?") == "Yes"
    a.qa_delete()
    assert app.store.qa_all() == []

    app.store.get_or_create_credentials("greenhouse.io", "a@b.c")
    a.refresh()
    a.acct_table.tree.selection_set("greenhouse.io")
    a.reveal()
    password = app.store.get_credentials("greenhouse.io")["password"]
    assert password in a.password_label.cget("text")
    monkeypatch.setattr(answers.messagebox, "askyesno", lambda *a, **k: True)
    a.delete_account()
    assert app.store.all_credentials() == []


# ------------------------------------------------------------------ services

def test_ports_already_taken_show_banners_not_a_crash(root, tmp_path,
                                                      monkeypatch):
    import socket
    from ajap import webreview
    from ajap.gui import readiness
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "ajap.db"))
    monkeypatch.setattr(config, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(readiness, "slow_checks", lambda cfg: [])
    taken = []
    for _ in range(2):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        taken.append(sock)
    try:
        cfg = AppConfig(auto_poll=False, autofill_port=taken[0].getsockname()[1],
                        review_port=taken[1].getsockname()[1],
                        review_password_hash=webreview.hash_password("x" * 8))
        store = Store(str(tmp_path / "ajap.db"))
        app = app_mod.App(root, store=store, cfg=cfg, services=True)
        assert app.bridge is None and app.bridge_error
        assert app.review_server is None
        assert {"bridge", "review"} <= set(app.banners.keys())
        app.close(force=True)
        store.close()
    finally:
        for sock in taken:
            sock.close()


# ------------------------------------------------------------ setup wizard

def test_first_launch_opens_setup_and_finishing_opens_home(app, root):
    from ajap.gui.screens import setup
    assert app.active == "setup"                  # empty profile, no flag
    wizard = app.screens["setup"]
    for _ in range(len(wizard.steps) - 1):
        wizard.skip() if wizard.step else wizard.next()
    assert wizard.next_btn.cget("text") == "Go to Home"
    wizard.next()
    assert app.active == "home"
    assert app.store.meta_get(setup.SETUP_FLAG) == "1"
    assert setup.needs_setup(app.store)          # still no profile at all
    app.store.profile_set("full_name", "A B")
    assert not setup.needs_setup(app.store)
    instance = app_mod.App(root, store=app.store, cfg=app.cfg,
                           services=False)
    assert instance.active == "home"              # set up: straight to Home


@pytest.mark.parametrize("size", [app_mod.MIN_SIZE, (1470, 900)])
def test_every_setup_step_fits(app, root, size):
    root.geometry("%dx%d" % size)
    settle(root, 10)
    wizard = app.screens["setup"]
    problems = {}
    for step in range(len(wizard.steps)):
        wizard.step = step
        bad = _clipped(app, "setup")
        # The Back / Next bar stays on screen; the step scrolls instead.
        bottom = root.winfo_rooty() + root.winfo_height()
        button = wizard.next_btn
        if button.winfo_rooty() + button.winfo_height() > bottom:
            bad.append(("below the window", "Next"))
        if bad:
            problems[wizard.steps[step][0]] = bad
    assert problems == {}


def test_setup_steps_save_profile_and_settings(app, monkeypatch, tmp_path):
    from ajap import webreview
    wizard = app.screens["setup"]
    app.run_setup()
    wizard.next()                                         # welcome
    wizard.vars["first_name"].set("Ada")
    wizard.vars["last_name"].set("Lovelace")
    wizard.vars["email"].set("not-an-email")
    wizard.next()
    assert wizard.step == 1 and "email" in wizard.message.cget("text")
    wizard.vars["email"].set("ada@example.com")
    wizard.vars["pronouns"].set("she/her")
    wizard.next()
    profile = app.store.profile_all()
    assert (profile["full_name"], profile["pronouns"]) == ("Ada Lovelace",
                                                           "she/her")
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")
    wizard.choose_document("resume", str(resume))          # resume step
    assert [d["label"] for d in app.store.docs()] == ["resume.pdf"]
    wizard.next()
    wizard.type_vars["coop"].set(False)                    # jobs step
    wizard.vars["needs_sponsorship"].set("Yes")
    wizard.order_var.set("job_type")
    wizard.next()
    saved = AppConfig.load()
    assert saved.job_types == ["internship", "new_grad"]
    assert saved.queue_order == "job_type" and saved.skip_citizens_only
    assert app.store.profile_all()["needs_sponsorship"] == "Yes"
    wizard.vars["start_date"].set("June 1, 2027")          # answers step
    wizard.next()
    profile = app.store.profile_all()
    assert profile["start_date"] == "June 1, 2027"
    assert profile["non_compete"] == "No" and profile["over_18"] == "Yes"
    wizard.vars["max_per_hour"].set("lots")                # submitting step
    wizard.next()
    assert wizard.step == 5 and "whole number" in wizard.message.cget("text")
    wizard.vars["max_per_hour"].set("4")
    wizard.policy_var.set("pause")
    wizard.next()
    saved = AppConfig.load()
    assert (saved.max_per_hour, saved.held_tab_policy) == (4, "pause")
    wizard.vars["password"].set("short")                   # phone step
    wizard.next()
    assert wizard.step == 6 and "8" in wizard.message.cget("text")
    wizard.vars["password"].set("long enough pw")
    wizard.vars["smtp_user"].set("ada@gmail.com")
    wizard.email_mode.set("when_waiting")
    wizard.next()
    saved = AppConfig.load()
    assert webreview.verify_password("long enough pw",
                                     saved.review_password_hash)
    assert (saved.smtp_user, saved.email_mode) == ("ada@gmail.com",
                                                   "when_waiting")
    wizard.next()                                          # done
    assert app.active == "home"


def test_setup_imports_the_profile_file(app, monkeypatch, tmp_path):
    from ajap import profile_file
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({"personal": {"first_name": "File",
                                             "pronouns": "they/them"}}))
    monkeypatch.setattr(profile_file, "default_path",
                        lambda asset_dir=None: str(path))
    wizard = app.screens["setup"]
    app.run_setup()
    wizard.next()
    wizard.import_profile()
    assert wizard.vars["first_name"].get() == "File"
    assert wizard.vars["pronouns"].get() == "they/them"


def test_settings_can_run_setup_again(app):
    app.show("settings")
    button = [c for c in walk(app.screens["settings"])
              if isinstance(c, ttk.Button)
              and c.cget("text") == "Run setup again"][0]
    button.invoke()
    assert app.active == "setup" and app.screens["setup"].step == 0


# ------------------------------------------- setup <-> the other screens

def _setup_step(app, short):
    """Open the wizard at the step called `short` (e.g. "Jobs")."""
    wizard = app.screens["setup"]
    app.run_setup()
    wizard.step = [s[0] for s in wizard.steps].index(short)
    wizard._render()
    return wizard


def test_setup_saves_show_on_every_screen_without_a_restart(app,
                                                            monkeypatch):
    monkeypatch.setattr(app, "reapply_filters", lambda *a, **k: None)
    for name in ("profile", "settings", "find", "home", "queue"):
        app.show(name)                    # built and shown with the old values
    wizard = _setup_step(app, "You")
    wizard.vars["first_name"].set("Ada")
    wizard.vars["city"].set("London")
    wizard.next()
    wizard.next()                                             # resume
    wizard.type_vars["coop"].set(False)                       # jobs
    wizard.vars["needs_sponsorship"].set("Yes")
    wizard.vars["location_preference"].set("Anywhere")
    wizard.us_first.set(not app.cfg.us_first)
    wizard.order_var.set("job_type")
    wizard.next()
    wizard.vars["start_date"].set("June 2027")                # answers
    wizard.next()
    wizard.mode_var.set("auto")                               # submitting
    wizard.vars["max_per_hour"].set("5")
    wizard.vars["max_held_tabs"].set("9")
    wizard.policy_var.set("pause")
    wizard.awake_var.set(not app.cfg.keep_awake)
    wizard.next()
    wizard.vars["smtp_user"].set("ada@gmail.com")             # phone
    wizard.vars["smtp_password"].set("app pass")
    wizard.email_on.set(True)
    wizard.email_mode.set("when_waiting")
    wizard.next()
    assert app.unsaved() == []            # nothing looks edited-but-unsaved

    app.show("profile")
    p = app.screens["profile"]
    for key, value in (("first_name", "Ada"), ("full_name", "Ada"),
                       ("city", "London"), ("needs_sponsorship", "Yes"),
                       ("location_preference", "Anywhere"),
                       ("start_date", "June 2027"), ("over_18", "Yes")):
        assert p.vars[key].get() == value, key
    assert not p.unsaved()

    app.show("settings")
    get = {a: f[1] for a, f in app.screens["settings"].form.fields.items()}
    assert get["queue_order"]() == "job_type"
    assert (get["max_held_tabs"](), get["held_tab_policy"]()) == ("9",
                                                                  "pause")
    assert get["keep_awake"]() == app.cfg.keep_awake
    assert (get["smtp_user"](), get["smtp_password"](),
            get["email_enabled"](), get["email_mode"]()) == (
        "ada@gmail.com", "app pass", True, "when_waiting")
    assert not app.screens["settings"].unsaved()

    app.show("find")
    f = app.screens["find"]
    assert not f.type_vars["coop"].get() and f.type_vars["internship"].get()
    get = {a: g[1] for a, g in f.form.fields.items()}
    assert get["us_first"]() == app.cfg.us_first
    assert get["skip_citizens_only"]() is True    # from needs sponsorship
    assert not f.unsaved()

    app.show("home")
    assert app.screens["home"].mode_var.get() == "auto"
    app.show("queue")
    assert app.screens["queue"].hour_var.get() == "5"


def test_saving_settings_never_undoes_what_setup_saved(app):
    s = app.screens["settings"]
    app.show("settings")
    s.form.fields["answers_model"][2]("typed here")      # not saved yet
    wizard = _setup_step(app, "Jobs")
    wizard.order_var.set("job_type")
    wizard.next()
    assert s.save()                   # e.g. Cmd-S before Settings redrew
    saved = AppConfig.load()
    assert (saved.queue_order, saved.answers_model) == ("job_type",
                                                         "typed here")
    wizard = _setup_step(app, "Phone")
    wizard.email_mode.set("when_waiting")
    wizard.next()
    s.form.fields["answers_model"][2]("typed again")
    app.show("settings")              # shows setup's change, keeps the edit
    assert s.form.fields["email_mode"][1]() == "when_waiting"
    assert s.form.fields["answers_model"][1]() == "typed again"
    assert s.unsaved()


def test_profile_keeps_unsaved_edits_when_it_reloads(app):
    p = app.screens["profile"]
    app.show("profile")
    p.vars["school"].set("Typed, not saved")
    app.store.profile_set_many({"city": "Paris", "school": "Saved elsewhere",
                                "shirt_size": "M"})
    app.show("profile")
    assert p.vars["city"].get() == "Paris"
    assert p.vars["school"].get() == "Typed, not saved"
    assert p.vars["shirt_size"].get() == "M"        # a new field is drawn
    assert p.edits() == {"school": "Typed, not saved"}


def test_edits_on_profile_and_settings_show_when_setup_runs_again(app,
                                                                   monkeypatch):
    monkeypatch.setattr(app, "reapply_filters", lambda *a, **k: None)
    p = app.screens["profile"]
    app.show("profile")
    p.vars["first_name"].set("Grace")
    p.vars["how_did_you_hear"].set("Career fair")
    p.vars["needs_sponsorship"].set("Yes")
    p.save()
    app.show("settings")
    fields = app.screens["settings"].form.fields
    fields["max_held_tabs"][2]("7")
    fields["smtp_user"][2]("grace@gmail.com")
    assert app.screens["settings"].save()
    app.show("find")
    f = app.screens["find"]
    f.season_vars["Fall 2027"].set(True)
    f.save()
    queue = app.screens["queue"]
    app.show("queue")
    queue.hour_var.set("3")
    queue.save_pace()

    wizard = _setup_step(app, "You")
    assert wizard.vars["first_name"].get() == "Grace"
    wizard = _setup_step(app, "Jobs")
    assert wizard.vars["needs_sponsorship"].get() == "Yes"
    assert wizard.season_vars["Fall 2027"].get()
    wizard = _setup_step(app, "Answers")
    assert wizard.vars["how_did_you_hear"].get() == "Career fair"
    wizard = _setup_step(app, "Submitting")
    assert wizard.vars["max_held_tabs"].get() == "7"
    assert wizard.vars["max_per_hour"].get() == "3"
    wizard = _setup_step(app, "Phone")
    assert wizard.vars["smtp_user"].get() == "grace@gmail.com"


def test_setup_keeps_full_name_in_step_with_a_new_name(app):
    app.store.profile_set_many({"first_name": "Ada", "last_name": "Byron",
                                "full_name": "Ada Byron"})
    wizard = _setup_step(app, "You")
    wizard.vars["last_name"].set("Lovelace")
    wizard.next()
    assert app.store.profile_all()["full_name"] == "Ada Lovelace"
    app.store.profile_set("full_name", "Augusta Ada King")   # typed on Profile
    wizard = _setup_step(app, "You")
    wizard.vars["first_name"].set("Augusta")
    wizard.next()
    assert app.store.profile_all()["full_name"] == "Augusta Ada King"


def test_background_refresh_keeps_what_is_typed_in_setup(app):
    wizard = _setup_step(app, "Answers")
    wizard.vars["start_date"].set("typing…")
    for screen in app.screens.values():   # as after re-applying filters
        screen.refresh()
    assert wizard.vars["start_date"].get() == "typing…"


@pytest.mark.parametrize("where", ["profile", "setup"])
def test_importing_profile_json_updates_filters_and_screens(
        app, monkeypatch, tmp_path, where):
    from ajap import profile_file
    from ajap.gui.screens import profile
    monkeypatch.setattr(app, "reapply_filters", lambda *a, **k: None)
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({
        "personal": {"first_name": "File", "city": "Oslo"},
        "work_authorization": {"needs_sponsorship": "Yes"}}))
    monkeypatch.setattr(profile_file, "default_path",
                        lambda asset_dir=None: str(path))
    monkeypatch.setattr(profile.messagebox, "askyesno", lambda *a, **k: True)
    app.show("profile")
    app.show("find")
    if where == "profile":
        app.screens["profile"].import_file()
    else:
        _setup_step(app, "You").import_profile()
    assert app.cfg.skip_citizens_only is True
    assert AppConfig.load().skip_citizens_only is True
    app.show("profile")
    assert app.screens["profile"].vars["city"].get() == "Oslo"
    assert app.screens["profile"].vars["needs_sponsorship"].get() == "Yes"
    app.show("find")
    assert app.screens["find"].form.fields["skip_citizens_only"][1]() is True


# ------------------------------------------------------------ wave 2 misc

def test_profile_has_default_answers_and_pronouns(app):
    p = app.screens["profile"]
    for key in ("pronouns", "start_date", "how_did_you_hear", "non_compete"):
        assert key in p.vars
    p.vars["how_did_you_hear"].set("Job board")
    p.save()
    assert app.store.profile_all()["how_did_you_hear"] == "Job board"


def test_profile_sponsorship_skips_citizen_only_jobs(app, monkeypatch):
    calls = []
    monkeypatch.setattr(app, "reapply_filters", lambda: calls.append(1))
    p = app.screens["profile"]
    p.vars["needs_sponsorship"].set("Yes")
    p.save()
    assert AppConfig.load().skip_citizens_only is True and calls
    p.vars["needs_sponsorship"].set("No")
    p.save()
    assert AppConfig.load().skip_citizens_only is False


def test_old_recaps_are_purged_at_launch_and_daily(root, tmp_path,
                                                   monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATH", str(tmp_path / "config.json"))
    store = Store(str(tmp_path / "ajap.db"))
    calls = []
    store.purge_old_recaps = lambda days: calls.append(days) or 0
    cfg = AppConfig(enable_autofill_bridge=False, auto_poll=False,
                    recap_retention_days=3)
    instance = app_mod.App(root, store=store, cfg=cfg, services=False)
    assert calls == [3]
    instance._periodic()
    assert calls == [3]                         # not again within the day
    instance._last_purge -= app_mod.PURGE_EVERY_SECS
    instance._periodic()
    assert calls == [3, 3]
    store.close()


def test_the_queue_follows_the_configured_order(app):
    old = listing("old", posted_at="2026-09-01")
    new = listing("new", posted_at="2026-09-20")
    for row in (old, new):
        app.store.upsert_listing(row, "queued")
    app.cfg.queue_order = "newest"
    q = app.screens["queue"]
    app.show("queue")
    newest = list(q.table.tree.get_children())
    app.cfg.queue_order = "found"
    q.refresh()
    assert list(q.table.tree.get_children()) == ["old", "new"]
    assert newest == [r["id"] for r in app.store.queued_in_order(
        order="newest")]


# ------------------------------------------------------------ review wave 2

def seed_groups(store):
    """One application in every review group."""
    seed_review(store)                      # a: pending, b: CAPTCHA
    for lid, state in (("ch", "changes_requested"), ("ap", "approved"),
                       ("sub", "submitted")):
        store.upsert_listing(listing(lid), "awaiting_approval")
        store.save_application(lid, review_state=state,
                               submitted_at=time.time()
                               if state == "submitted" else None)
    store.upsert_listing(listing("lt"), "needs_review", reason="Verify email")
    store.add_review_item("lt", "Enter the code we emailed", kind="verify")
    store.save_application("lt", presence="later")


def test_review_groups_match_the_web_page(app):
    seed_groups(app.store)
    r = app.screens["review"]
    app.show("review")
    tree = r.list.tree
    assert list(tree.get_children()) == [
        "group:review", "group:at_mac", "group:changes", "group:approved",
        "group:later", "group:submitted"]
    assert r.entry_ids("later") == ["lt"]
    assert tree.set("sub", "badge") == "Submitted"
    tree.selection_set("sub")
    r._select()
    assert str(r.primary.cget("state")) == "disabled"      # read-only
    assert str(r.cover.cget("state")) == "disabled"
    tree.selection_set("group:changes")                    # a heading
    r._select()
    assert r.selected == "sub"


def test_remember_saves_to_qa_only_when_ticked(app):
    seed_review(app.store)
    r = app.screens["review"]
    app.show("review")
    tree = r.answer_table.tree
    assert tree.set("0", "remember") == "☐"                # flagged: toggle
    assert tree.set("1", "remember") == ""                 # profile: none
    assert r.toggle_remember(1) is False
    r.answers[0].update(value="Robots", source="user", flagged=False)
    r.save_edits()
    assert app.store.qa_lookup("Why us?") is None          # edit alone
    assert r.toggle_remember(0) is True
    r.approve()
    saved = app.store.application("a")
    assert saved["answers"][0]["remember"] is True
    assert app.store.qa_lookup("Why us?") == "Robots"


def test_answers_show_their_page_and_the_badge_legend(app):
    seed_review(app.store)
    app.store.set_answers("a", [{"label": "Why us?", "value": "x",
                                 "source": "model", "flagged": True,
                                 "field": {"index": 3, "page": 2}}])
    r = app.screens["review"]
    app.show("review")
    assert r.answer_table.tree.set("0", "label") == "p.2 · Why us?"
    assert r.answer_table.tree.set("0", "source") == "AI-written"
    labels = [str(c.cget("text")) for c in walk(r.body)
              if isinstance(c, ttk.Label)]
    assert any("Saved answer:" in t and "Closest match:" in t
               for t in labels)


def test_needs_you_at_the_mac_later_and_pick_it_up(app):
    seed_review(app.store)
    r = app.screens["review"]
    app.show("review")
    r.list.tree.selection_set("b")
    r._select()
    buttons = [c.cget("text") for c in walk(r.body)
               if isinstance(c, ttk.Button)]
    assert "I'm at the Mac now" in buttons
    assert "Not now — come back later" in buttons
    r.at_mac()
    assert app.store.application("b")["presence"] == "at_mac"
    r.later()
    assert app.store.application("b")["presence"] == "later"
    assert r.entry_ids("later") == ["b"]
    r.list.tree.selection_set("b")
    r._select()
    assert r.primary.cget("text") == "Pick it up"
    r.primary_action()
    assert app.store.application("b")["presence"] == ""
    assert app.store.get_listing("b")["status"] == "queued"
    assert queue_of(app.store)[0] == "b"


def test_pick_it_up_resumes_through_the_controller_when_running(app):
    seed_review(app.store)
    app.store.save_application("b", presence="later")
    resumed = []
    app.fake.resume_application = resumed.append
    app.controller, app.fake.is_running = app.fake, True
    r = app.screens["review"]
    app.show("review")
    r.list.tree.selection_set("b")
    r._select()
    r.pick_up()
    assert resumed == ["b"]
    assert app.store.application("b")["presence"] == ""


def test_continue_resolves_the_blocker(app):
    seed_review(app.store)
    r = app.screens["review"]
    app.show("review")
    r.list.tree.selection_set("b")
    r._select()
    r.continue_job()
    kinds = [i["kind"] for i in app.store.review_items("b",
                                                       unresolved_only=True)]
    assert "captcha" not in kinds


@pytest.mark.parametrize("size", [app_mod.MIN_SIZE, (1470, 900)])
def test_review_fits_for_every_group(app, root, size):
    seed_groups(app.store)
    root.geometry("%dx%d" % size)
    settle(root, 10)
    r = app.screens["review"]
    app.show("review")
    problems = {}
    for lid in ("a", "b", "ch", "ap", "lt", "sub"):
        r.list.tree.selection_set(lid)
        r._select()
        bad = _clipped(app, "review")
        if bad:
            problems[lid] = bad
    assert problems == {}


def test_wrapped_label_settles_instead_of_oscillating(root):
    """A container that flips between two widths must not freeze the window:
    the label keeps the narrower wrap instead of chasing it forever."""
    frame = ttk.Frame(root)
    label = w.wrap(ttk.Label(frame, text="words " * 40), frame, pad=0)
    seen = []
    for width in (600, 640, 600, 640, 600, 640, 600, 640):
        frame.event_generate("<Configure>", width=width, height=100)
        seen.append(int(str(label.cget("wraplength"))))
    # It may follow the first change or two, then must hold still.
    assert len(set(seen[3:])) == 1 and seen[-1] == 600, seen


# ------------------------------------------------- UI audit regressions (Tk 9)

def test_trackpad_scrolls_the_page(app, root):
    """Tk 9 trackpads send <TouchpadScroll>, never <MouseWheel>: without a
    handler no page in the window could be scrolled with a trackpad."""
    root.geometry("%dx%d" % app_mod.MIN_SIZE)
    app.show("settings")
    settle(root, 10)
    scroll = next(x for x in _walk(app.screens["settings"])
                  if isinstance(x, w.ScrollFrame))
    assert scroll.overflowing()
    scroll.canvas.yview_moveto(0)
    event = types.SimpleNamespace(widget=scroll.body,
                                  delta=(0 << 16) | ((-60) & 0xFFFF))
    for _ in range(5):
        assert app._on_touchpad(event) == "break"
    assert scroll.canvas.yview()[0] > 0


def _walk(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _walk(child)


def test_find_is_not_marked_unsaved_when_nothing_changed(app, root):
    """Showing Find used to say "Unsaved changes" straight away: loading the
    seasons box fired its trace."""
    f = app.screens["find"]
    app.show("find")
    settle(root)
    f.refresh()
    assert f.savebar.status.cget("text") == ""
    assert app.unsaved() == []
    f.type_vars["coop"].set(not f.type_vars["coop"].get())
    f._changed()
    assert f.savebar.status.cget("text") == "Unsaved changes"


def test_queue_buttons_answer_even_with_nothing_selected(app, root):
    q = app.screens["queue"]
    app.show("queue")
    settle(root)
    assert q.detail_title.cget("text") == "The queue is empty"
    q.open_posting()
    assert q.message.cget("text") == "Select a job first."
    app.store.upsert_listing(listing("q1"), "queued")
    q.refresh()
    assert q.detail_title.cget("text") == "Nothing selected"
    q.search_var.set("no such company")
    q._filter_changed()
    assert "match" in q.detail_title.cget("text")


def test_answers_delete_without_a_question_says_so(app, root):
    a = app.screens["answers"]
    app.show("answers")
    settle(root)
    a.qa_delete()
    assert "Select" in a.qa_msg.cget("text")
    assert "None yet" in a.qa_count.cget("text")


def test_card_labels_do_not_take_half_the_width(app, root):
    """Card bodies stretch column 0 by default; forms with a label column
    must not, or the fields get half the card (and Home's run card put its
    status in the middle of nowhere)."""
    home = app.screens["home"]
    assert home.run_btn.master.grid_columnconfigure(0)["weight"] == 0
    profile = app.screens["profile"]
    card_body = next(x for x in _walk(profile.fields_col)
                     if isinstance(x, ttk.Entry)).master
    assert card_body.grid_columnconfigure(0)["weight"] == 0


def test_scrollbars_have_no_arrow_buttons(app):
    layout = str(ttk.Style(app.root).layout("Vertical.TScrollbar"))
    assert "arrow" not in layout and "thumb" in layout


def test_skip_job_closes_the_tab_off_the_tk_thread(app, root, monkeypatch):
    """dismiss() closes the job's browser tab through AppleScript, which can
    take seconds: the window must not freeze meanwhile."""
    from ajap.gui.screens import review
    seed_review(app.store)
    monkeypatch.setattr(review.messagebox, "askyesno", lambda *a, **k: True)
    calls = []

    class SlowController(FakeController):
        def dismiss(self, listing_id):
            time.sleep(0.4)
            calls.append(listing_id)
            app.store_factory().set_status(listing_id, "skipped")

    app.controller = SlowController()
    r = app.screens["review"]
    app.show("review")
    r.list.tree.selection_set("a")
    r._select()
    began = time.monotonic()
    r.skip_job()
    assert time.monotonic() - began < 0.3
    assert str(r.primary.cget("state")) == "disabled"
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)
    drain(app)
    assert calls == ["a"]
    assert "a" not in r.entry_ids()
