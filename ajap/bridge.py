"""Localhost HTTP bridge between AJAP and its Chrome extension.

Why an extension at all: since Chrome 136, `--remote-debugging-port` is ignored
unless it is paired with a non-default `--user-data-dir`, so driving the DOM over
CDP would mean a throwaway Chrome profile — losing the logged-in sessions and
lower bot-detection that are the whole reason this app uses the operator's real
Chrome. An extension runs inside that real profile.

Flow, once per application:
    content script  --POST /plan {url, fields}-->  here
    here            --{actions}-------------->  content script fills the DOM
    content script  --POST /report {filled, unfilled}--> here
    controller      run_command(...) over the long-polled /command channel

Bound to 127.0.0.1. The extension's service worker reaches it through its
host_permissions, which are not subject to CORS — so only the harmless routes
carry a CORS header. Everything else (the plan, which contains profile values;
the files; credentials) is unreadable to an ordinary web page even though it is
served on localhost.
"""
from __future__ import annotations


import json
import logging
import mimetypes
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import fieldmap

log = logging.getLogger("ajap.bridge")

EXTENSION_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "extension")

# The extension reads this at startup to find us (bridge_port.json is
# gitignored). Module-level so tests can point it somewhere harmless.
PORT_FILE = os.path.join(EXTENSION_DIR, "bridge_port.json")

DEFAULT_PORT = 38765

# Routes a web page may read cross-origin. Nothing on them is personal.
PUBLIC_PATHS = frozenset({"/health", "/ext/version", "/ext/config"})

# Tabs waiting for the extension to close them; the oldest go past this.
CLOSE_QUEUE_MAX = 200

# Documents the extension may fetch from /file/<kind>.
FILE_KINDS = ("resume", "cover_letter")

# Commands whose click may load a new page (fill_login's may be the sign-up
# form's "Sign in" link: `switched` rather than `clicked`). The page that loads runs a fresh
# content script with a new tab token, which could never claim the job while
# the old token still owned it — so a navigating click hands the job back, and
# whichever copy of the tab asks first (the new page, or the same one on a
# one-URL form) takes it again. Nothing else changes: still first come, first
# served, still exactly one owner.
NAVIGATING_COMMANDS = ("click_control", "fill_login", "go_back", "submit",
                       "navigate", "click_mark")


def manifest_version(extension_dir: str = None) -> str:
    """The version of the extension as it exists on disk, right now.

    The service worker compares this against the version Chrome actually loaded
    and reloads itself when they differ, so an edited content script ships
    without a manual trip to chrome://extensions. `extension_dir` is the copy
    the person's browser loads (default: the repo's extension/).
    """
    try:
        with open(os.path.join(extension_dir or EXTENSION_DIR,
                               "manifest.json")) as fh:
            return str(json.load(fh).get("version", ""))
    except (OSError, ValueError):
        return ""


def write_port_file(port: int, path: str = None) -> bool:
    """Tell the extension which port to call. Best effort; returns success."""
    path = path or PORT_FILE
    try:
        with open(path, "w") as fh:
            json.dump({"port": int(port)}, fh)
        return True
    except OSError as e:
        log.warning("could not write %s: %s", path, e)
        return False


# ------------------------------------------------------------ plan enrichment

_COVER_RE = re.compile(r"cover\s*letter", re.I)
_TRANSCRIPT_RE = re.compile(r"transcript", re.I)
_RESUME_RE = re.compile(r"r[eé]sum|\bcv\b|curriculum\s*vitae", re.I)


def _field_text(field: dict) -> str:
    return " ".join(str(field.get(k) or "") for k in
                    ("label", "name", "id", "aria_label", "placeholder"))


def file_kind(field: dict, planned_resume: bool = False) -> str:
    """Which document a file input wants: resume, cover_letter, transcript, other."""
    text = _field_text(field)
    if _COVER_RE.search(text):
        return "cover_letter"
    if _TRANSCRIPT_RE.search(text):
        return "transcript"
    if planned_resume or _RESUME_RE.search(text):
        return "resume"
    return "other"


def _source_of(action: dict) -> tuple:
    """(source, flagged) for an action fieldmap.plan produced from the profile."""
    if action.get("approx"):
        return "closest", True
    if action.get("flagged"):
        # A profile answer with a reason to look (see fieldmap.plan's
        # screening_note).
        return "profile", True
    if action.get("kind") == "check":
        # A tick the rules did not recognise as an agreement is worth a look.
        return "profile", not action.get("recognised", True)
    return "profile", False


def _qa_action(field: dict, answer: str) -> dict | None:
    """A fill action for a remembered answer, or None if it cannot be applied."""
    answer = (answer or "").strip()
    ftype = (field.get("type") or field.get("tag") or "").lower()
    if not answer or ftype == "file" or field.get("multi"):
        return None
    base = {"idx": field.get("idx"), "key": "qa"}
    if fieldmap.is_typeahead(field):
        return dict(base, kind="combobox", value=answer, priority=[])
    options = field.get("options") or []
    if ftype in fieldmap.CHOICE or options:
        option = fieldmap.match_option(answer, options)
        if option is None:
            return None
        return dict(base, kind="option", option_value=option.get("value"),
                    option_text=option.get("text"))
    if ftype in fieldmap.TEXTUAL or ftype == "":
        return dict(base, kind="text", value=answer)
    return None


def enrich_plan(fields: list, result: dict, qa_lookup=None) -> dict:
    """Add what fieldmap.plan does not say: provenance, indices, Q&A answers.

    fieldmap.plan emits exactly one action or one leftover per field, in field
    order, so the leftovers line up with the fields that got no action. That is
    what lets every leftover carry its field index without fieldmap knowing it.

    `qa_lookup(label) -> str | None` answers leftovers from Q&A memory — the
    answers you gave on earlier forms — marked source "qa".
    """
    by_idx = {f.get("idx"): f for f in fields}
    actions = list(result.get("actions") or [])
    unfilled = list(result.get("unfilled") or [])
    planned = {a.get("idx") for a in actions}
    leftovers = [f for f in fields if f.get("idx") not in planned]
    aligned = len(leftovers) == len(unfilled)

    for action in actions:
        field = by_idx.get(action.get("idx")) or {}
        action["source"], action["flagged"] = _source_of(action)
        action["label"] = field.get("label") or ""
        action["required"] = bool(field.get("required"))

    still = []
    for pos, item in enumerate(unfilled):
        field = leftovers[pos] if aligned else None
        if field is not None:
            item["idx"] = field.get("idx")
            answer = qa_lookup(field.get("label") or "") if (
                qa_lookup and field.get("label")) else None
            action = _qa_action(field, answer) if answer else None
            if action is not None:
                action.update(source="qa", flagged=False,
                              label=field.get("label") or "",
                              required=bool(field.get("required")))
                actions.append(action)
                continue
        still.append(item)

    resume_idx = {a.get("idx") for a in actions if a.get("kind") == "file"}
    file_slots = [
        {"idx": f.get("idx"), "label": f.get("label") or "",
         "kind": file_kind(f, f.get("idx") in resume_idx),
         "required": bool(f.get("required"))}
        for f in fields
        if (f.get("type") or f.get("tag") or "").lower() == "file"]
    return dict(result, actions=actions, unfilled=still, file_slots=file_slots)


# ------------------------------------------------------------------ state


# A tab's command loop checks in before every long poll (25 s at most), so
# an owner silent for longer than this has gone (its page navigated away).
OWNER_ALIVE_SECS = 35.0


def _tab_id(value):
    """A Chrome tab/frame id from the extension, or None (-1, missing, junk)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


class BridgeState:
    """The job currently open for autofill. Swapped per application."""

    def __init__(self):
        self.lock = threading.Lock()
        self.url = ""
        self.profile = {}
        self.school_priority = []
        self.resume_path = ""
        self.closest_match = False
        # Default ON. A guard that has to be switched on is off in exactly the
        # situation you forgot to think about.
        self.never_submit = True
        self.checkbox_mode = "consent"
        self.screening_note = ""
        self.report = None
        self.reported = threading.Event()
        # Command channel: the controller asks the page a question (or to fill
        # a field) and the extension answers. Each command carries an id and
        # its result must echo it, so an answer that arrives after its caller
        # gave up is dropped instead of being read as the NEXT command's answer.
        self.command = None
        self.command_id = 0
        self.awaiting_id = 0
        self.command_ready = threading.Event()
        self.command_result = None
        self.result_ready = threading.Event()
        # One-shot permission for the `submit` command; see authorize_submit.
        self.submit_authorized = False
        # The approved submit was passed to the page for this job: its pages
        # are not loaded again (the extension's redraw) from then on.
        self.submit_sent = False
        self._sent_urls = []        # armed URLs whose submit was passed on
        # Diagnostics: a silent extension and a working one look identical
        # from the outside, so count what actually reaches us.
        self.hits = {"job": 0, "plan": 0, "match": 0, "report": 0, "file": 0,
                     "command": 0, "close": 0}
        # Tabs of finished jobs for the extension to close ({"host", "key"},
        # see browser.tab_targets), collected by its service worker on
        # /ext/close. AppleScript can't be relied on for this: macOS may deny
        # the app control of Chrome, and a second Chrome (a headless one) can
        # take the AppleEvents.
        self.closes = []
        # The Claude Code engine runs the toolset in a CHILD process (Claude
        # Code spawns our MCP server itself), so the per-application context and
        # the terminal outcome travel over this bridge rather than in memory.
        self.agent_context = {}
        self.outcome = None
        self.outcome_ready = threading.Event()
        self.control = None          # optional Control, for pause/stop/takeover
        # Told when the MCP child moves the pointer: callable(phase, position).
        # The takeover monitor lives in this process and would otherwise read
        # the child's own clicks as the operator grabbing the mouse.
        self.pointer_hook = None
        # sqlite connections are bound to the thread that created them, and
        # every request here runs on a ThreadingHTTPServer worker, so the bridge
        # keeps a Store PER THREAD rather than sharing one. None means the
        # app's default database.
        self.db_path = None
        # The person's extension copy (its manifest answers /ext/version) and
        # data folder (their cover letters). None: person 1's defaults.
        self.extension_dir = None
        self.data_dir = None
        self._stores = threading.local()
        self.ext_version = ""      # reported by the content script on /plan
        # Exactly one tab may answer commands. The same posting is very often
        # open in several tabs, and every one of them matches the armed URL —
        # so without an owner the controller reads one tab while another is
        # filled. That looks like the form resetting itself.
        self.owner = ""
        self.owner_visible = False
        self.owner_top = True        # the owner is a top-level page (not a frame)
        self.owner_seen = 0.0        # when the owner last checked in
        self.diagnostics = []     # why tabs declined to fill
        # The browser tab the job lives in (Chrome's tab id, from the service
        # worker). A posting's Apply often leaves the posting's URL behind — a
        # redirect to the employer's ATS, or a new tab it opens — and the page
        # there is still this job. So a top-level page in this tab, or in a
        # tab this tab opened, may serve the job whatever its URL. Remembered
        # per armed URL, so a job re-armed later (approval, a resumed sign-in)
        # finds its tab again even though that tab has moved on.
        self.job_tab = None
        self.tab_urls = []        # top-level pages the job's tab has shown
        self._tab_for_url = {}
        self._urls_for_url = {}

    # ------------------------------------------------------------ ownership

    def verify(self, token: str) -> bool:
        """Am I still the owner? Never acquires.

        A tab already serving commands must not be able to take the NEXT job
        just by asking: its loop polls far more often than a fresh tab takes to
        load, so an acquiring re-check let the previous application's tab win
        every race and the real tab stood down forever.
        """
        with self.lock:
            mine = self._is_owner(token)
            if mine:
                self.owner_seen = time.time()
            return mine

    def _is_owner(self, token: str) -> bool:
        return bool(self.url) and bool(token) and self.owner == token

    def follows(self, tab, frame, opener) -> bool:
        """Whether a top-level page in `tab` (opened by `opener`) is the job's,
        whatever its URL: the job's own tab after a redirect, or a tab it
        opened."""
        tab, frame, opener = _tab_id(tab), _tab_id(frame), _tab_id(opener)
        with self.lock:
            if not self.url or self.job_tab is None or frame != 0 or tab is None:
                return False
            return tab == self.job_tab or opener == self.job_tab

    def in_job_tab(self, tab, opener) -> bool:
        """Whether a page — any frame of it — sits in the job's tab or one it
        opened. Such a page is kept drawing while hidden (the extension's
        awake_main.js): a form embedded from the employer's ATS is a frame."""
        tab, opener = _tab_id(tab), _tab_id(opener)
        with self.lock:
            if not self.url or self.job_tab is None or tab is None:
                return False
            return tab == self.job_tab or opener == self.job_tab

    def claim(self, token: str, visible: bool = False, tab=None, frame=None,
              opener=None, url: str = "") -> bool:
        """Decide which tab drives this job.

        First come, first served — except that a VISIBLE tab may take the job
        from a hidden one. When the agent is driving a window you can see, the
        tab in front is by definition the one it is screenshotting, and an older
        background copy of the same posting must not answer in its place. In
        batch-prepare mode every tab is hidden, so this degrades to first-come.
        """
        tab, frame, opener = _tab_id(tab), _tab_id(frame), _tab_id(opener)
        top = frame == 0 and tab is not None
        with self.lock:
            if not self.url or not token:
                return False
            if self.owner == token and not top and tab is not None \
                    and self.job_tab is None:
                # An ATS frame (iCIMS) drives the job: its tab is the job's
                # too, so the page the whole tab moves on to (iCIMS's sign-in
                # at login.icims.eu) is followed instead of refused.
                self.job_tab = tab
            # The page the job moved on to: its own tab after a navigation (the
            # old page, and its token, are gone), or a tab the job's tab just
            # opened (an Apply that opens the ATS in a new tab — the posting
            # left behind must not keep answering for it).
            moved_on = (top and self.job_tab is not None
                        and self.owner and self.owner != token
                        and (tab == self.job_tab or opener == self.job_tab))
            if moved_on and not self.owner_top and tab == self.job_tab \
                    and time.time() - self.owner_seen < OWNER_ALIVE_SECS:
                # The owner is an ATS frame inside this very tab and still
                # answering: the page around it is not where the job went.
                moved_on = False
            if not self.owner or moved_on:
                if moved_on:
                    log.info("bridge: the job moved on to %s (tab %s)",
                             (url or "?")[:120], tab)
                log.debug("bridge: tab %s claims the job", token[:8])
                self.owner = token
                self.owner_visible = visible
                self.owner_top = top
                self.owner_seen = time.time()
                if top:
                    self._take_tab(tab, url)
                elif tab is not None and self.job_tab is None:
                    self.job_tab = tab
            elif visible and not self.owner_visible and self.owner != token:
                log.info("bridge: visible tab %s takes over from %s",
                         token[:8], self.owner[:8])
                self.owner = token
                self.owner_visible = True
                self.owner_top = top
                self.owner_seen = time.time()
                if top:
                    self._take_tab(tab, url)
            return self.owner == token

    def release_owner(self):
        """Forget which tab drives the job (it stopped answering), so the
        next page that recognises the job can claim it — a reopened posting."""
        with self.lock:
            if self.owner:
                log.info("bridge: released the silent tab %s", self.owner[:8])
            self.owner = ""
            self.owner_visible = False

    def visited(self, url: str) -> list:
        """The pages a job (by its armed URL) went on to: where its tabs are
        now, so they can be closed when it is done."""
        with self.lock:
            if url and url == self.url:
                return list(self.tab_urls)
            return list(self._urls_for_url.get(url, []))

    def _take_tab(self, tab, url: str):
        """Record the owning page's tab (lock held)."""
        self.job_tab = tab
        if url and url not in self.tab_urls:
            self.tab_urls.append(url)
            del self.tab_urls[:-20]

    # --------------------------------------------------------------- closing

    def close_tabs(self, targets) -> int:
        """Queue a finished job's tabs for the extension to close. Returns how
        many targets were new."""
        added = 0
        with self.lock:
            for t in targets or ():
                host = str((t or {}).get("host") or "").lower()
                key = str((t or {}).get("key") or "")
                item = {"host": host, "key": key}
                if host and len(key) >= 4 and item not in self.closes:
                    self.closes.append(item)
                    added += 1
            del self.closes[:-CLOSE_QUEUE_MAX]
        return added

    def take_closes(self) -> list:
        """The queued targets, emptied — less any that match the job armed
        now (a skipped job re-filled a moment later is live again)."""
        with self.lock:
            pending, self.closes = self.closes, []
            live = [u for u in [self.url, *self.tab_urls] if u] \
                if self.url else []
        return [t for t in pending if not any(t["key"] in u for u in live)]

    def extension_closes_tabs(self) -> bool:
        """Whether this browser's extension collects closes (0.27+)."""
        with self.lock:
            return self.hits.get("close", 0) > 0

    # ------------------------------------------------------------------ job

    def set_job(self, url, profile, school_priority=None, resume_path="",
                closest_match=False, never_submit=True, checkbox_mode="consent",
                screening_note=""):
        """Arm a job. `screening_note` flags this job's "No" screening
        answers for review (see fieldmap.plan)."""
        with self.lock:
            self.url = url or ""
            self.profile = dict(profile or {})
            self.school_priority = list(school_priority or [])
            self.resume_path = resume_path or ""
            self.never_submit = bool(never_submit)
            self.checkbox_mode = str(checkbox_mode or "off")
            self.screening_note = screening_note or ""
            # Per-job rather than per-bridge: the same bridge serves whichever
            # engine is configured, and only `autofill` relaxes exact matching.
            self.closest_match = bool(closest_match)
            self.report = None
            self.owner = ""        # a new job is a new race
            self.owner_visible = False
            self.submit_authorized = False
            # Armed again after its submit was pressed (a confirmation AJAP
            # did not recognise, then Continue): still sent.
            self.submit_sent = bool(self.url) and self.url in self._sent_urls
            self.job_tab = self._tab_for_url.get(self.url)
            self.tab_urls = list(self._urls_for_url.get(self.url, []))
            self.reported.clear()

    def clear_job(self):
        with self.lock:
            if self.url and self.job_tab is not None:
                self._tab_for_url[self.url] = self.job_tab
                while len(self._tab_for_url) > 200:
                    self._tab_for_url.pop(next(iter(self._tab_for_url)))
            if self.url and self.tab_urls:
                self._urls_for_url[self.url] = list(self.tab_urls)
                while len(self._urls_for_url) > 200:
                    self._urls_for_url.pop(next(iter(self._urls_for_url)))
            self.job_tab = None
            self.url = ""
            self.owner = ""
            self.owner_visible = False
            self.submit_authorized = False
            self.report = None
            self.reported.clear()

    def authorize_submit(self, url: str = "") -> bool:
        """Allow exactly one `submit` command for the armed job.

        Set by the controller immediately before it sends `submit`, and only
        for an application that was approved (manual mode) or judged fully
        confident (auto mode). The permission is consumed by the next `submit`
        command and cleared by any job change, so the guard re-arms itself.
        `url` must be the armed job's URL (empty means "the armed job").
        """
        with self.lock:
            if not self.url or (url and url != self.url):
                log.warning("bridge: refused to authorize submit for %r "
                            "(armed: %r)", url, self.url)
                return False
            self.submit_authorized = True
            return True

    def store_for_thread(self):
        """A Store owned by the calling thread (the app database by default)."""
        existing = getattr(self._stores, "store", None)
        if existing is None or getattr(self._stores, "path", None) != self.db_path:
            from .db import Store
            existing = Store(db_path=self.db_path, data_dir=self.data_dir)
            self._stores.store, self._stores.path = existing, self.db_path
        return existing

    def qa_lookup(self, question: str):
        """Q&A memory for one question, or None. Never raises."""
        try:
            return self.store_for_thread().qa_lookup(question)
        except Exception as e:           # a broken DB must not break the fill
            log.warning("bridge: Q&A lookup failed: %s", e)
            return None

    # ---------------------------------------------------------- agent child

    def set_agent_context(self, context: dict, control=None,
                          pointer_hook=None):
        with self.lock:
            self.agent_context = dict(context or {})
            self.outcome = None
            self.control = control
            self.pointer_hook = pointer_hook
        self.outcome_ready.clear()

    def take_outcome(self, timeout: float = 0.0):
        if timeout and not self.outcome_ready.wait(timeout):
            return None
        with self.lock:
            return self.outcome

    def control_state(self) -> dict:
        c = self.control
        if c is None:
            return {"paused": False, "stopped": False, "human": False,
                    "skip": False}
        return {"paused": c.paused.is_set(), "stopped": c.stopped.is_set(),
                "human": getattr(c, "human", None) is not None and c.human.is_set(),
                "skip": getattr(c, "skip", None) is not None and c.skip.is_set()}

    # ------------------------------------------------------ command channel

    def run_command(self, name: str, payload: dict, timeout: float):
        """Send one command to the owning tab and wait for its answer.

        Returns the page's result dict, or None when nothing answered in time.
        `submit` is refused here, without reaching the page, unless
        authorize_submit was called for this job; sending it consumes that
        authorization.
        """
        payload = dict(payload or {})
        with self.lock:
            if name == "submit":
                if not self.submit_authorized:
                    return {"clicked": None,
                            "error": "submit is not authorized for this job"}
                self.submit_authorized = False
                self.submit_sent = True
                if self.url:
                    self._sent_urls.append(self.url)
                    del self._sent_urls[:-200]
                payload["authorized"] = True
            self.command_id += 1
            cmd_id = self.command_id
            self.command = {"id": cmd_id, "name": name, "payload": payload}
            self.awaiting_id = cmd_id
            self.command_result = None
            self.result_ready.clear()
        self.command_ready.set()
        log.debug("bridge: command %d %s", cmd_id, name)   # never the payload
        answered = self.result_ready.wait(timeout)
        log.debug("bridge: command %d %s %s", cmd_id, name,
                  "answered" if answered else f"unanswered after {timeout:g}s")
        with self.lock:
            if self.command is not None and self.command["id"] == cmd_id:
                self.command = None
                self.command_ready.clear()
            self.awaiting_id = 0
            result = self.command_result if answered else None
            moved = (result or {}).get("clicked") or (result or {}).get("switched")
            if name in NAVIGATING_COMMANDS and moved:
                self.owner, self.owner_visible = "", False
            return result

    def take_command(self, timeout: float, token: str = ""):
        """Extension side: long-poll for the next command.

        Only the tab that owns the armed job is handed one. The check runs under
        the lock at the moment of taking, so a tab left over from the previous
        job cannot swallow the first command meant for the new owner.
        """
        with self.lock:
            if not self._is_owner(token):
                return None
        if not self.command_ready.wait(timeout):
            return None
        with self.lock:
            if not self._is_owner(token) or self.command is None:
                return None
            cmd, self.command = self.command, None
            self.command_ready.clear()
        return cmd

    def deliver_result(self, result: dict, cmd_id=None) -> bool:
        """Accept the answer to command `cmd_id`. Stale answers are dropped."""
        with self.lock:
            if not cmd_id or cmd_id != self.awaiting_id:
                log.info("bridge: dropped a stale command result (id %r, "
                         "waiting for %r)", cmd_id, self.awaiting_id)
                return False
            self.command_result = result if isinstance(result, dict) else {}
            self.awaiting_id = 0
            self.result_ready.set()
            return True

    def wait_for_report(self, timeout: float):
        """Block until the extension reports, or give up. None means no autofill."""
        if not self.reported.wait(timeout):
            return None
        with self.lock:
            return self.report

    # ---------------------------------------------------------------- files

    def file_for(self, kind: str, listing_id: str = "") -> str | None:
        """Path of the document to upload, or None. Only while a job is armed."""
        with self.lock:
            if not self.url:
                return None
            resume = self.resume_path
        if kind == "resume":
            if not resume:
                try:
                    docs = {d["kind"]: d["path"]
                            for d in self.store_for_thread().docs()}
                    resume = docs.get("resume", "")
                except Exception as e:
                    log.warning("bridge: could not read documents: %s", e)
            return resume if resume and os.path.isfile(resume) else None
        if kind == "cover_letter" and listing_id:
            try:
                from . import coverletter
                where = {"data_dir": self.data_dir} if self.data_dir else {}
                path = coverletter.file_path(listing_id, **where)
            except Exception as e:    # module absent or broken: just no letter
                log.info("bridge: no cover letter for %s: %s", listing_id, e)
                return None
            return path if path and os.path.isfile(path) else None
        return None


# ---------------------------------------------------------------- handler


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state: BridgeState = None
    port: int = 0

    def log_message(self, fmt, *args):  # keep the server quiet
        log.debug(fmt, *args)

    # ------------------------------------------------------------- plumbing

    def _route(self) -> str:
        return urlsplit(self.path).path

    def _query(self) -> dict:
        return {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}

    def _send(self, code: int, payload=None, raw: bytes = None,
              content_type="application/json", headers=None):
        body = raw if raw is not None else json.dumps(payload or {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if self._route() in PUBLIC_PATHS:
            self.send_header("Access-Control-Allow-Origin", "*")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def do_OPTIONS(self):
        # No CORS grant for anything but the public routes: a web page must not
        # be able to preflight its way to the plan, the files or credentials.
        self._send(204)

    # -------------------------------------------------------------- routes

    def do_GET(self):
        state, route, query = self.state, self._route(), self._query()
        if route == "/health":
            with state.lock:
                return self._send(200, {"ok": True, "job": bool(state.url),
                                        "hits": dict(state.hits),
                                        "ext_version": state.ext_version,
                                        "declined": list(state.diagnostics)})
        if route == "/ext/version":
            # Read every time: the whole point is to notice an edit made while
            # AJAP is running.
            with state.lock:
                state.hits["ext_version"] = state.hits.get("ext_version", 0) + 1
            return self._send(200, {"version": manifest_version(
                state.extension_dir)})
        if route == "/ext/config":
            return self._send(200, {"port": self.port})
        if route == "/job":
            with state.lock:
                state.hits["job"] += 1
                url, no_submit = state.url, state.never_submit
            log.debug("bridge: extension asked for a job (armed=%s)", bool(url))
            follow = bool(url) and state.follows(
                query.get("tab"), query.get("frame"), query.get("opener"))
            in_tab = bool(url) and state.in_job_tab(
                query.get("tab"), query.get("opener"))
            with state.lock:
                sent = bool(url) and state.submit_sent
            return self._send(200, {"url": url, "never_submit": no_submit,
                                    "follow": follow, "in_tab": in_tab,
                                    "sent": sent})
        if route == "/agent/context":
            with state.lock:
                return self._send(200, dict(state.agent_context))
        if route == "/control":
            return self._send(200, state.control_state())
        if route == "/command":
            # Long poll: hold the connection so a command reaches the page
            # immediately instead of waiting for the next poll tick.
            cmd = state.take_command(timeout=25.0, token=query.get("token", ""))
            return self._send(200, cmd or {})
        if route.startswith("/file/"):
            return self._serve_file(route[len("/file/"):], query.get("listing", ""))
        return self._send(404, {"error": "unknown route"})

    def _serve_file(self, kind: str, listing_id: str):
        state = self.state
        with state.lock:
            state.hits["file"] += 1
        if kind not in FILE_KINDS:
            return self._send(404, {"error": f"unknown document kind {kind!r}"})
        path = state.file_for(kind, listing_id)
        log.info("bridge: %s requested -> %s", kind, "found" if path else "none")
        if not path:
            return self._send(404, {"error": f"no {kind} for the current job"})
        with open(path, "rb") as fh:
            data = fh.read()
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return self._send(200, raw=data, content_type=mime,
                          headers={"X-Filename": os.path.basename(path)})

    def do_POST(self):
        state, route = self.state, self._route()
        # A plain cross-site form or fetch can only send "simple" content types.
        # Requiring JSON forces a CORS preflight, which do_OPTIONS never grants.
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._send(415, {"error": "expected application/json"})
        data = self._read_json()

        if route == "/claim":
            if data.get("verify"):
                return self._send(200, {"owner": state.verify(data.get("token", ""))})
            return self._send(200, {"owner": state.claim(
                data.get("token", ""), bool(data.get("visible")),
                tab=data.get("tab"), frame=data.get("frame"),
                opener=data.get("opener"), url=str(data.get("url") or ""))})
        if route == "/plan":
            return self._plan(data)
        if route == "/ext/close":
            # Only the extension's worker takes the queue: a web page's POST
            # carries its own Origin, and must not drain it.
            if not (self.headers.get("Origin") or "").startswith(
                    "chrome-extension://"):
                return self._send(403, {"error": "extension only"})
            with state.lock:
                state.hits["close"] += 1
            return self._send(200, {"targets": state.take_closes()})

        if route == "/match":
            # A typeahead revealed its options in the browser; pick one here so
            # the matching rules stay in one tested place.
            with state.lock:
                state.hits["match"] += 1
            option = fieldmap.match_option(
                data.get("value") or "", data.get("options") or [],
                data.get("priority") or [],
                allow_unique_substring=(data.get("mode") == "agent"))
            return self._send(200, {"option": option})

        if route == "/agent/outcome":
            with state.lock:
                state.outcome = data
            state.outcome_ready.set()
            log.info("agent outcome: %s", data.get("status"))
            return self._send(200, {"ok": True})

        if route == "/agent/pointer":
            # The MCP child is about to move the pointer ("start") or has just
            # left it somewhere ("end"): keep the takeover monitor's baseline.
            with state.lock:
                hook = state.pointer_hook
            if hook is not None:
                try:
                    hook(data.get("phase") or "", data.get("position"))
                except Exception as e:     # never fail the action over this
                    log.debug("pointer hook failed: %s", e)
            return self._send(200, {"ok": True})

        if route == "/agent/page":
            # The MCP child cannot reach the extension itself; proxy through the
            # command channel that already owns that conversation.
            result = state.run_command(data.get("name", ""),
                                       data.get("payload") or {}, timeout=45.0)
            if result is None:
                return self._send(200, {"error": "the page did not answer"})
            return self._send(200, result)

        if route == "/agent/credentials":
            store = state.store_for_thread()
            with state.lock:
                site = data.get("site") or state.agent_context.get("site") or ""
            # The profile is only populated when an autofill job is armed; the
            # Claude Code engine may not have armed one, so read it from the
            # database rather than shipping a blank login email.
            email = (store.profile_all() or {}).get("email", "")
            creds = (store.rotate_credentials(site, email)
                     if data.get("new_password")
                     else store.get_or_create_credentials(site, email))
            log.info("credentials issued for %s", site)
            return self._send(200, {"email": creds["email"],
                                    "password": creds["password"]})

        if route == "/agent/qa":
            # Q&A lookups run in the child process; keep the single source of
            # truth here rather than opening a second writer on the database.
            return self._send(200, {"answer": state.qa_lookup(
                data.get("question") or "")})

        if route == "/command_result":
            with state.lock:
                state.hits["command"] += 1
            accepted = state.deliver_result(data.get("result"), data.get("id"))
            return self._send(200, {"ok": True, "accepted": accepted})

        if route == "/report":
            # A tab that declines to fill looks exactly like a tab that is not
            # there. This is how it says why: which URL it is on, what was
            # armed, whether the two matched, and how many controls it found.
            if data.get("diagnostic"):
                with state.lock:
                    state.diagnostics.append(data["diagnostic"])
                    del state.diagnostics[:-10]
                log.info("bridge: tab declined — %s", data["diagnostic"])
                return self._send(200, {"ok": True})
            with state.lock:
                state.report = data
                state.hits["report"] += 1
            log.info("bridge: report — %d filled, %d left",
                     len(data.get("filled") or []), len(data.get("unfilled") or []))
            state.reported.set()
            return self._send(200, {"ok": True})

        return self._send(404, {"error": "unknown route"})

    def _plan(self, data: dict):
        state = self.state
        with state.lock:
            job_url, profile = state.url, dict(state.profile)
            priority, resume = list(state.school_priority), state.resume_path
            closest, boxes = state.closest_match, state.checkbox_mode
            note = state.screening_note
        if not job_url:
            return self._send(200, {"actions": [], "unfilled": [], "file_slots": [],
                                    "reason": "no active job"})
        fields = data.get("fields") or []
        with state.lock:
            state.hits["plan"] += 1
            state.ext_version = data.get("version") or "(pre-0.3.0)"
        log.info("bridge: plan for %d field(s), %d control(s)",
                 len(fields), len(data.get("controls") or []))
        result = fieldmap.plan(fields, profile, school_priority=priority,
                               resume_path=resume, closest_match=closest,
                               checkbox_mode=boxes, screening_note=note)
        result = enrich_plan(fields, result, qa_lookup=state.qa_lookup)
        result["resume_url"] = "/file/resume" if resume else ""
        return self._send(200, result)


# ----------------------------------------------------------------- server


class _Server(ThreadingHTTPServer):
    """A tab that closes during a long poll drops its connection; that is
    routine, not a traceback on the console."""

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, ConnectionError):
            log.debug("bridge: %s dropped its connection (%s)", client_address, error)
            return
        log.exception("bridge: request from %s failed", client_address)


class Bridge:
    """Owns the HTTP server thread and the current-job state.

    One per person: `port` is theirs (cfg.autofill_port), `db_path` their
    database, `extension_dir` the extension copy their browser loads — the
    port file is written into it — and `data_dir` their data folder (cover
    letters served on /file/cover_letter). Bridge.for_config(cfg) fills all
    four from a person's config; left out, they are person 1's defaults.
    """

    def __init__(self, port: int = DEFAULT_PORT, db_path: str = None,
                 extension_dir: str = None, data_dir: str = None):
        self.port = port
        self.state = BridgeState()
        self.state.db_path = db_path
        self.state.extension_dir = extension_dir or None
        self.state.data_dir = data_dir or None
        self._server = None
        self._thread = None
        # Set when start() fails, so the app can say what went wrong instead of
        # coming up silently without a bridge.
        self.bind_error = ""

    @classmethod
    def for_config(cls, cfg, db_path: str = None) -> "Bridge":
        """A bridge for the person `cfg` is for (people.Person.config)."""
        from . import config
        return cls(port=cfg.autofill_port,
                   db_path=db_path or config.db_path_for(cfg),
                   extension_dir=getattr(cfg, "extension_dir", "") or None,
                   data_dir=getattr(cfg, "data_dir", "") or None)

    @property
    def port_file(self) -> str:
        """Where this bridge tells its extension the port."""
        if self.state.extension_dir:
            return os.path.join(self.state.extension_dir, "bridge_port.json")
        return PORT_FILE

    def start(self) -> bool:
        if self._server is not None:
            return True
        requested = self.port
        handler = type("_BoundHandler", (_Handler,), {"state": self.state})
        try:
            self._server = _Server(("127.0.0.1", self.port), handler)
        except OSError as e:
            self.bind_error = self._explain_bind_failure(e)
            log.error("autofill bridge could not bind port %s: %s",
                      self.port, self.bind_error)
            self._server = None
            return False
        self.port = self._server.server_address[1]   # resolve port=0
        handler.port = self.port
        # An ephemeral port (0) is a test or a probe, never the one the
        # extension should be pointed at.
        if requested:
            if self.state.extension_dir:
                from . import people
                people.sync_managed_extension(self.state.extension_dir)
            write_port_file(self.port, self.port_file)
        # A short poll interval: stop() (a settings save restarts a person's
        # bridge on the window's thread) waits one interval for the loop.
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.05},
                                        name="ajap-bridge", daemon=True)
        self._thread.start()
        log.info("autofill bridge listening on 127.0.0.1:%s", self.port)
        return True

    def _explain_bind_failure(self, exc: OSError) -> str:
        """Why the port is taken, in the terms that decide what to do about it.

        Losing this port is not a degraded mode — every job in the run would
        park itself with "no autofill bridge" and nothing is ever filled. The
        overwhelmingly common cause is a second copy of AJAP: the first one
        still owns the port and the extension keeps talking to it.
        """
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/health", timeout=2.0) as r:
                if json.load(r).get("ok"):
                    return (f"port {self.port} is already owned by another "
                            f"running copy of AJAP. Quit that one (or close its "
                            f"window) and start this again — two copies cannot "
                            f"share the extension.")
        except (urllib.error.URLError, OSError, ValueError):
            pass
        return (f"port {self.port} is in use by something that is not AJAP "
                f"({exc}). Free it, or change \"Bridge port\" in Settings — "
                f"the extension follows automatically.")

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # convenience passthroughs
    def set_job(self, *a, **kw):
        self.state.set_job(*a, **kw)

    def clear_job(self):
        self.state.clear_job()

    def authorize_submit(self, url: str = "") -> bool:
        return self.state.authorize_submit(url)

    def store_for_thread(self):
        return self.state.store_for_thread()

    def control_state(self) -> dict:
        return self.state.control_state()

    def claim(self, token, visible=False, **where):
        return self.state.claim(token, visible, **where)

    def verify(self, token):
        return self.state.verify(token)

    def take_command(self, timeout: float, token: str = ""):
        return self.state.take_command(timeout, token)

    def deliver_result(self, result: dict, cmd_id=None) -> bool:
        return self.state.deliver_result(result, cmd_id)

    def wait_for_report(self, timeout: float):
        return self.state.wait_for_report(timeout)

    def set_agent_context(self, context, control=None, pointer_hook=None):
        self.state.set_agent_context(context, control, pointer_hook)

    def take_outcome(self, timeout: float = 0.0):
        return self.state.take_outcome(timeout)

    def run_command(self, name, payload=None, timeout: float = 30.0):
        return self.state.run_command(name, payload, timeout)
