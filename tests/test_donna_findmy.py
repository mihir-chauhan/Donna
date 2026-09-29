"""Live location from Apple Find My (donna/_cap_findmy.py) and its use by the
"near me" tools. Offline: the Accessibility layer is faked."""
import datetime as dt
import types

import pytest

from donna import _cap_findmy as fm
from donna import _cap_local as L
from donna import capabilities

NOW = dt.datetime(2026, 9, 28, 20, 5)

# What Find My on macOS 15 actually exposes (read on Donna's Mac, 2026-09-28).
PAUSED = [
    {"id": "HomeElementCell", "desc": "Me, State University"},
    {"id": "HomeElementCell", "desc": "Alex Rivera, Springfield, IL , Paused, 0 mi"},
    {"id": "", "desc": "Springfield, IL • Paused"},
    {"id": "", "desc": "Alex Rivera"},
    {"id": "", "desc": "Alex Rivera"},
    {"id": "", "desc": "Springfield, IL • Paused"},
]
# Same Mac, after Find My was restarted (the "Paused" above was stale app state).
AFTER_RESTART = [
    {"id": "HomeElementCell", "desc": "Me, State University"},
    {"id": "HomeElementCell", "desc": "Alex Rivera, Springfield, IL , Now, 0 mi"},
    {"id": "", "desc": "Springfield, IL • Now"},
    {"id": "", "desc": "Alex Rivera"},
]
LIVE = [
    {"id": "HomeElementCell", "desc": "Me, State University"},
    {"id": "HomeElementCell", "desc": "Sam Lee, Springfield, IN , 1 hr. ago, 3.2 mi"},
    {"id": "HomeElementCell", "desc": "Alex Rivera, Springfield, IL , 2 min. ago, 0.4 mi"},
    {"id": "", "desc": "Alex Rivera"},
    {"id": "", "desc": "610 University Ave, Springfield, IL • 2 min. ago"},
]


def test_parse_cell():
    assert fm.parse_cell("Alex Rivera, Springfield, IL , Paused, 0 mi") == \
        ("Alex Rivera", "Springfield, IL", "Paused", "0 mi")
    assert fm.parse_cell("Alex, 610 University Ave, Springfield, IL, Now") == \
        ("Alex", "610 University Ave, Springfield, IL", "Now", "")
    assert fm.parse_cell("Me, State University") == ("Me", "", "State University", "")
    assert fm.parse_cell("") == ("", "", "", "")


def test_parse_age():
    assert fm.parse_age("Now", NOW) == 0
    assert fm.parse_age("5 min. ago", NOW) == 5
    assert fm.parse_age("1 min. ago", NOW) == 1
    assert fm.parse_age("1 hr. ago", NOW) == 60
    assert fm.parse_age("3 hours ago", NOW) == 180
    assert fm.parse_age("2 days ago", NOW) == 2880
    assert fm.parse_age("7:50 PM", NOW) == 15
    assert fm.parse_age("Yesterday 9:00 PM", NOW) == 23 * 60 + 5
    assert fm.parse_age("9:00 PM", NOW) == 23 * 60 + 5            # later than now: yesterday
    for no_fix in ("Paused", "No location found", "Location Not Available", "Yesterday", "", "Locating…"):
        assert fm.parse_age(no_fix, NOW) is None, no_fix


def test_parse_subtitle():
    assert fm.parse_subtitle("610 University Ave, Springfield, IL • 2 min. ago") == \
        ("610 University Ave, Springfield, IL", "2 min. ago")
    assert fm.parse_subtitle("Springfield, IL") == ("Springfield, IL", "")


def test_pick_paused_is_not_a_location():
    fix = fm.pick(PAUSED, "Alex Rivera", NOW)
    assert fix.place == "Springfield, IL" and fix.status == "Paused"
    assert fix.age_min is None and not fix.usable and fix.freshness == "no current fix"
    out = fm.describe(fix)
    assert "NO CURRENT LOCATION" in out and "Paused" in out


def test_pick_prefers_the_friends_card_address():
    fix = fm.pick(LIVE, "Alex Rivera", NOW)
    assert fix.place == "610 University Ave, Springfield, IL"
    assert fix.age_min == 2 and fix.usable and fix.freshness == "fresh" and fix.distance == "0.4 mi"
    assert fix.updated_at == NOW - dt.timedelta(minutes=2)
    out = fm.describe(fix)
    assert "610 University Ave" in out and "2 min. ago" in out and "fresh" in out


def test_pick_ignores_another_friends_card():
    texts = LIVE[:3] + [{"id": "", "desc": "Sam Lee"}, {"id": "", "desc": "Springfield, IN • 1 hr. ago"}]
    fix = fm.pick(texts, "Alex Rivera", NOW)
    assert fix.place == "Springfield, IL" and fix.status == "2 min. ago"


def test_pick_missing_person_names_who_is_there():
    with pytest.raises(fm.FindMyError) as e:
        fm.pick(PAUSED, "Sam Lee", NOW)
    assert "Alex Rivera" in str(e.value) and "share their location" in str(e.value)


def test_match_name():
    assert fm.match_name("Alex Rivera", "Alex Rivera")
    assert fm.match_name("Alex Rivera", "Alex")            # contact saved by first name
    assert not fm.match_name("Alex Rivera", "Me")
    assert not fm.match_name("Alex", "Alexa Rao")


def test_stale_fix_not_usable():
    fix = fm.Fix("Alex Rivera", "Chicago, IL", "3 hr. ago", 180, read_at=NOW)
    assert not fix.usable and fix.freshness == "stale"


def test_is_city_only():
    assert fm.is_city_only("Springfield, IL")
    assert fm.is_city_only("Chicago, IL 60601")
    assert not fm.is_city_only("610 University Ave, Springfield, IL")
    assert not fm.is_city_only("State University")


def test_findmy_off_in_tests_by_default():
    assert fm.name_for("alex") == ""


# ------------------------------------------------------------ AX flow, faked
class FakeAS:
    """Minimal ApplicationServices: elements are dicts of AX attributes."""
    def __init__(self, tree, trusted=True, after_press=None):
        self.tree, self.trusted, self.pressed, self.after_press = tree, trusted, [], after_press

    def AXIsProcessTrusted(self):
        return self.trusted

    def AXUIElementCreateApplication(self, pid):
        return self.tree

    def AXUIElementCopyAttributeValue(self, el, key, _):
        return (0, el[key]) if key in el else (-25212, None)

    def AXUIElementPerformAction(self, el, action):
        self.pressed.append(el.get("AXDescription"))
        if el.get("AXRole") == "AXRadioButton":
            el["AXValue"] = "1"
        if el.get("_goes_away"):
            el.clear()
        if self.after_press:
            self.after_press(el)
        return 0


def _tree(people_selected="1", cell="Alex Rivera, Springfield, IL , Now, 0 mi", card=None):
    tab = {"AXRole": "AXRadioButton", "AXDescription": "People", "AXValue": people_selected}
    kids = [tab, {"AXRole": "AXStaticText", "AXIdentifier": "HomeElementCell", "AXDescription": cell}]
    for c in card or []:
        kids.append({"AXRole": "AXStaticText", "AXDescription": c})
    win = {"AXRole": "AXWindow", "AXChildren": [{"AXRole": "AXGroup", "AXChildren": kids}]}
    return {"AXRole": "AXApplication", "AXWindows": [win]}


@pytest.fixture
def fake_ax(monkeypatch):
    monkeypatch.setattr(fm, "_cache", {})
    monkeypatch.setattr(fm, "PRESS_WAIT", 0)
    monkeypatch.setattr(fm.time, "sleep", lambda s: None)
    monkeypatch.setattr(fm, "LOAD_SECS", 0)
    monkeypatch.setattr(fm, "_pid", lambda: 4242)
    monkeypatch.setattr(fm, "_unhide", lambda: None)
    monkeypatch.setattr(fm, "_last_restart", [fm.time.monotonic()])     # just restarted: no restart

    def use(fake):
        monkeypatch.setattr(fm, "_ax", lambda: fake)
        return fake
    return use


def test_lookup_selects_people_tab_and_friend(fake_ax):
    tree = _tree(people_selected="0")
    fake = fake_ax(FakeAS(tree))
    fix = fm.lookup("Alex Rivera")
    assert fake.pressed == ["People", "Alex Rivera, Springfield, IL , Now, 0 mi"]
    assert fix.place == "Springfield, IL" and fix.age_min == 0
    fake.pressed.clear()
    assert fm.lookup("Alex Rivera") is fix and fake.pressed == []      # cached


def test_lookup_reads_card_after_press(fake_ax):
    tree = _tree()

    def show_card(el):
        tree["AXWindows"][0]["AXChildren"][0]["AXChildren"] += [
            {"AXRole": "AXStaticText", "AXDescription": "Alex Rivera"},
            {"AXRole": "AXStaticText", "AXDescription": "40 Oak Ave, Springfield, IL • Now"}]
    fake_ax(FakeAS(tree, after_press=show_card))
    assert fm.lookup("Alex Rivera").place == "40 Oak Ave, Springfield, IL"


def test_lookup_without_permission_says_so(fake_ax):
    fake_ax(FakeAS(_tree(), trusted=False))
    with pytest.raises(fm.FindMyError, match="Accessibility"):
        fm.lookup("Alex Rivera")


def test_lookup_no_window(fake_ax):
    fake_ax(FakeAS({"AXRole": "AXApplication", "AXWindows": []}))
    with pytest.raises(fm.FindMyError, match="no open window"):
        fm.lookup("Alex Rivera")


def test_lookup_starts_find_my_hidden(fake_ax, monkeypatch):
    fake_ax(FakeAS(_tree()))
    pids = iter([None, None, 4242])
    monkeypatch.setattr(fm, "_pid", lambda: next(pids, 4242))
    ran = []
    monkeypatch.setattr(fm.subprocess, "run", lambda cmd, **k: ran.append(cmd))
    fm.lookup("Alex Rivera")
    assert ran == [["open", "-g", "-b", "com.apple.findmy"]]      # no -j: hidden = empty window


# ------------------------------------------------------------ Donna wiring
@pytest.fixture
def findmy_on(monkeypatch):
    monkeypatch.setenv("DONNA_FINDMY", "1")
    prefs = {"location": "State University, Springfield, IL"}
    monkeypatch.setattr(capabilities, "get_pref", lambda pid, k, d=None: prefs.get(k, d))

    def returns(result):
        def lookup(name, refresh=True):
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(fm, "lookup", lookup)
    return returns


def _fix(place, status, age):
    return fm.Fix("Alex Rivera", place, status, age, "0 mi", read_at=NOW)


def test_near_me_uses_live_location(findmy_on, monkeypatch):
    findmy_on(_fix("610 University Ave, Springfield, IL", "Now", 0))
    seen = {}
    monkeypatch.setattr(L, "places_search", lambda q, near, open_at, limit: seen.setdefault("near", near) and "ok")
    out = capabilities.call("alex", "places_search", {"query": "coffee", "near": "near me"})
    assert seen["near"] == "610 University Ave, Springfield, IL"
    assert out.startswith("[Location: live from Find My: 610 University Ave") and out.endswith("ok")


def test_explicit_place_skips_find_my(findmy_on, monkeypatch):
    findmy_on(AssertionError("must not look up"))
    seen = {}
    monkeypatch.setattr(L, "directions", lambda o, d, m: seen.setdefault("o", o) and "route")
    assert capabilities.call("alex", "directions", {"destination": "Walmart", "origin": "Science Hall"}) == "route"
    assert seen["o"] == "Science Hall"


def test_paused_falls_back_to_saved_and_says_so(findmy_on, monkeypatch):
    findmy_on(_fix("Springfield, IL", "Paused", None))
    seen = {}
    monkeypatch.setattr(L, "weather", lambda loc, days, day: seen.setdefault("loc", loc) and "sunny")
    out = capabilities.call("alex", "get_weather", {})
    assert seen["loc"] == "State University, Springfield, IL"
    assert "couldn't get their live location (Find My shows Paused)" in out and out.endswith("sunny")


def test_lookup_error_falls_back_to_saved(findmy_on, monkeypatch):
    findmy_on(fm.FindMyError("Find My isn't running on Donna's Mac and didn't start"))
    seen = {}
    monkeypatch.setattr(L, "weather", lambda loc, days, day: seen.setdefault("loc", loc) and "rain")
    out = capabilities.call("alex", "get_weather", {"day": "today"})
    assert seen["loc"].startswith("State University") and "isn't running" in out


def test_stale_fix_falls_back(findmy_on):
    findmy_on(_fix("Chicago, IL", "5 hr. ago", 300))
    where, note = capabilities._where_note("alex", "")
    assert where.startswith("State University") and "too old" in note


def test_city_only_inside_saved_default_keeps_the_precise_spot(findmy_on):
    findmy_on(_fix("Springfield, IL", "Now", 0))
    where, note = capabilities._where_note("alex", "here")
    assert where.startswith("State University") and "Find My puts them in Springfield, IL" in note
    findmy_on(_fix("Chicago, IL", "Now", 0))
    assert capabilities._where_note("alex", "")[0] == "Chicago, IL"


def test_person_without_find_my_gets_saved_default_silently(findmy_on):
    findmy_on(AssertionError("must not look up"))
    assert capabilities._where_note("sam", "") == ("State University, Springfield, IL", "")


def test_my_location_tool(findmy_on):
    assert "my_location" in capabilities.TOOLS
    findmy_on(_fix("610 University Ave, Springfield, IL", "3 min. ago", 3))
    out = capabilities.call("alex", "my_location", {})
    assert "610 University Ave" in out and "3 min. ago" in out and "Find My" in out
    findmy_on(fm.FindMyError("Donna doesn't have Accessibility permission on its Mac yet"))
    out = capabilities.call("alex", "my_location", {})
    assert out.startswith("COULDN'T CHECK") and "do not guess" in out
    assert "isn't set up" in capabilities.call("sam", "my_location", {})


def test_prompt_and_hot_reload_know_the_tool():
    from donna import brain, hotreload
    assert "my_location" in brain.PERSONA and "my_location" in brain.READ_ONLY
    assert hotreload.FRONT.index("donna._cap_findmy") < hotreload.FRONT.index("donna.capabilities")


def test_lookup_dismisses_onboarding_sheet(fake_ax):
    tree = _tree()
    sheet = {"AXRole": "AXSheet", "AXChildren": [
        {"AXRole": "AXButton", "AXDescription": "Enable Notifications"},
        {"AXRole": "AXButton", "AXDescription": "Not Now", "_goes_away": True}]}
    tree["AXWindows"][0]["AXChildren"].append(sheet)
    fake = fake_ax(FakeAS(tree))
    assert fm.lookup("Alex Rivera").age_min == 0
    assert fake.pressed[0] == "Not Now" and "Enable Notifications" not in fake.pressed


def test_empty_list_says_it_did_not_load():
    with pytest.raises(fm.FindMyError, match="didn't load"):
        fm.pick([{"id": "", "desc": "Get notified when friends share their location"}], "Alex Rivera", NOW)


def test_paused_restarts_find_my_once(fake_ax, monkeypatch):
    tree = _tree(cell="Alex Rivera, Springfield, IL , Paused, 0 mi")
    fake_ax(FakeAS(tree))
    monkeypatch.setattr(fm, "_last_restart", [-1e9])
    restarts = []

    def restart():
        restarts.append(1)
        fm._last_restart[0] = fm.time.monotonic()
        tree["AXWindows"][0]["AXChildren"][0]["AXChildren"][1]["AXDescription"] = \
            "Alex Rivera, Springfield, IL , Now, 0 mi"
        return 4242
    monkeypatch.setattr(fm, "_restart", restart)
    fix = fm.lookup("Alex Rivera")
    assert restarts == [1] and fix.status == "Now" and fix.usable
    # Genuinely paused: restarted at most once per RESTART_EVERY.
    tree["AXWindows"][0]["AXChildren"][0]["AXChildren"][1]["AXDescription"] = \
        "Alex Rivera, Springfield, IL , Paused, 0 mi"
    fm._cache.clear()
    assert fm.lookup("Alex Rivera").age_min is None and restarts == [1]


def test_miles_and_near_mac():
    assert fm.miles("0 mi") == 0 and fm.miles("0.4 mi") == 0.4
    assert round(fm.miles("500 ft"), 3) == 0.095 and fm.miles("Paused") is None
    fix = fm.pick(AFTER_RESTART, "Alex Rivera", NOW)
    assert fix.mac_place == "State University" and fix.near_mac and fix.usable
    assert "the Mac is at State University" in fm.describe(fix)
    assert not fm.pick(LIVE, "Alex Rivera", NOW).near_mac          # 0.4 mi away


def test_city_only_next_to_the_mac_uses_the_macs_place(findmy_on):
    findmy_on(fm.pick(AFTER_RESTART, "Alex Rivera", NOW))
    where, note = capabilities._where_note("alex", "near me")
    assert where == "State University" and "live from Find My" in note and "0 mi" in note
