"""One command that answers "why is nothing happening?".

AJAP fails in a way that is hard to read from the outside. Every part of it is
optional-looking — the bridge binds or it doesn't, the extension is loaded or it
isn't, `claude` is logged in or it isn't — and when one of them is missing the app does
not crash. It runs, works through the queue, and parks every job unfilled, which
looks exactly like an app that is working on a hard form.

So this checks the things that silently degrade, in the order they break a run,
and prints what to do about each one. It changes nothing: the database is
opened read-only (no migrations run), ports are probed by binding and releasing
them, and no email or message is sent (the Messages check only looks the
contact up in Contacts, which is read-only).
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
import urllib.error
import urllib.request

from . import browser, claudecode, config, localai, tailscale

OK, WARN, FAIL = "ok", "warn", "fail"
_MARK = {OK: "PASS", WARN: "WARN", FAIL: "FAIL"}


class Report:
    def __init__(self):
        self.rows = []

    def add(self, status, name, detail="", fix=""):
        self.rows.append((status, name, detail, fix))
        return status

    def render(self) -> int:
        width = max((len(r[1]) for r in self.rows), default=10)
        for status, name, detail, fix in self.rows:
            print(f"  [{_MARK[status]}] {name.ljust(width)}  {detail}")
            if fix and status != OK:
                print(f"         -> {fix}")
        bad = [r for r in self.rows if r[0] == FAIL]
        warn = [r for r in self.rows if r[0] == WARN]
        print()
        if bad:
            print(f"{len(bad)} blocking problem(s), {len(warn)} warning(s).")
        elif warn:
            print(f"No blocking problems, {len(warn)} warning(s).")
        else:
            print("Everything checks out.")
        return 1 if bad else 0


def _bridge_owner(port: int):
    """(reachable, payload) for a bridge already listening on this port."""
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health", timeout=2.0) as r:
            return True, json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return False, {}


def _port_free(port: int) -> tuple[bool, str]:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True, ""
    except OSError as e:
        return False, str(e)
    finally:
        s.close()


def _read_only(path: str) -> sqlite3.Connection | None:
    """A read-only connection, or None when the file does not exist. Store()
    would create the file and run migrations, which a check must not do."""
    if not os.path.exists(path):
        return None
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def run(cfg=None) -> int:
    """Check one person's setup (default: person 1) plus everything shared."""
    if cfg is None:
        from . import people
        cfg = people.effective_config()
    rep = Report()
    _header()
    _check_shared(rep, cfg)
    _check_person(rep, cfg)
    print()
    return rep.render()


def run_all() -> int:
    """Every person's checks in one report (just run() for one person)."""
    from . import people
    household = people.Household.load()
    if len(household.people) < 2:
        return run(household.primary.config(household.shared_config()))
    configs = household.configs()
    rep = Report()
    _header()
    _check_shared(rep, household.primary.config(household.shared_config()))
    apps = {}
    for person in household.people:
        cfg = configs[person.id]
        _check_person(rep, cfg, prefix=f"{person.name or person.id}: ")
        apps.setdefault(cfg.browser_app, []).append(person.id)
    for app, ids in apps.items():
        if len(ids) > 1:
            rep.add(FAIL, "browsers", f"{', '.join(ids)} share {app!r}",
                    "each person needs their own browser app — "
                    + "; ".join(f"python3 main.py people browser {i}"
                                for i in ids[1:]))
    print()
    return rep.render()


def _header():
    print("=" * 68)
    print("AJAP doctor")
    print("=" * 68)
    print()


def _check_codex(rep: Report, cfg):
    """The Codex engine: the CLI is there and signed in with ChatGPT, so
    applications bill the ChatGPT plan rather than API credits."""
    from . import codexcli
    path = codexcli.binary(cfg)
    if path is None:
        rep.add(FAIL, "codex CLI", "not found",
                "brew install --cask codex (or set codex_path)")
        return
    rep.add(OK, "codex CLI", path)
    state, detail = codexcli.login_status(cfg)
    if state == "chatgpt":
        rep.add(OK, "codex login", detail or "signed in with ChatGPT")
    elif state == "api_key":
        rep.add(FAIL, "codex login", "API key, not ChatGPT",
                "run `codex logout` then `codex login` and choose Sign in "
                "with ChatGPT; AJAP refuses to bill API credits through Codex")
    elif state == "none":
        rep.add(FAIL, "codex login", "not signed in",
                "run `codex login` and choose Sign in with ChatGPT")
    else:
        rep.add(WARN, "codex login", detail or "unknown",
                "check `codex login status`")
    rep.add(OK, "model spend", "ChatGPT plan usage via Codex; no API key used")


def _check_shared(rep: Report, cfg):
    """Checks that are the same for everyone on this Mac."""
    engine = getattr(cfg, "engine", "api")
    # ---------------------------------------------------------- where we are
    rep.add(OK, "python", sys.version.split()[0])
    rep.add(OK, "project root", config.PROJECT_ROOT)
    if os.getcwd() != config.PROJECT_ROOT:
        rep.add(WARN, "working dir", os.getcwd(),
                f"paths in config.json are relative to the project root; "
                f"run from {config.PROJECT_ROOT}")

    # ------------------------------------------------------------- the engine
    rep.add(OK, "engine", engine)
    if engine == "autofill":
        rep.add(OK, "model spend", "no API key needed — the extension fills; "
                                   "leftover answers and letters use your "
                                   "Claude plan (see text engine)")
    elif engine == "codex":
        _check_codex(rep, cfg)
    else:
        key = os.environ.get("OPENAI_API_KEY", "")
        rep.add(OK if key else FAIL, "OPENAI_API_KEY",
                "set" if key else "missing",
                "put a key in .env for the GPT-6 Astra engine, or switch engine "
                "to 'autofill' to run entirely on your own machine")

    # ------------------------------------------------ text engine (claude -p)
    answers_on = bool(getattr(cfg, "use_local_ai", False))
    letters = config.normalize_cover_letter_engine(
        getattr(cfg, "cover_letter_engine", ""))
    uses_claude = answers_on or letters == "claude_code"
    rep.add(OK, "text engine",
            "answers: %s, cover letters: %s" % (
                "claude_code (%s)" % (getattr(cfg, "answers_model", "")
                                      or localai.CLAUDE_MODEL)
                if answers_on else "off", letters))
    if uses_claude:
        # There is no fallback writer, so a missing or logged-out CLI means
        # no AI answers and no cover letters at all.
        if not claudecode.available():
            rep.add(FAIL, "claude CLI", "not installed — no AI answers or "
                    "cover letters", "install Claude Code, then `claude auth "
                    "login`; or turn AI answers and cover letters off")
        else:
            # `claude auth status` only reads local credentials: no model call.
            auth = claudecode.auth_status()
            claude_ok = bool(auth.get("loggedIn"))
            rep.add(OK if claude_ok else FAIL, "claude CLI",
                    "logged in (%s, %s plan)" % (auth.get("authMethod") or "?",
                                                 auth.get("subscriptionType") or "?")
                    if claude_ok else "installed but not logged in — no AI "
                    "answers or cover letters", "run `claude auth login`")
    if not answers_on:
        rep.add(WARN, "AI answers", "disabled",
                "turn on use_local_ai so questions the deterministic pass "
                "cannot answer are answered by Claude instead of left for you")

    # ------------------------------------------------- review page + email
    if getattr(cfg, "review_enabled", False):
        rport = getattr(cfg, "review_port", 38766)
        free, err = _port_free(rport)
        rep.add(OK if free else WARN, f"review page :{rport}",
                "free" if free else f"in use ({err}) — a running AJAP holds it?",
                "quit the other AJAP, or change review_port in Setup")
        info = tailscale.status(refresh=True)
        if info["ip"]:
            rep.add(OK, "tailscale", info["dns_name"] or info["ip"])
        elif tailscale.cli_path():
            rep.add(WARN, "tailscale", "installed but not connected",
                    "open Tailscale and sign in")
        else:
            rep.add(WARN, "tailscale", "not installed",
                    "install Tailscale to open the review page from your phone; "
                    "without it the page is reachable from this Mac only")
    # --------------------------------------------------------- discovery
    if getattr(cfg, "enable_jobfinder", False):
        path = getattr(cfg, "jobfinder_db_path", "")
        try:
            conn = _read_only(path)
            if conn is None:
                rep.add(WARN, "jobfinder", f"{path} not found",
                        "build and run JobFinder, or turn enable_jobfinder off")
            else:
                n = conn.execute("SELECT COUNT(*) FROM jobs WHERE active=1 "
                                 "AND applied=0").fetchone()[0]
                conn.close()
                rep.add(OK, "jobfinder", f"{n} open posting(s) in {path}")
        except sqlite3.Error as e:
            rep.add(WARN, "jobfinder", f"unreadable: {e}")

    # ------------------------------------------------------------ the safeties
    rep.add(OK, "never_submit", str(getattr(cfg, "never_submit", True)),
            "" if getattr(cfg, "never_submit", True)
            else "AJAP is allowed to send applications by itself")


def _check_person(rep: Report, cfg, prefix: str = ""):
    """Checks for one person's files, bridge, extension, browser and email.
    `prefix` names the person in each row when several are checked."""
    def add(status, name, detail="", fix=""):
        return rep.add(status, prefix + name, detail, fix)

    person_id = getattr(cfg, "person_id", "") or ""
    other = bool(person_id) and person_id != "me"
    load = "`python3 main.py profile" + (f" --person {person_id}`" if other
                                          else "`")

    # -------------------------------------------------------------- the data
    profile_path = config.profile_json_path_for(cfg)
    if os.path.exists(profile_path):
        try:
            conn = _read_only(config.db_path_for(cfg))
            fields = conn.execute("SELECT COUNT(*) FROM profile").fetchone()[0] \
                if conn else 0
            if conn:
                conn.close()
            add(OK if fields else FAIL, "profile", f"{fields} field(s) loaded",
                f"run {load} to load {profile_path}")
        except sqlite3.Error as e:
            add(FAIL, "profile", str(e), f"run {load} to load {profile_path}")
    else:
        add(FAIL, "profile", f"{profile_path} not found",
            f"create it (or use the setup wizard), then run {load}")

    resume = getattr(cfg, "resume_source_path", "")
    if resume:
        full = resume if os.path.isabs(resume) else os.path.join(
            config.PROJECT_ROOT, resume)
        add(OK if os.path.exists(full) else FAIL, "resume source", full,
            "fix resume_source_path in Setup — without it Claude "
            "answers with no resume in front of it")

    # Saved writing Claude may reuse (Profile ▸ Extra context). Information
    # only: none is a perfectly good setup.
    from . import knowledge
    n_docs, n_words = knowledge.stats_readonly(config.db_path_for(cfg))
    add(OK, "extra context",
        f"{n_docs} doc{'s' if n_docs != 1 else ''}, ~{n_words:,} words"
        if n_docs else "none (optional — Profile ▸ Extra context)")

    # ------------------------------------------------------------ the bridge
    port = getattr(cfg, "autofill_port", config.AppConfig.autofill_port)
    if getattr(cfg, "enable_autofill_bridge", False):
        live, health = _bridge_owner(port)
        if live:
            hits = health.get("hits") or {}
            add(WARN, f"bridge :{port}",
                f"already held by a running AJAP "
                f"(job armed: {health.get('job')}, "
                f"extension polls: {hits.get('job', 0)})",
                "that copy owns the extension. Quit it before starting "
                "another, or this one comes up with no bridge and fills "
                "nothing")
        else:
            free, err = _port_free(port)
            add(OK if free else FAIL, f"bridge :{port}",
                "free" if free else f"in use by a non-AJAP process ({err})",
                "free the port or change autofill_port in Setup")
    elif getattr(cfg, "engine", "api") == "autofill":
        add(FAIL, "bridge", "disabled",
            "the autofill engine IS the extension — turn on "
            "enable_autofill_bridge")

    # --------------------------------------------------------- the extension
    ext = config.extension_dir_for(cfg)
    manifest = os.path.join(ext, "manifest.json")
    if os.path.exists(manifest):
        try:
            with open(manifest) as fh:
                version = json.load(fh).get("version", "?")
        except ValueError:
            version = "unreadable"
        add(OK, "extension", f"{ext} (v{version})")
    elif ext != config.EXTENSION_DIR:
        add(WARN, "extension", f"no copy at {ext} yet",
            "it is copied from extension/ when AJAP starts this person's "
            "browser or bridge")
    else:
        add(FAIL, "extension", "extension/manifest.json missing")

    app = getattr(cfg, "browser_app", "Google Chrome")
    fix = (f"create it: python3 main.py people browser {person_id}" if other
           else "install it, or pick one you have in Setup")
    installed = browser.app_exists(app)
    add(OK if installed else FAIL, "browser", app, fix)
    if installed and not browser.supports_extension_flag(app):
        add(WARN, "extension loading", f"{app} ignores --load-extension",
            "use Chromium so AJAP can load the extension itself, or load "
            f"{ext} by hand at chrome://extensions (Developer mode)")

    # ------------------------------------------------------------- email
    if getattr(cfg, "email_enabled", False):
        missing = [k for k in ("smtp_host", "smtp_user", "smtp_password")
                   if not getattr(cfg, k, "")]
        add(FAIL if missing else OK, "email (SMTP)",
            f"missing {', '.join(missing)}" if missing else
            f"{cfg.smtp_user} via {cfg.smtp_host}:{cfg.smtp_port} "
            f"(not tested — use Send test in Setup)",
            "fill in the SMTP settings in Setup (Gmail needs an app password)")
    _check_messages(cfg, add)


def _check_messages(cfg, add) -> None:
    """The Messages channel: osascript present and the contact resolvable.
    Looks the contact up in Contacts (read-only); never sends anything."""
    from . import imessage, notify
    if notify.channel(cfg) != "imessage":
        wanted = str(getattr(cfg, "notify_channel", "") or "").lower()
        if wanted == "email" and not getattr(cfg, "email_enabled", False):
            add(WARN, "notifications", "channel is email but email is off",
                "turn email on, or set the channel to Messages in Settings")
        return
    if not imessage.osascript_path():
        add(FAIL, "messages", "osascript not found",
            "Messages notifications need macOS")
        return
    _check_replies(cfg, add)
    name = imessage.contact_for(cfg)
    fallback = str(getattr(cfg, "imessage_handle", "") or "").strip()
    handle, error = imessage.lookup_contact(name) if name else ("", "")
    if handle:
        add(OK, "messages", f"to {name} ({handle}) — not tested, use Send "
                            "test message in Settings")
    elif fallback:
        add(WARN, "messages",
            f"contact {name!r} not resolved ({error}); using {fallback}"
            if name else f"to {fallback} (no contact name)",
            "allow Terminal/AJAP to access Contacts (System Settings > "
            "Privacy & Security > Contacts), or check the name")
    else:
        add(FAIL, "messages",
            f"contact {name!r} not resolved: {error}" if name
            else "no contact name or handle set",
            "allow access to Contacts (System Settings > Privacy & Security "
            "> Contacts), fix the contact name, or type a phone number/"
            "Apple ID in Settings > Messages")


def _check_replies(cfg, add) -> None:
    """Reading your replies (replies.py) needs Messages' database, which
    macOS only lets an app with Full Disk Access open. Checked by opening it
    read-only and reading its schema — never a message."""
    from . import chatdb
    if not getattr(cfg, "imessage_replies", True):
        add(WARN, "message replies", "off — questions are answered on the "
                                     "review page only",
            "turn on 'Answer by replying in Messages' in Settings")
        return
    status, detail = chatdb.access()
    if status == chatdb.OK:
        add(OK, "message replies", "Messages database readable (Full Disk "
                                   "Access granted)")
    elif status == chatdb.DENIED:
        add(FAIL, "message replies",
            "cannot read Messages' database — Full Disk Access is off",
            chatdb.fda_help())
    else:
        add(FAIL, "message replies", detail,
            "open Messages and sign in to iMessage on this Mac")
