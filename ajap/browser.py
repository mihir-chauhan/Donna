"""Open job URLs in the browser, on a profile where AJAP's extension is loaded.

Chromium is launched on AJAP's own persistent profile (data/browser-profile)
with --load-extension, so logins made there survive between runs. Branded
Chrome ignores that flag, so there the extension is loaded by hand once and the
URL is simply opened.

Each person has their own browser app (person 1 "Chromium", others a renamed
copy such as "AJAP Chromium 2", see people.make_browser_app), profile folder
and extension copy. Every entry point that opens a window takes the person's
`cfg` (or explicit `extension_dir`/`profile_dir`); without one it uses person
1's paths, as before.
"""
from __future__ import annotations


import json
import logging
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

from . import config

log = logging.getLogger("ajap.browser")

_CHROME_MAC = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def chrome_path() -> str | None:
    if sys.platform == "darwin":
        if os.path.exists(_CHROME_MAC):
            return _CHROME_MAC
    return shutil.which("google-chrome") or shutil.which("chromium") \
        or shutil.which("chrome")


EXTENSION_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "extension")

_BINARY = {
    "Chromium": "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "Google Chrome": _CHROME_MAC,
}


# Where a browser named only by its app name is looked for: person 2+'s
# Chromium copies live in ~/Applications, everything else in /Applications.
APP_DIRS = ("~/Applications", "/Applications")


def app_bundle(app: str) -> str | None:
    """The .app bundle for an application name, or None."""
    name = (app or "").strip()
    if not name:
        return None
    for folder in APP_DIRS:
        path = os.path.join(os.path.expanduser(folder), name + ".app")
        if os.path.isdir(path):
            return path
    return None


def _bundle_executable(bundle: str) -> str:
    try:
        with open(os.path.join(bundle, "Contents", "Info.plist"), "rb") as fh:
            return str(plistlib.load(fh).get("CFBundleExecutable") or "")
    except (OSError, ValueError, plistlib.InvalidFileException):
        return ""


def app_binary(app: str) -> str | None:
    """The executable inside the named browser, for launching it directly."""
    known = _BINARY.get(app)
    if known and os.path.exists(known):
        return known
    bundle = app_bundle(app)
    if bundle:
        exe = _bundle_executable(bundle)
        path = os.path.join(bundle, "Contents", "MacOS", exe) if exe else ""
        if path and os.path.exists(path):
            return path
    return known


def supports_extension_flag(app: str) -> bool:
    """Whether this browser will honour --load-extension.

    Branded Chrome ignores it (and disables unpacked extensions loaded that way)
    unless the profile is in developer mode, which is why loading the extension
    there is a manual, one-time chore. Chromium has no such restriction — which
    is the concrete reason to prefer it here, beyond being able to watch. A
    renamed copy of Chromium ("AJAP Chromium 2") is recognised by the
    executable inside its bundle.
    """
    name = (app or "").strip()
    if name == "Chromium":
        return True
    bundle = app_bundle(name)
    return bool(bundle) and _bundle_executable(bundle) == "Chromium"


# The application tab spends most of its life in the background while Gemma
# writes, and Chrome slows a hidden page's timers to one a minute — which
# turns typing into a dropdown into minutes and outlasts every command
# timeout. This is AJAP's own profile, so it can simply opt out.
_KEEP_AWAKE = ("--disable-background-timer-throttling",
               "--disable-renderer-backgrounding",
               "--disable-backgrounding-occluded-windows")


def _dirs(cfg=None, extension_dir: str = None, profile_dir: str = None) -> tuple:
    """(extension_dir, profile_dir): explicit ones first, then the person's
    cfg, then person 1's defaults."""
    return (extension_dir or getattr(cfg, "extension_dir", "") or EXTENSION_DIR,
            profile_dir or config.browser_profile_dir_for(cfg))


def _extension_args(extension_dir: str = None, profile_dir: str = None) -> list | None:
    """Flags that put the browser on AJAP's profile with the extension loaded,
    or None (logged) when the extension folder is missing.

    A person's own extension copy is brought up to date first; see
    people.sync_managed_extension."""
    extension_dir, profile_dir = _dirs(None, extension_dir, profile_dir)
    from . import people
    people.sync_managed_extension(extension_dir)
    if not os.path.isdir(extension_dir):
        log.warning("no extension directory at %s", extension_dir)
        return None
    os.makedirs(profile_dir, exist_ok=True)
    drop_stale_worker_cache(extension_dir, profile_dir)
    return [f"--user-data-dir={profile_dir}", f"--load-extension={extension_dir}",
            "--no-first-run", "--no-default-browser-check", *_KEEP_AWAKE,
            *_keychain_args(profile_dir)]


_MOCK_KEYCHAIN_MARKER = ".ajap-mock-keychain"


def _keychain_args(profile_dir: str) -> list:
    """Keep the macOS Keychain out of AJAP's browser profiles.

    Chromium encrypts cookies with a key it keeps in the login Keychain, and a
    renamed, re-signed copy (a second person's browser) can block at launch on
    a Keychain dialog nobody sees. --use-mock-keychain uses a fixed local key
    instead; AJAP keeps site passwords in its own store, so nothing is lost.
    The choice is made once per profile and remembered: switching an existing
    profile would make the cookies — its saved logins — unreadable. So a new
    profile gets the mock keychain for good, and one that already has cookies
    keeps the real Keychain.
    """
    marker = os.path.join(profile_dir, _MOCK_KEYCHAIN_MARKER)
    if os.path.exists(marker):
        return ["--use-mock-keychain"]
    if os.path.exists(os.path.join(profile_dir, "Default", "Cookies")):
        return []
    try:
        with open(marker, "w") as f:
            f.write("chosen at first launch; do not delete (cookies depend on it)\n")
    except OSError:
        return []
    return ["--use-mock-keychain"]


_VERSION_MARKER = ".ajap-extension-version"


def _manifest_version(extension_dir: str) -> str:
    try:
        with open(os.path.join(extension_dir, "manifest.json")) as f:
            return str(json.load(f).get("version", ""))
    except (OSError, ValueError):
        return ""


def drop_stale_worker_cache(extension_dir: str, profile_dir: str) -> bool:
    """Make the browser run the extension's current background script.

    Chromium keeps a command-line extension's service worker in the profile's
    script cache and keeps serving it after the files on disk change, even
    across restarts — so an updated extension could run a months-old
    background.js (one that still called a port nobody listens on). The
    extension's own self-reload cannot help, because it lives in that stale
    script. So: when the extension version differs from the one this profile
    last launched with, and the browser is not running on it, the profile's
    service-worker cache is cleared. The profile is AJAP's own, so the only
    cost is sites re-registering their workers. Returns whether it cleared.
    """
    version = _manifest_version(extension_dir)
    marker = os.path.join(profile_dir, _VERSION_MARKER)
    try:
        with open(marker) as f:
            last = f.read().strip()
    except OSError:
        last = None
    if not version or version == last:
        return False
    # SingletonLock exists while a browser holds the profile; its files are in
    # use and it keeps its worker in memory anyway. Try again next launch.
    if os.path.lexists(os.path.join(profile_dir, "SingletonLock")):
        log.warning("extension updated to %s, but the browser is already "
                    "running on AJAP's profile — quit it so the update loads",
                    version)
        return False
    cache = os.path.join(profile_dir, "Default", "Service Worker")
    cleared = os.path.isdir(cache)
    if cleared:
        shutil.rmtree(cache, ignore_errors=True)
        log.info("extension updated (%s -> %s): cleared the cached worker",
                 last or "unknown", version)
    try:
        with open(marker, "w") as f:
            f.write(version)
    except OSError:
        pass
    return cleared


def _profile_args(cfg=None) -> list:
    """Branded Chrome: open in this person's own Chrome profile. The flag only
    reaches a running Chrome through `open -n … --args`, which hands it over."""
    folder = (getattr(cfg, "chrome_profile", "") or "").strip()
    return [f"--profile-directory={folder}"] if folder else []


def _as_list(url) -> list:
    return [url] if isinstance(url, str) else list(url or [])


def launch_with_extension(url, app: str = None,
                          extension_dir: str = None, profile_dir: str = None,
                          settle_secs: float = 5.0, cfg=None) -> bool:
    """Open `url` (one URL or a list, as tabs) in a new window of the browser
    with AJAP's extension loaded. False, with a warning logged, if it could not.

    Uses a dedicated, persistent profile directory: --load-extension is only
    reliably honoured against a non-default profile, and keeping it in one place
    means the logins you build up there survive between runs. It is a different
    profile from your everyday browsing, so the first application at each site
    will ask you to sign in. When that browser is already running on this
    profile, the launch just hands it the new window.
    """
    app = app or getattr(cfg, "browser_app", "") or "Chromium"
    binary = app_binary(app) or chrome_path()
    if not binary or not os.path.exists(binary):
        log.warning("no binary for %s", app)
        return False
    args = _extension_args(*_dirs(cfg, extension_dir, profile_dir))
    if args is None:
        return False
    cmd = [binary, *args, "--new-window", *_as_list(url)]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(max(0.0, settle_secs))
        return True
    except OSError as e:
        log.warning("could not launch %s with the extension: %s", app, e)
        return False


def _open_mac(cmd: list, app: str) -> bool:
    """Run an `open` command; never silent about a failure."""
    out = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if out.returncode != 0:
        # This is the difference between "the browser did not appear" and a
        # diagnosable cause.
        log.warning("could not open %s: %s", app,
                    (out.stderr or "").strip() or f"exit {out.returncode}")
        return False
    return True


def _open_with_extension(url, app: str, background: bool, settle_secs: float,
                         extension_dir: str = None, profile_dir: str = None) -> bool:
    """Chromium: always AJAP's own profile, where the extension is loaded.

    A plain `open -a Chromium` would come up on the default profile, which does
    not have the extension — every job would then park with "no autofill". On
    macOS `open -na … --args` still reports a missing app and can stay in the
    background; elsewhere the binary is launched directly.
    """
    if sys.platform != "darwin":
        return launch_with_extension(url, app=app, extension_dir=extension_dir,
                                     profile_dir=profile_dir,
                                     settle_secs=settle_secs)
    args = _extension_args(extension_dir, profile_dir)
    if args is None:
        return False
    cmd = (["open"] + (["-g"] if background else []) +
           ["-na", app, "--args", *args, "--new-window", *_as_list(url)])
    try:
        if not _open_mac(cmd, app):
            return False
    except Exception as e:      # logged, never silent — see _open_mac
        log.warning("could not open %s: %s", app, e)
        return False
    time.sleep(max(0.0, settle_secs))
    return True


def app_exists(app: str) -> bool:
    """Whether macOS can resolve this application name.

    Asking LaunchServices for the bundle id resolves the name without starting
    anything. Worth a dedicated check because `open -na Missing.app` fails with
    a message on stderr and a non-zero exit that is easy to drop on the floor —
    which is exactly how a browser that was never installed presents as an app
    that simply does nothing when you press Start.
    """
    if sys.platform != "darwin":
        return bool(chrome_path())
    try:
        out = subprocess.run(["osascript", "-e", f'id of app "{app}"'],
                             capture_output=True, text=True, timeout=10)
        return out.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def installed_browsers(candidates=("Google Chrome", "Chromium",
                                   "Brave Browser", "Microsoft Edge")) -> list:
    """The subset of `candidates` actually present, for the UI to offer."""
    return [name for name in candidates if app_exists(name)]


def open_window(url, app: str = None, settle_secs: float = 5.0, cfg=None,
                extension_dir: str = None, profile_dir: str = None,
                background: bool = False) -> bool:
    """Open url (or a list of URLs, as tabs) in its OWN new window.

    `open -na … --args --new-window` forces a separate window rather than a tab
    in whatever you had open, which is what makes closing it afterwards safe:
    close_windows_for only ever closes windows it can see this job in, and a job
    that owns its window cannot take your other tabs down with it.

    Chromium is opened on AJAP's own profile; see _open_with_extension. `cfg`
    (a person's config) supplies the app, profile and extension defaults.

    `background=True` adds `-g`: the window opens without pulling focus, so a
    queue filled by the extension never takes your keyboard.
    """
    app = app or getattr(cfg, "browser_app", "") or "Google Chrome"
    if supports_extension_flag(app):
        return _open_with_extension(url, app, background, settle_secs,
                                    *_dirs(cfg, extension_dir, profile_dir))
    urls = _as_list(url)
    try:
        if sys.platform == "darwin":
            if not _open_mac(["open"] + (["-g"] if background else []) +
                             ["-na", app, "--args", *_profile_args(cfg),
                              "--new-window", *urls], app):
                return False
        elif chrome_path():
            subprocess.Popen([chrome_path(), "--new-window", *urls],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            for u in urls:
                subprocess.Popen(["xdg-open", u])
        time.sleep(max(0.0, settle_secs))
        return True
    except Exception as e:      # logged, never silent — see _open_mac
        log.warning("could not open %s: %s", app, e)
        return False


# Tabs are closed from the last index down, so closing one never shifts the
# index of one still to be looked at.
_CLOSE_SCRIPT = '''
tell application "{app}"
    if not running then return 0
    set matched to 0
    repeat with w in (every window)
        set total to count of tabs of w
        set hits to 0
        repeat with i from total to 1 by -1
            if (URL of tab i of w contains "{needle}") then set hits to hits + 1
        end repeat
        if hits > 0 then
            set matched to matched + hits
            if hits = total then
                close w
            else
                repeat with i from total to 1 by -1
                    if (URL of tab i of w contains "{needle}") then close tab i of w
                end repeat
            end if
        end if
    end repeat
    return matched
end tell
'''


_FOCUS_SCRIPT = '''
tell application "{app}"
    if not running then return 0
    repeat with w in (every window)
        set i to 0
        repeat with t in (every tab of w)
            set i to i + 1
            if (URL of t contains "{needle}") then
                set active tab index of w to i
                set index of w to 1
                activate
                return 1
            end if
        end repeat
    end repeat
    return 0
end tell
'''


_COUNT_SCRIPT = '''
tell application "{app}"
    if not running then return 0
    set total to 0
    repeat with w in (every window)
        repeat with t in (every tab of w)
            if (URL of t contains "{needle}") then set total to total + 1
        end repeat
    end repeat
    return total
end tell
'''


def tabs_open_for(needle: str, app: str = None, cfg=None) -> int:
    """How many tabs currently show this job. 0 means you closed it.

    The signal for "the operator is finished with this one". Matching on a
    fragment rather than the whole URL because the tab rarely stays on the URL
    that was queued — Greenhouse redirects, and pressing Apply extends the path.
    Returns -1 when the question cannot be answered (not macOS, no automation
    permission), so callers can tell "closed" from "cannot tell" and never treat
    an unanswerable question as a closed tab.
    """
    if not needle or sys.platform != "darwin":
        return -1
    script = _COUNT_SCRIPT.format(app=_app(app, cfg),
                                  needle=needle.replace('"', ''))
    try:
        out = subprocess.run(["osascript", "-e", script], capture_output=True,
                             text=True, timeout=15)
        if out.returncode != 0:
            return -1
        return int((out.stdout or "0").strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return -1


def job_key(url: str) -> str:
    """The part of a URL worth matching a tab against.

    The full URL is too strict (redirects, /apply suffixes) and the host alone
    is too loose (every Greenhouse posting matches). The longest id-ish path
    segment is what actually identifies the posting.
    """
    try:
        path = urlsplit(url).path
    except ValueError:
        return url or ""
    segments = [s for s in path.split("/") if s]
    ids = [s for s in segments
           if re.search(r"\d{4,}", s) or re.fullmatch(r"[0-9a-fA-F-]{20,}", s)]
    if ids:
        return ids[-1]
    return segments[-1] if segments else (url or "")


def _id_like(key: str) -> bool:
    return bool(re.search(r"\d{4,}", key) or re.fullmatch(r"[0-9a-fA-F-]{20,}", key))


def tab_targets(url: str, strict: bool = False) -> list:
    """What the extension matches a job's tabs by (see extension/background.js
    closeFinishedTabs): the page's host plus its job_key, which must appear in
    a tab's URL as a whole token. A key that is not id-like would match every
    posting on the board ("viewjob"), so the whole URL stands in for it —
    or, `strict`, nothing does. A slug ending in a long number (LinkedIn's
    ".../software-intern-at-acme-4400012345") also matches by that number,
    the form the same posting's tab often shows (/jobs/view/4400012345/)."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return []
    key = job_key(url)
    if not host or not key:
        return []
    if not _id_like(key):
        return [] if strict else [{"host": host, "key": url.split("#")[0]}]
    targets = [{"host": host, "key": key}]
    number = re.findall(r"\d{6,}", key)
    if number and number[-1] != key:
        targets.append({"host": host, "key": number[-1]})
    return targets


def _app(app: str = None, cfg=None) -> str:
    return app or getattr(cfg, "browser_app", "") or "Google Chrome"


def _run_script(template: str, needle: str, app: str = None) -> int:
    """Run one of the tab scripts for `needle`; its number, or 0."""
    if not needle or sys.platform != "darwin":
        return 0
    script = template.format(app=(app or "Google Chrome"),
                             needle=needle.replace('"', ''))
    try:
        out = subprocess.run(["osascript", "-e", script], capture_output=True,
                             text=True, timeout=15)
        return int((out.stdout or "0").strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def close_windows_for(needle: str, app: str = None, cfg=None) -> int:
    """Close this job's tabs, and its window once nothing else is in it.
    Returns the tabs closed.

    Only tabs showing the job are touched: a tab of your own that you opened
    in the job's window stays, and so does the window around it.
    """
    return _run_script(_CLOSE_SCRIPT, needle, _app(app, cfg))


def focus_tab(needle: str, app: str = None, cfg=None) -> bool:
    """Bring this job's tab to the front of its window, and that window to
    the front of the screen. False when no tab shows the job."""
    return _run_script(_FOCUS_SCRIPT, needle, _app(app, cfg)) > 0


def open_url(url: str, settle_secs: float = 5.0, background: bool = False,
             app: str = None, cfg=None, extension_dir: str = None,
             profile_dir: str = None) -> bool:
    """Open url in Chrome, then wait for it to settle.

    On macOS we use `open -a "Google Chrome"`, which activates (focuses) Chrome
    and reuses the running instance — launching the raw binary tends to open the
    window *behind* the controlling app, which is why nothing appeared to open
    while the agent was running. `settle_secs` is a floor for initial page load;
    the agent additionally waits on-screen if the page is still loading.

    `background=True` adds `-g`, which loads the tab without pulling focus. The
    extension's content script and the read_form/fill_field channel do not need
    a foreground tab, so a whole queue can be filled while you keep working —
    this is the difference between watching it and letting it run. Do not use it
    for the screen-driving engines: they act on whatever is actually in front.

    `app` names the browser to open, defaulting to Chrome. Chromium is opened
    on AJAP's own profile, in a new window; see _open_with_extension. `cfg`
    (a person's config) supplies the app, profile and extension defaults.
    """
    app = app or getattr(cfg, "browser_app", "") or "Google Chrome"
    if supports_extension_flag(app):
        return _open_with_extension(url, app, background, settle_secs,
                                    *_dirs(cfg, extension_dir, profile_dir))
    try:
        if sys.platform == "darwin":
            profile = _profile_args(cfg)
            cmd = (["open"] + (["-g"] if background else []) +
                   (["-na", app, "--args", *profile, url] if profile
                    else ["-a", app, url]))
            if not _open_mac(cmd, app):
                return False
        elif chrome_path():
            subprocess.Popen([chrome_path(), "--new-window", url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", url])
        time.sleep(max(0.0, settle_secs))
        return True
    except Exception as e:      # logged, never silent — see _open_mac
        log.warning("could not open %s: %s", app, e)
        return False
