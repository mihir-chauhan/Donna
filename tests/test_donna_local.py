"""Live local-info tools (donna/_cap_local.py): parsing and wiring, offline."""
import datetime as dt

from donna import _cap_local as L
from donna import capabilities


def test_parse_ranges():
    assert L.parse_ranges("11 AM–3 AM") == [(660, 1620)]
    assert L.parse_ranges("7 AM–2 PM5–11 PM") == [(420, 840), (1020, 1380)]
    assert L.parse_ranges("11 AM–2 PM, 5–10 PM") == [(660, 840), (1020, 1320)]
    assert L.parse_ranges("12–11 PM") == [(720, 1380)]
    assert L.parse_ranges("12 PM–1:30 AM") == [(720, 1530)]
    assert L.parse_ranges("Open 24 hours") == [(0, 1440)]
    assert L.parse_ranges("Closed") == []


def test_open_at_spills_past_midnight():
    week = {d: "11 AM–3 AM" for d in L.WEEKDAYS}
    tue_2am = dt.datetime(2026, 9, 29, 2, 0)          # Monday night
    assert L.open_at(week, tue_2am) is True
    assert L.open_at(week, dt.datetime(2026, 9, 29, 4, 0)) is False
    assert L.open_at({d: "11 AM–11 PM" for d in L.WEEKDAYS}, tue_2am) is False
    # Only Monday known: can't say "closed" at 4am Tuesday.
    assert L.open_at({"monday": "10 AM–3 AM"}, tue_2am) is True
    assert L.open_at({"monday": "10 AM–3 AM"}, dt.datetime(2026, 9, 29, 4, 0)) is None
    assert L.open_at({}, tue_2am) is None


def test_parse_open_at_small_hours_roll_forward():
    now = dt.datetime(2026, 9, 28, 19, 30)
    assert L.parse_open_at("2am", now) == dt.datetime(2026, 9, 29, 2, 0)
    assert L.parse_open_at("tonight 2am", now) == dt.datetime(2026, 9, 29, 2, 0)
    assert L.parse_open_at("now", now) == now
    assert L.parse_open_at("", now) is None


def test_target_dates_weekend():
    mon = dt.datetime(2026, 9, 28, 19, 30)
    assert L.target_dates("weekend", mon) == {dt.date(2026, 10, 2), dt.date(2026, 10, 3), dt.date(2026, 10, 4)}
    assert L.target_dates("saturday", mon) == {dt.date(2026, 10, 3)}
    assert L.target_dates("tomorrow", mon) == {dt.date(2026, 9, 29)}
    assert L.target_dates("", mon) is None


def test_geocode_default_needs_no_network():
    assert L.geocode("")[1:] == (39.7990, -89.6440)
    assert L.geocode("near me")[0].startswith("State University")
    assert L.geocode("40.1, -86.5")[1:] == (40.1, -86.5)


def test_clean_directions_skips_mode_tabs():
    page = ("Options\n\n3 min\n\n13 min\n\n4 min\n\nCorner Cafe\n13 min\n2\n\n13 min\n0.6 mile\nvia N Main St"
            "\n\n14 min\n0.6 mile\nvia W Oak St\nExplore nearby X\nstuff")
    out = L._clean_directions(page)
    assert out.startswith("13 min\n0.6 mile\nvia N Main St")
    assert "Explore" not in out
    transit = "10 min\n21 min\n\n21 min\n7:40 PM—8:01 PM\n21\n"
    assert L._clean_directions(transit).startswith("21 min\n7:40")


def test_tools_registered_and_failures_say_unverified(monkeypatch):
    for name in ("get_weather", "places_search", "place_details", "directions"):
        assert name in capabilities.TOOLS

    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(L, "weather", boom)
    out = capabilities.call("alex", "get_weather", {"day": "weekend"})
    assert out.startswith("COULDN'T VERIFY") and "network down" in out


def test_weather_uses_saved_location(monkeypatch):
    seen = {}
    monkeypatch.setattr(capabilities, "get_pref", lambda pid, k, d=None: "Chicago, IL")
    monkeypatch.setattr(L, "weather", lambda loc, days, day: seen.setdefault("loc", loc) or "ok")
    capabilities.call("alex", "get_weather", {})
    assert seen["loc"] == "Chicago, IL"


def test_chat_prompt_requires_live_tools():
    from donna import brain
    assert "LOCAL INFO — LIVE SOURCES ONLY" in brain.PERSONA
    for t in ("get_weather", "places_search", "place_details", "directions", "COULDN'T VERIFY"):
        assert t in brain.PERSONA
