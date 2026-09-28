"""The GUI's pure logic: wording, parsing, readiness, settings coverage.

None of this needs a display, so it runs everywhere — including the parts
most worth pinning down, like what each controller event says to a person.
"""
from __future__ import annotations

import dataclasses
import importlib
import os

import pytest

from ajap.config import AppConfig
from ajap.gui import readiness, util


# ------------------------------------------------------------------ parsing

def test_parse_links_takes_urls_and_reports_the_rest():
    urls, rejected = util.parse_links(
        "https://a.com/job1\n  https://b.com/job2 , not-a-link\n"
        "https://a.com/job1\nftp://c.com/x")
    assert urls == ["https://a.com/job1", "https://b.com/job2"]
    assert rejected == ["not-a-link", "ftp://c.com/x"]


def test_parse_links_on_empty_input_and_wrapping_punctuation():
    assert util.parse_links("  \n ") == ([], [])
    urls, _ = util.parse_links('<https://a.com/x> "https://b.com/y"')
    assert urls == ["https://a.com/x", "https://b.com/y"]


@pytest.mark.parametrize("seconds,expected", [
    (18000, "5h"), (17880, "4h 58m"), (600, "10m"), (45, "45s"), (None, "?"),
])
def test_fmt_duration(seconds, expected):
    assert util.fmt_duration(seconds) == expected


def test_pace_text_names_limits_and_no_limit():
    assert util.pace_text(3, 10, 12, 40) == (
        "3 of 10 in the last hour · 12 of 40 in the last 24 h")
    assert "no limit" in util.pace_text(3, 0, 12, 40)


@pytest.mark.parametrize("auto,secs,label", [
    (False, 18000, "Manual only"), (True, 3600, "Every hour"),
    (True, 18000, "Every 5 hours"), (True, 86400, "Once a day"),
    (True, 20000, "Every 5 hours"),        # an odd saved value: nearest entry
])
def test_schedule_round_trips(auto, secs, label):
    assert util.schedule_label(auto, secs) == label
    auto_back, secs_back = util.schedule_value(label)
    assert auto_back == auto
    if auto:
        assert secs_back == dict(util.SCHEDULES)[label]


def test_labels_for_codes():
    assert util.job_type_label("new_grad") == "New grad"
    assert util.job_type_label("") == "—"
    assert util.source_label("ats:greenhouse") == "Greenhouse"
    assert util.source_label("github:SimplifyJobs/New-Grad") == \
        "GitHub: New-Grad"
    assert util.humanize("phone_country_code") == "Phone country code"


# ------------------------------------------------------------------ events

CONTRACT_EVENTS = ["started", "stopped", "paused", "resumed", "applying",
                   "filled", "awaiting_approval", "submitting", "submitted",
                   "submit_failed", "needs_review", "pace_wait", "error"]


@pytest.mark.parametrize("etype", CONTRACT_EVENTS)
def test_every_contract_event_reads_as_a_sentence(etype):
    event = {"type": etype, "listing_id": "x", "company": "Acme",
             "title": "SWE Intern", "until": 1_700_000_000, "error": "boom"}
    text = util.describe_event(event)
    assert text and text[0].isupper()
    assert etype not in text          # never the raw event name


def test_event_wording_uses_the_job():
    text = util.describe_event({"type": "applying", "company": "Acme",
                                "title": "SWE Intern"})
    assert text == "Applying to SWE Intern at Acme."
    assert "Review" in util.describe_event(
        {"type": "awaiting_approval", "company": "Acme"})


def test_log_events_pass_their_message_and_unknown_ones_are_quiet():
    assert util.describe_event({"type": "log", "message": "Signed in."}) == \
        "Signed in."
    assert util.describe_event({"type": "qa_hit"}) is None


def test_old_event_shapes_still_read():
    event = {"type": "application_start",
             "listing": {"id": "a", "company": "Acme", "title": "Intern"}}
    assert util.event_type(event) == "applying"
    assert util.event_job(event) == ("a", "Acme", "Intern")


# ------------------------------------------------------------ settings reach

def test_every_setting_is_reachable_with_a_human_label():
    """A setting in AppConfig must be on some screen, or hidden on purpose."""
    pytest.importorskip("tkinter")
    settings = importlib.import_module("ajap.gui.screens.settings")
    find = importlib.import_module("ajap.gui.screens.find")
    specs = [f for _t, _w, fields in settings.SECTIONS for f in fields]
    specs += find.SOURCE_FIELDS + find.FILTER_FIELDS
    shown = {f.attr for f in specs}
    every = {f.name for f in dataclasses.fields(AppConfig)}
    covered = shown | set(settings.ELSEWHERE) | settings.INTERNAL
    assert every - covered == set(), "settings nobody can reach"
    assert covered - every == set(), "screens name settings that do not exist"
    assert not shown & set(settings.ELSEWHERE), "a setting on two screens"
    for spec in specs:
        assert "_" not in spec.label, spec.label
        assert spec.label[0].isupper(), spec.label


# ---------------------------------------------------------------- readiness

def test_quick_checks_flag_an_empty_profile_and_missing_resume(store):
    checks = {c.key: c for c in readiness.quick_checks(
        AppConfig(), store, bridge=None, bridge_error="port taken")}
    assert checks["profile"].status == readiness.FAIL
    assert checks["profile"].fix == "profile"
    assert checks["resume"].status == readiness.FAIL
    assert checks["extension"].status == readiness.FAIL
    assert "port taken" in checks["extension"].detail
    assert checks["review"].status == readiness.FAIL   # no password yet
    assert checks["email"].status == readiness.OK      # Messages, by default
    email_off = {c.key: c for c in readiness.quick_checks(
        AppConfig(notify_channel="email"), store, bridge=None)}
    assert email_off["email"].status == readiness.WARN  # optional


def test_quick_checks_pass_when_set_up(store, tmp_path):
    resume = tmp_path / "r.pdf"
    resume.write_bytes(b"%PDF")
    store.profile_set_many({"full_name": "A B", "email": "a@b.c",
                            "phone": "1"})
    store.add_doc("resume", "r.pdf", str(resume))
    cfg = AppConfig(email_enabled=True, smtp_user="me@gmail.com",
                    smtp_password="x", review_password_hash="h")
    bridge = type("B", (), {"port": 38765})()
    checks = {c.key: c.status for c in readiness.quick_checks(cfg, store,
                                                               bridge)}
    assert set(checks.values()) == {readiness.OK}


def test_merge_keeps_order_and_lets_later_results_win():
    a = readiness.Check("model", "M", "pending")
    b = readiness.Check("profile", "P", "ok")
    c = readiness.Check("model", "M", "ok")
    merged = readiness.merge([a, b], [c])
    assert [x.key for x in merged] == ["profile", "model"]
    assert merged[1].status == "ok"


def test_readiness_summary_names_what_to_fix():
    ok = readiness.Check("profile", "Your profile", readiness.OK)
    bad = readiness.Check("browser", "Browser", readiness.FAIL)
    waiting = readiness.Check("model", "AI text (Claude)", "pending")
    assert readiness.summary([ok]) == ("✓ Ready", "Good")
    assert readiness.summary([ok, waiting]) == ("… Checking", "Muted")
    assert readiness.summary([ok, bad, waiting]) == ("✕ 1 to fix: Browser",
                                                     "Bad")


# ------------------------------------------------------------------ people

def test_shared_settings_copy_leaves_personal_and_runtime_fields():
    source = AppConfig(max_per_hour=3, terms=["Summer 2027"],
                       smtp_user="a@gmail.com", browser_app="Chromium",
                       person_id="me", data_dir="/a")
    target = AppConfig(smtp_user="b@gmail.com",
                       browser_app="AJAP Chromium 2", person_id="alex",
                       data_dir="/b")
    util.copy_shared_settings(source, target)
    assert (target.max_per_hour, target.terms) == (3, ["Summer 2027"])
    assert target.terms is not source.terms            # a copy, not shared
    assert (target.smtp_user, target.browser_app) == ("b@gmail.com",
                                                      "AJAP Chromium 2")
    assert (target.person_id, target.data_dir) == ("alex", "/b")


def test_every_personal_setting_is_marked_in_settings():
    from ajap import people
    assert util.PERSON_FIELDS == set(people.PERSON_OWNED.values())
    settings = pytest.importorskip("ajap.gui.screens.settings")
    shown = {spec.attr for _t, _w, fields in settings.SECTIONS
             for spec in fields}
    # Everything personal is either on Settings (with the note) or reached
    # from another screen that works on the selected person.
    assert util.PERSON_FIELDS <= shown | set(settings.ELSEWHERE)


# ------------------------------------------------------------------ headless

def test_the_entry_module_imports_without_a_display():
    ui = importlib.import_module("ajap.ui")
    assert callable(ui.main)
    assert os.path.exists(os.path.join(os.path.dirname(ui.__file__), "gui",
                                       "app.py"))


# ------------------------------------------------------ UI audit regressions

def test_tk9_wheel_deltas_scroll_a_few_lines_not_forty():
    """Tk 8.7+ reports 120 per notch everywhere; a fractional notch (40) is
    one line, not forty (the 8.6 macOS reading)."""
    from ajap.gui import widgets as w
    assert w.wheel_steps(-120, modern=True) == 3
    assert w.wheel_steps(120, modern=True) == -3
    assert w.wheel_steps(40, modern=True) == -1
    assert w.wheel_steps(-12, modern=True) == 1       # tiny, still moves
    assert w.wheel_steps(0, modern=True) == 0
    # Tk 8.6: macOS small deltas, Windows multiples of 120, X11 buttons.
    assert w.wheel_steps(-2, modern=False) == 2
    assert w.wheel_steps(-240, modern=False) == 6
    assert w.wheel_steps(0, num=5) == 3 and w.wheel_steps(0, num=4) == -3
    assert w.wheel_steps("junk") == 0


def test_touchpad_deltas_unpack_like_tk():
    """<TouchpadScroll> packs dx and dy into one %D (tk::PreciseScrollDeltas)."""
    from ajap.gui import widgets as w
    packed = (3 << 16) | ((-30) & 0xFFFF)
    assert w.touchpad_deltas(packed) == (3, -30)
    assert w.touchpad_deltas((-2 << 16) | 25) == (-2, 25)
    assert w.touchpad_deltas(0) == (0, 0)
    assert w.touchpad_deltas(None) == (0, 0)


def test_source_labels_never_show_internal_ids():
    assert util.source_label("simplify_newgrad") == "SimplifyJobs"
    assert util.source_label("ats:workable") == "Workable"
    assert util.source_label("some_new_source") == "Some new source"
    assert util.source_label("") == "—"


def test_disabled_colours_are_distinct_in_both_palettes():
    """A disabled button must not look like an enabled one."""
    from ajap.gui import theme
    for palette in (theme.LIGHT, theme.DARK):
        assert palette["disabled"] not in (palette["text"], palette["muted"])
        assert palette["disabled_bg"] != palette["surface_alt"]


def test_documents_follow_a_data_folder_moved_from_another_mac(tmp_path):
    """people/alex was copied from another Mac: its resume was recorded as
    /Users/<someone else>/..., so readiness said "the file has moved" and
    Start refused, though the file sat in the person's docs/ folder."""
    from ajap.db import Store
    data = tmp_path / "people" / "alex"
    (data / "docs").mkdir(parents=True)
    (data / "docs" / "Resume.pdf").write_bytes(b"%PDF-1.4")
    store = Store(db_path=str(data / "ajap.db"), data_dir=str(data))
    store.add_doc("resume", "Resume.pdf",
                  "/Users/elsewhere/AJAP/data/people/alex/docs/Resume.pdf")
    store.add_doc("other", "Gone.pdf", "/Users/elsewhere/Gone.pdf")
    paths = {d["label"]: d["path"] for d in store.docs()}
    assert paths["Resume.pdf"] == str(data / "docs" / "Resume.pdf")
    assert paths["Gone.pdf"] == "/Users/elsewhere/Gone.pdf"   # left alone
    checks = {c.key: c for c in readiness.quick_checks(AppConfig(), store)}
    assert checks["resume"].status == readiness.OK
    store.close()
