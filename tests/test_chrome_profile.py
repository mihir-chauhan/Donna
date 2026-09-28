"""Each person's jobs open in their own Google Chrome profile."""
from types import SimpleNamespace

from ajap import browser, people


def _capture(monkeypatch):
    calls = []
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser, "supports_extension_flag", lambda app: False)
    monkeypatch.setattr(browser, "_open_mac", lambda cmd, app: calls.append(cmd) or True)
    return calls


def test_open_window_passes_the_persons_profile(monkeypatch):
    calls = _capture(monkeypatch)
    cfg = SimpleNamespace(browser_app="Google Chrome", chrome_profile="Profile 1")
    assert browser.open_window("https://x/1", cfg=cfg, settle_secs=0)
    assert calls == [["open", "-na", "Google Chrome", "--args",
                      "--profile-directory=Profile 1", "--new-window", "https://x/1"]]


def test_open_url_hands_the_profile_to_a_running_chrome(monkeypatch):
    calls = _capture(monkeypatch)
    cfg = SimpleNamespace(browser_app="Google Chrome", chrome_profile="Default")
    assert browser.open_url("https://x/1", cfg=cfg, settle_secs=0, background=True)
    assert calls == [["open", "-g", "-na", "Google Chrome", "--args",
                      "--profile-directory=Default", "https://x/1"]]


def test_no_profile_keeps_the_plain_open(monkeypatch):
    calls = _capture(monkeypatch)
    cfg = SimpleNamespace(browser_app="Google Chrome", chrome_profile="")
    assert browser.open_url("https://x/1", cfg=cfg, settle_secs=0)
    assert calls == [["open", "-a", "Google Chrome", "https://x/1"]]


def test_chrome_profile_is_a_per_person_setting():
    assert people.PERSON_OWNED["chrome_profile"] == "chrome_profile"
    p = people.Person.from_json({"id": "alex", "chrome_profile": "Default"})
    assert p.chrome_profile == "Default"
    assert p.to_json()["chrome_profile"] == "Default"


def test_open_window_can_stay_behind_what_you_are_doing(monkeypatch):
    calls = _capture(monkeypatch)
    cfg = SimpleNamespace(browser_app="Google Chrome", chrome_profile="Profile 1")
    assert browser.open_window("https://x/1", cfg=cfg, settle_secs=0,
                               background=True)
    assert calls[0][:3] == ["open", "-g", "-na"]
