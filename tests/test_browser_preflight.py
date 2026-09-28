"""A browser that isn't installed must be an error, not silence.

This is a regression test for a real failure: `browser_app` was set to
"Chromium" on a machine with only Chrome. `open -na Chromium` exits non-zero,
the result was discarded, and pressing Start looked identical to working —
nothing opened, nothing logged, every listing marched to a status with no
explanation. Silence is the bug; the browser being absent is just a fact.
"""
from ajap import browser, controller as controller_mod
from ajap.config import AppConfig
from ajap.controller import Controller

from .test_deterministic import FakeBridge, _listing


class FakeRun:
    """Stands in for subprocess.run: fails for anything but the named apps."""

    def __init__(self, installed):
        self.installed = set(installed)
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)

        class Result:
            pass

        result = Result()
        if cmd[0] == "osascript":
            wanted = cmd[-1].split('"')[1]
            result.returncode = 0 if wanted in self.installed else 1
            result.stdout = "com.example.app" if result.returncode == 0 else ""
            result.stderr = ""
            return result
        # open_url uses `-a NAME`; open_window uses `-na NAME --args …`.
        flag = next((f for f in ("-a", "-na", "-ga") if f in cmd), None)
        app = cmd[cmd.index(flag) + 1] if flag else ""
        # `open` reports a missing application on stderr with a non-zero exit.
        if app in self.installed:
            result.returncode, result.stderr = 0, ""
        else:
            result.returncode = 1
            result.stderr = f"Unable to find application named '{app}'"
        result.stdout = ""
        return result


# --------------------------------------------------------------- detection

def test_a_missing_app_is_detected_without_launching_anything(monkeypatch):
    fake = FakeRun(["Google Chrome"])
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run", fake)

    assert browser.app_exists("Google Chrome") is True
    assert browser.app_exists("Chromium") is False
    # Nothing was opened in the course of asking.
    assert all(cmd[0] == "osascript" for cmd in fake.calls)


def test_installed_browsers_lists_only_what_is_there(monkeypatch):
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run", FakeRun(["Google Chrome"]))
    assert browser.installed_browsers() == ["Google Chrome"]


# ------------------------------------------------------------ loud failure

def _no_launch(monkeypatch, installed=("Google Chrome",)):
    """Fake every way browser.py can start a process. Never a real browser."""
    launched = []
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run", FakeRun(installed))
    monkeypatch.setattr(browser.subprocess, "Popen",
                        lambda cmd, **kw: launched.append(cmd))
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)
    return launched


def test_open_window_reports_failure_instead_of_swallowing_it(monkeypatch):
    _no_launch(monkeypatch)
    assert browser.open_window("https://x.com/1", app="Brave Browser") is False
    assert browser.open_window("https://x.com/1", app="Google Chrome") is True


def test_open_url_reports_failure_too(monkeypatch):
    _no_launch(monkeypatch)
    assert browser.open_url("https://x.com/1", app="Brave Browser") is False
    assert browser.open_url("https://x.com/1", app="Google Chrome") is True


# ------------------------------------------- Chromium gets the extension

def test_chromium_is_opened_on_the_profile_with_the_extension(monkeypatch):
    """`open -a Chromium` would land on the default profile, which does not have
    the extension — every job would then park with "no autofill"."""
    fake = FakeRun(["Google Chrome", "Chromium"])
    _no_launch(monkeypatch)
    monkeypatch.setattr(browser.subprocess, "run", fake)

    assert browser.open_url("https://x.com/1", app="Chromium",
                            background=True) is True
    assert browser.open_window("https://x.com/2", app="Chromium") is True
    background, window = fake.calls
    for cmd in (background, window):
        assert cmd[:1] == ["open"] and "-na" in cmd and "Chromium" in cmd
        assert any(a.startswith("--load-extension=") for a in cmd)
        assert any(a.startswith("--user-data-dir=") for a in cmd)
    assert "-g" in background and "-g" not in window
    assert background[-1] == "https://x.com/1"


def test_the_application_tab_is_not_throttled_in_the_background(monkeypatch):
    """A hidden tab's timers drop to one a minute after a while; a dropdown
    typed a character at a time then takes longer than any command waits."""
    fake = FakeRun(["Chromium"])
    _no_launch(monkeypatch)
    monkeypatch.setattr(browser.subprocess, "run", fake)
    assert browser.open_url("https://x.com/1", app="Chromium") is True
    cmd = fake.calls[0]
    assert "--disable-background-timer-throttling" in cmd
    assert "--disable-backgrounding-occluded-windows" in cmd


def test_a_missing_chromium_is_a_failure_not_a_fallback(monkeypatch):
    launched = _no_launch(monkeypatch)          # Chromium is not "installed"
    assert browser.open_url("https://x.com/1", app="Chromium") is False
    assert browser.open_window("https://x.com/1", app="Chromium") is False
    assert launched == []


def test_off_macos_chromium_is_launched_directly(monkeypatch, tmp_path):
    launched = _no_launch(monkeypatch)
    monkeypatch.setattr(browser.sys, "platform", "linux")
    binary = tmp_path / "Chromium"
    binary.write_text("")
    monkeypatch.setitem(browser._BINARY, "Chromium", str(binary))
    assert browser.open_url("https://x.com/1", app="Chromium") is True
    assert any(a.startswith("--load-extension=") for a in launched[0])


def test_several_urls_open_as_tabs_of_one_window(monkeypatch):
    fake = FakeRun(["Google Chrome"])
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(browser.subprocess, "run", fake)
    monkeypatch.setattr(browser.time, "sleep", lambda s: None)
    assert browser.open_window(["https://x.com/1", "https://x.com/2"],
                               app="Google Chrome") is True
    assert fake.calls[-1][-3:] == ["--new-window", "https://x.com/1",
                                   "https://x.com/2"]


# ------------------------------------------------------- halting the queue

def test_a_missing_browser_halts_instead_of_burning_the_queue(monkeypatch,
                                                              store):
    """Every listing would fail identically and instantly. Put this one back
    and stop, the same way a dead API key is handled."""
    events = []
    monkeypatch.setattr(controller_mod.browser, "app_exists",
                        lambda app: app == "Google Chrome")
    monkeypatch.setattr(controller_mod.browser, "installed_browsers",
                        lambda: ["Google Chrome"])

    cfg = AppConfig(engine="autofill", browser_app="Chromium",
                    enable_autofill_bridge=False, walk_pages=False,
                    window_per_job=False)
    ctl = Controller(client_factory=lambda: None, executor_factory=lambda: None,
                     cfg=cfg, on_event=events.append,
                     bridge=FakeBridge({"filled": [], "unfilled": []}))
    store.upsert_listing(_listing(), "queued")
    ctl._apply_one(store, _listing())

    halted = [e for e in events if e["type"] == "halted"]
    assert halted, "a missing browser must halt the run"
    assert "not installed" in halted[0]["error"]
    assert "Google Chrome" in halted[0]["error"]   # tells you the way out

    # The listing goes back on the queue rather than being marked failed.
    row = store.conn.execute("SELECT status FROM listings WHERE id='L1'").fetchone()
    assert row["status"] == "queued"


def test_an_installed_browser_does_not_halt(monkeypatch, store):
    events = []
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    monkeypatch.setattr(controller_mod.browser, "open_url", lambda *a, **k: True)

    cfg = AppConfig(engine="autofill", browser_app="Google Chrome",
                    enable_autofill_bridge=False, walk_pages=False,
                    window_per_job=False)
    ctl = Controller(client_factory=lambda: None, executor_factory=lambda: None,
                     cfg=cfg, on_event=events.append,
                     bridge=FakeBridge({"filled": [{"key": "email"}],
                                        "unfilled": []}))
    store.upsert_listing(_listing(), "queued")
    ctl._apply_one(store, _listing())

    assert not [e for e in events if e["type"] == "halted"]


def test_stale_worker_cache_is_cleared_once_per_extension_version(tmp_path):
    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "manifest.json").write_text('{"version": "1.0.1"}')
    profile = tmp_path / "profile"
    cache = profile / "Default" / "Service Worker"
    cache.mkdir(parents=True)
    (cache / "ScriptCache").write_text("old background.js")

    assert browser.drop_stale_worker_cache(str(ext), str(profile)) is True
    assert not cache.exists()
    cache.mkdir(parents=True)                      # the browser re-creates it
    assert browser.drop_stale_worker_cache(str(ext), str(profile)) is False
    assert cache.exists(), "same version: the fresh cache must be kept"


def test_stale_worker_cache_is_left_alone_while_the_browser_runs(tmp_path):
    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "manifest.json").write_text('{"version": "2.0.0"}')
    profile = tmp_path / "profile"
    cache = profile / "Default" / "Service Worker"
    cache.mkdir(parents=True)
    (profile / "SingletonLock").symlink_to("host-123")
    assert browser.drop_stale_worker_cache(str(ext), str(profile)) is False
    assert cache.exists()


def test_new_profiles_use_the_mock_keychain_and_remember_it(tmp_path):
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    assert browser._keychain_args(str(fresh)) == ["--use-mock-keychain"]
    (fresh / "Default").mkdir()
    (fresh / "Default" / "Cookies").write_text("")   # cookies appear later
    assert browser._keychain_args(str(fresh)) == ["--use-mock-keychain"]


def test_a_profile_with_existing_cookies_keeps_the_real_keychain(tmp_path):
    old = tmp_path / "old"
    (old / "Default").mkdir(parents=True)
    (old / "Default" / "Cookies").write_text("encrypted with the Keychain key")
    assert browser._keychain_args(str(old)) == []
    assert browser._keychain_args(str(old)) == []
