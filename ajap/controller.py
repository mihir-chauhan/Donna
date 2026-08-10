"""Orchestrates the application loop: fill, decide, hold for approval, submit.

The Poller fills the queue; one worker thread takes a queued listing at a time,
opens it, and runs the configured engine, which fills the form and stops in
front of its final Submit. What happens there is the submit policy:

  * submit_mode "auto" and the engine is fully confident (every required field
    filled from your profile / remembered answers, nothing flagged, no
    blocker) -> AJAP presses Submit and waits for the confirmation page —
    except for each person's first cfg.approval_warmup_count applications,
    which always wait for their approval (packet.warmup);
  * otherwise -> the listing waits for your approval (`awaiting_approval`): the
    recap is emailed, the filled tab is held open, and the worker moves on to
    the next job straight away. A PDF review packet with every field, the
    cover letter and what needs you is texted too (packet.py), as it is
    whenever a job pauses in `needs_review`.

Approvals arrive from the app (Controller.approve) or the review web page, both
of which just write review_state="approved". Between jobs — and while idle or
waiting out the pace limit — the worker services them: back to the held tab,
write your edits into it (stepping Back to earlier pages and forward again for
edits made there — see reedit.py), or reopen and refill it from the recorded
answers when the tab is gone; then press Submit and wait for the confirmation.
A listing becomes `applied` only there, or when you tell the app you submitted
it yourself. A job's tab is closed once it is submitted, skipped or dismissed.

Held tabs are capped at cfg.max_held_tabs: past it, the oldest is closed (it is
reopened and refilled on approval) or, with held_tab_policy "pause", no new job
starts until approvals bring the count down. Jobs that need you at the Mac
follow applications.presence: "at_mac" brings the tab to the front and waits
for Continue, "later" closes it and moves on.

Sign-in steps that only you can finish — an emailed or texted code, an
authenticator code, a password, a security question — are named precisely when
the walk parks on them, and you are emailed at once (codes expire). What you
send from the review page is serviced like an approval, within seconds: typed
into the held tab, its Verify / Sign in pressed, and the walk carried on from
there; if the site refuses it, its error goes back to you (see remoteauth.py).

Pressing Submit is the one click AJAP makes that sends anything, so it goes
through one door: `_submit`, which authorizes exactly that click with the
bridge immediately before sending the command.
"""
from __future__ import annotations


import logging
import queue
import re
import threading
import time
from contextlib import closing

from . import (browser, bridge as bridge_mod, config, fieldmap, flow,
               ledger as ledger_mod, notify, packet, permissions, pricing,
               reedit, remoteauth)
from .agent import ApplicationAgent
from .db import Store
from .keepawake import KeepAwake

log = logging.getLogger("ajap.controller")


def _donna_owns_messages() -> bool:
    """Is the Donna daemon (donna/lock.py) running and so the one process
    that reads and answers the Messages chats?"""
    try:
        from donna import lock
    except Exception:
        return False
    try:
        return lock.daemon_running()
    except Exception:
        return False

# Errors that mean "no run can work" rather than "this listing went wrong".
# Retrying the next listing can't help; only the operator can clear these.
_HALT_MARKERS = ("usage limit", "credit balance", "authentication_error",
                 "invalid x-api-key", "permission_error", "billing",
                 # A browser or extension that isn't there fails every listing
                 # the same way, instantly — the same shape as a dead API key.
                 "is not installed", "is not loaded", "could not launch")

# How long to watch for the confirmation page after pressing Submit.
SUBMIT_CONFIRM_SECS = 30.0
# How long a held tab gets to answer before it is presumed closed.
TAB_PROBE_SECS = 6.0

# The review item that records a job's tab was closed while it waited (held
# tab limit, "later"): approving or resuming it reopens the posting instead
# of probing for a tab that is not there. The refill clears it.
TAB_RELEASED = "Tab closed while waiting"

# Review-item kinds that stand between a parked job and going on with it.
_BLOCKING_KINDS = ("blocker",) + remoteauth.AUTH_KINDS

# A held application: waiting for you (or about to be submitted) on its tab.
_HOLDING_STATES = ("pending", "changes_requested", "approved", "submitting")
# Of those, the ones whose tab may be closed to make room.
_RELEASABLE_STATES = ("pending", "changes_requested")


# Finished jobs whose tabs are closed: submitted, skipped, archived, deleted.
# A stuck ("failed", "needs_review") job keeps its tab until you give up on it.
FINISHED_STATUSES = ("applied", "skipped", "archived", "deleted")
# How far back the sweep looks (by when a job was last opened), and how often
# it runs.
SWEEP_DAYS = 3
SWEEP_EVERY_SECS = 30.0


def close_job_tabs(bridge, listing: dict, app: str = None,
                   fallback: bool = True) -> None:
    """Close a finished job's tabs in the background browser: the posting's,
    and the pages the walk followed it to (the employer's ATS, often a new
    tab). The extension closes them (bridge /ext/close); AppleScript is the
    fallback while no extension has come for them (`fallback`)."""
    url = (listing or {}).get("url")
    if not url:
        return
    urls = [url]
    state = getattr(bridge, "state", None)
    visited = getattr(state, "visited", None)
    # Pages the walk moved to count only by an id-like key: a bare "apply"
    # would match other jobs' tabs.
    urls += [u for u in (visited(url) if callable(visited) else [])
             if u not in urls and re.search(r"\d{4,}", browser.job_key(u))]
    queue_close = getattr(state, "close_tabs", None)
    if callable(queue_close):
        targets = []
        for i, u in enumerate(urls):
            targets += browser.tab_targets(u, strict=i > 0)
        queue_close(targets)
        by_extension = getattr(state, "extension_closes_tabs", None)
        if callable(by_extension) and by_extension():
            return
    if not fallback:
        return
    for key in dict.fromkeys(browser.job_key(u) for u in urls):
        browser.close_windows_for(key, app=app)


def finished_recently(store, since: float) -> list:
    """Finished jobs (FINISHED_STATUSES, or archived) opened since `since`."""
    marks = ",".join("?" * len(FINISHED_STATUSES))
    rows = store.conn.execute(
        "SELECT l.* FROM listings l "
        f"WHERE (l.status IN ({marks}) OR l.archived_at IS NOT NULL) "
        "AND EXISTS (SELECT 1 FROM apply_log g WHERE g.listing_id = l.id "
        "            AND g.started_at >= ?)",
        (*FINISHED_STATUSES, since)).fetchall()
    return [dict(r) for r in rows]


def make_agent(client, executor, store, cfg, bridge=None, control=None,
               ask_user=None, on_event=None, known_answers=None):
    """The configured engine, behind one interface.

    Every engine exposes .apply(listing, resume) -> AgentResult and a .usage
    dict, and every one stops at the final Submit — submitting is the
    controller's job.
    """
    engine = getattr(cfg, "engine", "autofill")
    if engine == "autofill":
        from .deterministic import AutofillAgent
        return AutofillAgent(store, cfg, bridge, control=control,
                             on_event=on_event, known_answers=known_answers)
    if engine == "codex":
        # GPT through the Codex CLI, billed to the ChatGPT plan (codexcli.py).
        from .codexcli import CodexAgent
        return CodexAgent(store, cfg, bridge, executor=executor,
                          control=control, on_event=on_event)
    # "api" (and any legacy value): the OpenAI GPT-6 Astra computer-use engine.
    return ApplicationAgent(client, executor, store, cfg, ask_user=ask_user,
                            control=control, on_event=on_event, bridge=bridge)


def needs_desktop(cfg) -> bool:
    """Whether the configured engine drives the screen (and so needs an
    executor, macOS permissions and an API client). `autofill` does not."""
    return getattr(cfg, "engine", "api") != "autofill"


def uses_closest_match(cfg) -> bool:
    """Whether the autofill pass may fall back to a best guess on a dropdown.

    Only for the `autofill` engine, and only when configured: every closest
    pick is flagged there, so a person sees it before it is sent.
    """
    return (getattr(cfg, "engine", "api") == "autofill"
            and bool(getattr(cfg, "autofill_closest_match", True)))


def _is_halting(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _HALT_MARKERS)


class Control:
    def __init__(self):
        self.paused = threading.Event()
        self.stopped = threading.Event()
        # Held while the operator is using the mouse (Claude engines only).
        self.human = threading.Event()
        # Abandon the *current* application and move on. Cleared at the start
        # of every application so it can never leak into the next one.
        self.skip = threading.Event()


class Controller:
    def __init__(self, client_factory, executor_factory, cfg=None,
                 ask_user=None, on_event=None, poller=None, bridge=None,
                 store_factory=None, make_bridge=True):
        """
        client_factory:   () -> Anthropic client (deferred so import is cheap).
        executor_factory: () -> executor with .run and .screen (deferred).
        store_factory:    () -> Store, for the threads this controller runs.
        make_bridge:      start a bridge of its own when handed none (False
                          when the caller owns the bridges, see crew.Crew).

        One controller per person: `cfg` is that person's effective config
        (people.Person.config / people.effective_config). Their database,
        ledger, bridge port, extension copy, browser app and profile all
        follow from it; the defaults are person 1's.
        """
        self.client_factory = client_factory
        self.executor_factory = executor_factory
        self.cfg = cfg or config.AppConfig.load()
        self.ask_user = ask_user
        self.on_event = on_event or (lambda e: None)
        self.control = Control()
        self.poller = poller
        self._store_factory = store_factory or (lambda: Store(
            db_path=config.db_path_for(self.cfg),
            data_dir=getattr(self.cfg, "data_dir", "") or None))
        # The app normally owns one bridge for its lifetime (so the extension
        # can be verified before a run); we only create one when handed none.
        self.bridge = bridge
        self.ledger = ledger_mod.Ledger(config.ledger_path_for(self.cfg))
        self._owns_bridge = False
        self.bridge_error = ""
        if self.bridge is None and make_bridge and \
                getattr(self.cfg, "enable_autofill_bridge", False):
            # The bridge answers /plan from Q&A memory, so it must read the
            # same database this controller writes.
            candidate = bridge_mod.Bridge.for_config(self.cfg,
                                                     db_path=self._db_path())
            if candidate.start():
                self.bridge, self._owns_bridge = candidate, True
            else:
                self.bridge_error = candidate.bind_error
                log.error("no autofill bridge: %s", self.bridge_error)
        self._worker = None
        self._client = None
        self._executor = None
        # One browser job at a time: the bridge holds exactly one armed job, so
        # an approval being submitted and a new application being filled must
        # never overlap. Re-entrant because _apply_one runs inside a step.
        self._work = threading.RLock()
        self._review_thread = None
        self._review_stop = threading.Event()
        self._revisions: dict = {}           # listing id -> revising thread
        self._revising_lock = threading.Lock()
        self._stop_reason = ""
        self._in_run = False
        self._pace_announced = None
        self._applied_this_run = 0
        self._resume_q: "queue.Queue[str]" = queue.Queue()  # continue on the held tab
        self._priority_q: "queue.Queue[str]" = queue.Queue()  # "run this one now"
        self._waiting = False          # in a waiting episode (one digest each)
        self._held_announced = False
        self._at_mac: set = set()      # brought to the front, awaiting Continue
        self._later: set = set()       # tab closed for "later"
        self._resume_text = None
        self.keep_awake = KeepAwake()

    # ---------------------------------------------------------------- control

    @property
    def is_running(self) -> bool:
        return (self._worker is not None and self._worker.is_alive()
                and not self.control.stopped.is_set())

    def start(self):
        if self.is_running:
            return
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=5)     # a stopping worker, finishing up
        if self.poller:
            self.poller.start()
        self.control.stopped.clear()
        self.control.paused.clear()
        self._stop_reason = ""
        self._worker = threading.Thread(target=self._run,
                                        name=self._thread_name("worker"),
                                        daemon=True)
        # Announced first: a run that ends at once must not report "stopped"
        # before "started".
        self._emit("started")
        self._worker.start()

    def stop(self, reason: str = "stopped by you"):
        """End the run. Tabs are left exactly as they are and nothing is
        recorded: stopping is not a verdict on any application. Approvals keep
        being serviced (see start_review_service) until shutdown()."""
        if not self._stop_reason:
            self._stop_reason = reason
        self.control.stopped.set()
        self.control.paused.clear()
        if self.poller:
            self.poller.stop()
        # A live worker reports "stopped" itself as it exits, with the reason.
        if not self._in_run and (self._worker is None
                                 or not self._worker.is_alive()):
            self._emit("stopped", reason=self._stop_reason)

    def shutdown(self):
        """Stop everything, and release the bridge if this controller made it."""
        self.stop()
        self._review_stop.set()
        self.keep_awake.stop()
        if self._owns_bridge and self.bridge is not None:
            self.bridge.stop()
            self.bridge = None

    def pause(self):
        self.control.paused.set()
        self._emit("paused")

    def resume(self):
        self.control.paused.clear()
        self._emit("resumed")

    def skip_current(self):
        """Abandon the application in flight and move on; the worker keeps
        running. Nothing is written to the ledger — skipping is not a decision
        about the posting."""
        self.control.skip.set()
        self.control.paused.clear()  # a paused agent must wake up to notice
        self._emit("skip_requested")

    def run_now(self, listing_id: str):
        """Work this listing next, whatever else is queued — and whatever the
        pace limit says, since you asked for it by name."""
        self._priority_q.put(listing_id)
        self._emit("log", listing_id=listing_id,
                   message="queued to run next")

    def resume_application(self, listing_id: str):
        """Continue a parked job on its held tab: you signed in, entered a
        code or answered its questions, and the walk picks up from there.
        Also how a job comes back from "later" (its tab is reopened)."""
        with closing(self._store_factory()) as store:
            if (store.application(listing_id) or {}).get("presence") == "at_mac":
                store.save_application(listing_id, presence="")
        self._at_mac.discard(listing_id)
        self._later.discard(listing_id)
        self._resume_q.put(listing_id)
        self._emit("log", listing_id=listing_id,
                   message="will continue on the open tab")

    def _db_path(self):
        with closing(self._store_factory()) as store:
            return getattr(store, "db_path", None)

    def approve(self, listing_id: str):
        """Approve & Submit — exactly what the review web page does. The worker
        (or the review service, when no run is going) submits it."""
        with closing(self._store_factory()) as store:
            store.save_application(listing_id, review_state="approved",
                                   approved_at=time.time())
        self._emit("log", listing_id=listing_id,
                   message="approved — submitting shortly")
        self.start_review_service()

    def mark_submitted_by_user(self, listing_id: str):
        """You pressed Submit yourself in the browser."""
        with closing(self._store_factory()) as store:
            listing = store.get_listing(listing_id) or {"id": listing_id}
            store.mark_submitted(listing_id, note="submitted by you")
            store.clear_review_items(listing_id)
        self.ledger.record(listing, submitted=True,
                           note="submitted by you in the browser")
        self._emit("submitted", listing, by="user")

    def dismiss(self, listing_id: str):
        """You decided not to apply. Recorded, so it is never offered again."""
        with closing(self._store_factory()) as store:
            listing = store.get_listing(listing_id) or {"id": listing_id}
            store.set_status(listing_id, "skipped", reason="dismissed by you")
            if store.application(listing_id):
                store.save_application(listing_id, review_state="none",
                                       presence="")
        self.ledger.record(listing, submitted=False, note="dismissed by operator")
        self._close_tab(listing)
        self._emit("skipped", listing, reason="dismissed by you")

    def start_review_service(self):
        """Service approvals while no run is going (a run does it itself).
        Idempotent; the app may call it at launch."""
        if self._review_thread is not None and self._review_thread.is_alive():
            self._start_messages()
            return
        self._review_stop.clear()
        self._review_thread = threading.Thread(
            target=self._review_loop, name=self._thread_name("reviews"),
            daemon=True)
        self._review_thread.start()
        self._start_messages()

    def _start_messages(self):
        """Two-way Messages for this person (replies.py): text the questions
        AJAP could not answer, read the replies. Runs beside the review
        service, while the app is open; stops with it."""
        from . import replies
        if not (replies.AUTO_START and replies.enabled(self.cfg)):
            return
        thread = getattr(self, "_messages_thread", None)
        if thread is not None and thread.is_alive():
            return
        self._messages_thread = threading.Thread(
            target=self._messages_loop, name=self._thread_name("messages"),
            daemon=True)
        self._messages_thread.start()

    def _messages_loop(self):
        from . import replies
        store = None
        while store is None and not self._review_stop.is_set():
            try:
                store = self._store_factory()
            except Exception as e:     # a brand-new database, being created
                log.info("messages service waiting for the database: %s", e)
                self._review_stop.wait(1.0)
        if store is None:
            return
        try:
            while not self._review_stop.is_set():
                # One owner of the Messages chats: while the Donna daemon
                # runs it reads them (AJAP's Q/C/A replies first) and texts
                # AJAP's questions, so the app stays out of it.
                if replies.enabled(self.cfg) and not _donna_owns_messages():
                    replies.service(self.cfg, store, controller=self)
                every = float(getattr(self.cfg, "imessage_poll_secs", 10) or 10)
                self._review_stop.wait(max(3.0, every))
        finally:
            try:
                store.close()
            except Exception:
                pass

    def _thread_name(self, role: str) -> str:
        """ajap-worker, or ajap-worker-<person> when several people run."""
        person = getattr(self.cfg, "person_id", "")
        return f"ajap-{role}-{person}" if person else f"ajap-{role}"

    # ----------------------------------------------------------------- worker

    def _run(self):
        self._in_run = True
        try:
            store = self._store_factory()
            self._requeue(store)
            self._applied_this_run = 0
            while not self.control.stopped.is_set():
                try:
                    self._step(store)
                except Exception as e:
                    # One bad step (a locked database, a bridge hiccup) must not
                    # silently kill the worker.
                    log.exception("worker step failed")
                    self._emit("error", message=str(e))
                    self.control.stopped.wait(2.0)
        except Exception as e:
            log.exception("worker failed")
            self._emit("error", message=str(e))
            self._stop_reason = self._stop_reason or f"error: {e}"
        finally:
            self.control.stopped.set()
            self._in_run = False
            self._update_keep_awake()
            self._emit("stopped", reason=self._stop_reason or "stopped")

    def _step(self, store):
        """One turn of the worker: reviews first, then at most one job."""
        self._service_reviews(store)
        self._update_keep_awake(store)
        if self.control.stopped.is_set():
            return
        if self.control.paused.is_set():
            self.control.stopped.wait(0.2)
            return

        listing_id = self._take(self._resume_q)
        if listing_id:
            listing = store.get_listing(listing_id)
            if listing:
                self._apply_one(store, listing, resume=True)
            return
        listing_id = self._take(self._priority_q)
        if listing_id:
            listing = store.get_listing(listing_id)
            if listing:
                self._apply_one(store, listing)
            return

        cap = int(getattr(self.cfg, "max_applications_per_run", 0) or 0)
        if needs_desktop(self.cfg) and cap and self._applied_this_run >= cap:
            # A spend bound for the paid engines; pacing limits the free one.
            self._emit("run_cap_reached", count=cap)
            self.stop(reason=f"run cap of {cap} application(s) reached")
            return

        until = self._pace_until(store)
        if until:
            if until != self._pace_announced:
                self._pace_announced = until
                self._emit("pace_wait", until=until)
            self._start_waiting(store)
            self.control.stopped.wait(min(5.0, max(0.2, until - time.time())))
            return
        self._pace_announced = None

        if not self._room_for_another(store):
            self._start_waiting(store)
            self.control.stopped.wait(2.0)
            return

        listing = store.next_queued(self.cfg)
        if not listing:
            self._start_waiting(store)
            self.control.stopped.wait(2.0)
            return
        self._apply_one(store, listing)

    @staticmethod
    def _take(q):
        try:
            return q.get_nowait()
        except queue.Empty:
            return None

    def _requeue(self, store):
        stranded = store.requeue_stale_applying()
        if stranded:
            log.info("requeued %d listing(s) left mid-flight", stranded)
            self._emit("log", message=f"requeued {stranded} listing(s) left "
                                      "mid-flight by an earlier run")

    def _pace_until(self, store) -> float | None:
        """When the next application may start, or None if it may now."""
        now = time.time()
        until = 0.0
        for window, limit in ((3600, getattr(self.cfg, "max_per_hour", 0)),
                              (86400, getattr(self.cfg, "max_per_day", 0))):
            limit = int(limit or 0)
            if limit <= 0 or store.applies_since(window) < limit:
                continue
            # The limit-th most recent start: once it ages out, a slot frees.
            row = store.conn.execute(
                "SELECT started_at FROM apply_log WHERE started_at >= ? "
                "ORDER BY started_at DESC LIMIT 1 OFFSET ?",
                (now - window, limit - 1)).fetchone()
            until = max(until, (row[0] if row else now) + window)
        return until or None

    def _review_loop(self):
        store = self._store_factory()
        while not self._review_stop.is_set():
            if not self.is_running:
                try:
                    self._service_reviews(store)
                    self._update_keep_awake(store)
                except Exception as e:
                    log.exception("review service failed")
                    self._emit("error", message=str(e))
            self._review_stop.wait(3.0)

    # ------------------------------------------------------------- waiting

    def _start_waiting(self, store):
        """The worker has nothing it may start. Once per such stretch, with
        email_mode "when_waiting", send the one digest of what waits on you."""
        if self._waiting:
            return
        self._waiting = True
        if (getattr(self.cfg, "email_mode", "") == "when_waiting"
                and notify.channel(self.cfg)):
            self._send_digest(store)

    def _room_for_another(self, store) -> bool:
        """Whether a new job may start under the held-tab limit — closing the
        oldest held tab to make room, if that is the policy."""
        limit = int(getattr(self.cfg, "max_held_tabs", 0) or 0)
        if limit <= 0 or not getattr(self.cfg, "hold_tab_for_review", True):
            return True
        held = self.held_tabs(store)
        if len(held) < limit:
            self._held_announced = False
            return True
        if getattr(self.cfg, "held_tab_policy", "close_oldest") == "pause":
            if not self._held_announced:
                self._held_announced = True
                self._emit("held_limit", count=len(held), limit=limit,
                           message=f"{len(held)} tabs are waiting for you — "
                                   "no new application starts until one is "
                                   "approved or dismissed")
            return False
        releasable = [h for h in held
                      if h["review_state"] in _RELEASABLE_STATES]
        for listing in releasable[:len(held) - limit + 1]:
            self._release_tab(store, listing,
                              f"to stay within {limit} held tabs")
        return True

    def held_tabs(self, store) -> list:
        """Applications waiting on an open tab, oldest first: each listing
        dict carries its review_state."""
        marks = ",".join("?" * len(_HOLDING_STATES))
        rows = store.conn.execute(
            "SELECT l.*, a.review_state FROM listings l "
            "JOIN applications a ON a.listing_id = l.id "
            f"WHERE l.status = 'awaiting_approval' AND a.review_state IN ({marks}) "
            "AND NOT EXISTS (SELECT 1 FROM review_items r WHERE "
            "  r.listing_id = l.id AND r.question = ? AND r.resolved = 0) "
            "ORDER BY (SELECT MAX(started_at) FROM apply_log g "
            "          WHERE g.listing_id = l.id), l.rowid",
            (*_HOLDING_STATES, TAB_RELEASED)).fetchall()
        return [dict(r) for r in rows]

    def _release_tab(self, store, listing: dict, why: str):
        """Close a waiting job's tab and remember that it is gone."""
        self._close_tab(listing)
        store.add_review_item(
            listing["id"], TAB_RELEASED,
            f"closed {why}; approving or continuing reopens and refills it",
            kind="note")
        self._emit("log", listing, message=f"closed its tab {why}")

    def _tab_released(self, store, listing_id: str) -> bool:
        return any(i["question"] == TAB_RELEASED
                   for i in store.review_items(listing_id, unresolved_only=True))

    def _tab_reopened(self, store, listing_id: str):
        for item in store.review_items(listing_id, unresolved_only=True):
            if item["question"] == TAB_RELEASED:
                store.resolve_review_item(item["id"], "reopened")

    def _update_keep_awake(self, store=None):
        """Hold the Mac awake while running or while any tab is held."""
        if not getattr(self.cfg, "keep_awake", False):
            self.keep_awake.want(False)
            return
        busy = self.is_running
        if not busy and store is not None \
                and getattr(self.cfg, "hold_tab_for_review", True):
            busy = bool(self.held_tabs(store))
        self.keep_awake.want(busy)

    # ------------------------------------------------------------ one job

    def _apply_one(self, store, listing: dict, resume: bool = False):
        control = self._job_control()
        with self._work:
            self.control.skip.clear()  # never carry a skip into the next listing
            self._waiting = False
            try:
                if not resume:
                    store.log_apply_start(listing["id"])
                held = resume and not self._tab_released(store, listing["id"])
                store.set_status(listing["id"], "applying")
                self._emit("applying", listing, resume=resume)
                self._arm(store, listing)
                carrying_on = bool(held and self._tab_answers())
                if not carrying_on:
                    self._open(listing)
                if needs_desktop(self.cfg):
                    self._prepare_desktop()
                    self._applied_this_run += 1
                # Your edits from an earlier pass (a refill, a redo) win over
                # whatever this walk fills.
                from .webreview import user_edits
                known = user_edits((store.application(listing["id"]) or {})
                                   .get("answers"))
                agent = make_agent(self._client, self._executor, store, self.cfg,
                                   bridge=self.bridge, control=control,
                                   ask_user=self.ask_user, on_event=self.on_event,
                                   known_answers=known)
                if hasattr(agent, "held_tab"):
                    # Whether the walk carries on in the tab the last pass
                    # left open, or starts from a posting opened again.
                    agent.held_tab = carrying_on
                if hasattr(agent, "reopen"):
                    # A page that stops answering mid-walk: open the posting
                    # again in a fresh window and let the walk carry on there.
                    agent.reopen = lambda url, _l=listing: self._open(
                        dict(_l, url=url))
                result = agent.apply(listing, resume=resume)
                # A plan-billed engine (codex) has no per-token dollar cost.
                cost = (pricing.cost_usd(self.cfg.model, agent.usage)
                        if getattr(agent, "metered", True) else None)
                self._settle(store, listing, result, cost)
            except Exception as e:
                log.exception("application failed")
                if _is_halting(e):
                    # Every remaining listing would fail identically; put this
                    # one back and stop rather than burn the queue to "failed".
                    store.set_status(listing["id"], "queued", reason="")
                    self._emit("halted", listing, error=str(e))
                    self.stop(reason=str(e))
                    return
                store.set_status(listing["id"], "failed", reason=str(e)[:200])
                self._send_packet(store, listing["id"])
                self._emit("error", listing, message=str(e))
            finally:
                if self.bridge is not None:
                    self.bridge.clear_job()

    def _settle(self, store, listing: dict, result, cost):
        """Record how the engine pass ended, and act on a finished form."""
        lid = listing["id"]
        if self._halted() and result.status in ("skipped", "failed"):
            # Stop is not a verdict on this posting: back in the queue, tab
            # left exactly as it is, nothing in the ledger.
            store.set_status(lid, "queued", reason="stopped mid-fill",
                             cost_usd=cost)
            return
        if result.status == "skipped":
            store.set_status(lid, "skipped", reason=result.reason, cost_usd=cost)
            self._close_tab(listing)
            self._emit("skipped", listing, reason=result.reason)
            return
        if result.answers:
            store.set_answers(lid, result.answers)
        if result.status == "prepared":
            store.set_status(lid, "prepared", reason=result.reason, cost_usd=cost)
            self._emit("filled", listing, answers=len(result.answers),
                       confident=result.confident, reason=result.reason)
            self._decide_submit(store, listing, result)
            return
        status = result.status if result.status in ("needs_review", "failed") \
            else "needs_review"
        store.set_status(lid, status, reason=result.reason, cost_usd=cost)
        self._name_auth_steps(store, listing)
        # Every stuck job texts its packet (why, the steps, the last picture),
        # including one that stopped before filling a single field.
        self._send_packet(store, lid)
        self._emit("needs_review", listing, reason=result.reason)
        self._chime()

    def _decide_submit(self, store, listing: dict, result):
        confident = bool(result.confident and result.at_submit)
        store.save_application(listing["id"], confident=confident)
        try:
            # Where it was actually filled (a LinkedIn posting may end on
            # Workday), for the first-N-on-a-portal rule.
            from . import ats
            kind = ats.vendor(getattr(result, "url", ""), listing.get("url"),
                              listing.get("board_url"))
            if not ats.is_portal(kind) and any(
                    a.get("source") == "account" for a in result.answers or []):
                kind = ats.ACCOUNT      # an account wall on the employer's own site
            if kind:
                store.meta_set(packet.ATS_KEY + listing["id"], kind)
        except Exception as e:
            log.info("could not record the ATS of %s: %s", listing.get("id"), e)
        if (getattr(self.cfg, "submit_mode", "manual") == "auto" and confident
                and self.bridge is not None):
            # A person's first N applications always wait for their OK, and
            # so do the first N on each kind of portal (Workday, iCIMS...).
            warm = packet.hold(self.cfg, store, listing,
                               getattr(result, "url", ""))
            if not warm.required:
                self._submit(store, listing)
                return
            self._emit("log", listing, message=f"held for your approval — "
                                               f"{warm.line().lower()}")
        self._await_approval(store, listing, result.reason, confident)

    def _await_approval(self, store, listing: dict, reason: str, confident: bool):
        """Hand the finished form to you and move on to the next job."""
        lid = listing["id"]
        store.set_status(lid, "awaiting_approval", reason=reason)
        store.save_application(lid, review_state="pending", confident=confident)
        self._send_recap(store, lid)
        self._send_packet(store, lid)
        self._chime()
        self._emit("awaiting_approval", listing, confident=confident,
                   reason=reason)
        if not getattr(self.cfg, "hold_tab_for_review", True):
            self._release_tab(store, listing, "(holding tabs is off)")

    # ------------------------------------------------------------ submitting

    def _submit(self, store, listing: dict) -> bool:
        """Press the form's Submit and wait for proof it went through."""
        lid = listing["id"]
        store.save_application(lid, review_state="submitting")
        self._emit("submitting", listing)
        if self.bridge is None:
            return self._submit_failed(store, listing, "no autofill bridge")
        authorize = getattr(self.bridge, "authorize_submit", None) or getattr(
            getattr(self.bridge, "state", None), "authorize_submit", None)
        if authorize is None:
            return self._submit_failed(store, listing,
                                       "this bridge cannot authorize a submit")
        if not authorize(listing.get("url", "")):
            return self._submit_failed(store, listing,
                                       "the bridge refused to authorize the "
                                       "submit (the job changed)")
        pressed = self.bridge.run_command("submit", {}, timeout=30.0) or {}
        if not pressed.get("clicked"):
            return self._submit_failed(
                store, listing, pressed.get("error")
                or "the page did not press its submit control")
        ok, why = self._await_confirmation()
        if not ok:
            return self._submit_failed(store, listing, why)
        store.mark_submitted(lid, note="submitted by AJAP; confirmation seen")
        store.clear_review_items(lid)
        self.ledger.record(listing, submitted=True, note="submitted by AJAP")
        self._emit("submitted", listing, by="ajap")
        self._close_tab(listing)
        return True

    def _await_confirmation(self):
        """(True, "") once a thank-you page shows; else (False, why)."""
        deadline = time.time() + SUBMIT_CONFIRM_SECS
        errors = []
        while time.time() < deadline and not self._halted():
            state = self.bridge.run_command("page_state", {}, timeout=10.0)
            if state and not state.get("error"):
                if state.get("confirmation"):
                    return True, ""
                errors = state.get("errors") or errors
            self._wait(1.0)
        if errors:
            return False, "the form reported: " + "; ".join(errors[:5])
        return False, "no confirmation page appeared after pressing submit"

    def _submit_failed(self, store, listing: dict, why: str) -> bool:
        lid = listing["id"]
        store.save_application(lid, review_state="failed")
        store.set_status(lid, "needs_review", reason=f"submit failed: {why}")
        store.add_review_item(
            lid, "Submit did not go through",
            f"{why}. Check the tab — if it did go through, mark it submitted.",
            kind="blocker")
        self._send_packet(store, lid)
        self._emit("submit_failed", listing, reason=why)
        self._chime()
        return False

    # ------------------------------------------------------------- reviews

    def _service_reviews(self, store):
        """Act on what you decided on the review page or in the app."""
        with self._work:
            try:
                self._close_finished_tabs(store)
            except Exception as e:
                log.warning("closing finished jobs' tabs failed: %s", e)
            self._service_remote_auth(store)
            self._service_presence(store)
            for app in store.applications_in_state("changes_requested"):
                self._start_revision(app["listing_id"])
            for app in store.applications_in_state("approved"):
                if self._halted() or self.control.paused.is_set():
                    return
                listing = store.get_listing(app["listing_id"])
                if listing is None:
                    store.save_application(app["listing_id"], review_state="failed")
                    continue
                try:
                    self._submit_approved(store, listing, app)
                except Exception as e:
                    log.exception("submitting %s failed", listing["id"])
                    self._submit_failed(store, listing, str(e)[:200])
                finally:
                    if self.bridge is not None:
                        self.bridge.clear_job()

    def _service_presence(self, store):
        """Jobs that need you at the Mac, by what you said about them.

        at_mac: the tab comes to the front (reopened if it is gone) and waits;
                Continue — in the app, or on the review page, which resolves
                the blockers — carries the job on from that tab.
        later:  the tab is closed and the job waits in Later; picking it up
                reopens it.
        """
        rows = store.conn.execute(
            "SELECT listing_id, presence FROM applications "
            "WHERE presence IN ('at_mac', 'later')").fetchall()
        wanted = {r["listing_id"]: r["presence"] for r in rows}
        self._at_mac &= {lid for lid, p in wanted.items() if p == "at_mac"}
        self._later &= {lid for lid, p in wanted.items() if p == "later"}
        for lid, presence in wanted.items():
            listing = store.get_listing(lid)
            if listing is None:
                continue
            if presence == "later":
                if lid not in self._later:
                    self._later.add(lid)
                    self._release_tab(store, listing, "for later")
                continue
            if lid not in self._at_mac:
                self._at_mac.add(lid)
                self._bring_to_front(store, listing)
                self._emit("at_mac", listing,
                           message="brought its tab to the front — press "
                                   "Continue when you are done there")
                continue
            blockers = [i for i in store.review_items(lid, unresolved_only=True)
                        if i["kind"] in _BLOCKING_KINDS]
            if not blockers and listing.get("status") == "needs_review" \
                    and self.is_running:
                # Continue pressed on the review page.
                self.resume_application(lid)

    def _bring_to_front(self, store, listing: dict):
        app = getattr(self.cfg, "browser_app", None)
        if listing.get("url") and not self._tab_released(store, listing["id"]) \
                and browser.focus_tab(browser.job_key(listing["url"]), app=app):
            return
        # Gone (or closed for later): open it again, in front, for you.
        opened = listing.get("url") and browser.open_window(
            listing["url"], app=app or "Google Chrome",
            settle_secs=self.cfg.page_load_secs, cfg=self.cfg)
        if not opened:
            self._emit("log", listing, message="could not bring its tab to the "
                                               "front — open the posting yourself")

    def _submit_approved(self, store, listing: dict, app: dict):
        """Back to the held tab — or a refilled one — and submit it."""
        self._emit("log", listing, message="submitting your approved application")
        control = self._job_control()
        control.skip.clear()
        self._arm(store, listing)
        released = self._tab_released(store, listing["id"])
        state = None if released else self._probe_tab()
        if state is not None and self._at_submit(state):
            problem = self._apply_edits(store, listing, app)
        else:
            # The held tab is gone or has wandered off: fill it again from the
            # record, with your edits taking precedence over the autofill.
            problem = self._refill(store, listing, app, control)
        if problem:
            self._submit_failed(store, listing, problem)
            return
        # The review page may have withdrawn the approval meanwhile.
        if (store.application(listing["id"]) or {}).get("review_state") != "approved":
            self._emit("log", listing, message="approval withdrawn; not submitted")
            return
        self._submit(store, listing)

    def _apply_edits(self, store, listing: dict, app: dict) -> str:
        """Write your edits and the (possibly edited) cover letter into the
        held tab, on whatever page each lives. Returns why that was
        impossible, or "" when every one is in and the tab is back on its
        final page."""
        answers = app.get("answers") or []
        editor = reedit.ReEditor(
            self.bridge, answers, letter=app.get("cover_letter") or "",
            wait=self._wait, halted=self._halted,
            reattach=lambda index, text: self._reattach_letter(
                store, listing, index, text),
            page_load_secs=self.cfg.page_load_secs,
            max_pages=int(getattr(self.cfg, "max_pages_per_application", 8)))
        problem = editor.run()
        for step in editor.log:
            self._emit("log", listing, message=step)
        if not problem and editor.edits:
            store.set_answers(listing["id"], answers)
        return problem

    def _refill(self, store, listing: dict, app: dict, control) -> str:
        """Reopen the posting and walk it again from the recorded answers,
        your edits winning; then check they are what the form holds."""
        from .deterministic import AutofillAgent, letter_file
        answers = app.get("answers") or []
        edits = reedit.pending_edits(answers, app.get("cover_letter") or "")
        if any(e.answer.get("source") == "cover_letter" for e in edits):
            # The upload is the file on disk: rewrite it with the new text.
            letter_file(store, listing, app["cover_letter"], rewrite=True)
        self._open(listing)
        agent = AutofillAgent(store, self.cfg, self.bridge, control=control,
                              on_event=self.on_event, known_answers=answers)
        result = agent.apply(listing)
        if result.status != "prepared" or not result.at_submit:
            return "could not get back to the submit page: " + result.reason
        got = {reedit.label_key(a.get("label")): a for a in result.answers}
        for edit in edits:
            now = got.get(reedit.label_key(edit.label)) or {}
            if not reedit.value_stuck(edit.value, now.get("value") or "", edit.kind):
                return (f"after reopening, {edit.label!r} holds "
                        f"{now.get('value')!r}, not your edit {edit.value!r}")
        return reedit.ReEditor(self.bridge, answers,
                               letter=app.get("cover_letter") or "").check_review()

    def _reattach_letter(self, store, listing: dict, index, text: str) -> bool:
        from .deterministic import letter_file
        if not text:
            return True
        if not letter_file(store, listing, text, rewrite=True):
            return False
        done = self.bridge.run_command(
            "attach_file", {"index": index, "kind": "cover_letter",
                            "listing_id": listing["id"]}, timeout=45.0) or {}
        return bool(done.get("attached"))

    def _start_revision(self, listing_id: str):
        """Revise off the worker: `claude -p` can take minutes over a
        letter, and nothing about it needs the browser."""
        with self._revising_lock:
            running = self._revisions.get(listing_id)
            if running is not None and running.is_alive():
                return
            thread = threading.Thread(target=self._revise_in_background,
                                      args=(listing_id,), daemon=True,
                                      name=f"ajap-revise-{listing_id}")
            self._revisions[listing_id] = thread
        thread.start()

    def _revise_in_background(self, listing_id: str):
        store = self._store_factory()
        app = store.application(listing_id)
        if not app or app["review_state"] != "changes_requested":
            return
        try:
            self._revise(store, app)
        except Exception as e:
            log.exception("revising %s failed", listing_id)
            store.save_application(listing_id, review_state="pending")
            self._emit("error", listing_id=listing_id,
                       message=f"could not revise: {e}")

    def _wait_for_revisions(self, timeout: float = None):
        with self._revising_lock:
            threads = list(self._revisions.values())
        for thread in threads:
            thread.join(timeout)

    def _revise(self, store, app: dict):
        """Request changes: rewrite the cover letter and the model's flagged
        answers to your note, then send the recap again."""
        lid = app["listing_id"]
        listing = store.get_listing(lid) or {"id": lid}
        note = app.get("review_note") or ""
        answers = app.get("answers") or []
        text, why_not = "", ""
        try:
            from . import coverletter
            text, why_not = coverletter.attempt(self.cfg, store, listing,
                                                note=note)
        except ImportError:
            log.warning("no cover letter module; nothing to revise")
        if why_not:
            # No fallback writer: the earlier letter stays, and you are told.
            store.add_review_item(
                lid, "Cover letter not revised",
                f"{why_not}. The earlier letter (if any) is unchanged.",
                kind="note")
        revised = self._revise_answers(store, listing, answers, note)
        fields = {"review_state": "pending", "confident": False,
                  "answers": answers}
        if text:
            for answer in answers:
                if answer.get("source") == "cover_letter":
                    answer["flagged"] = True
            fields.update(cover_letter=text,
                          cover_letter_engine=config.normalize_cover_letter_engine(
                              getattr(self.cfg, "cover_letter_engine", "")))
            from .deterministic import letter_file
            letter_file(store, listing, text, rewrite=True)
        store.save_application(lid, **fields)
        store.set_status(lid, "awaiting_approval",
                         reason="revised" + (f": {note[:80]}" if note else ""))
        if getattr(self.cfg, "email_mode", "") == "when_waiting":
            self._send_digest(store)
        else:
            self._send_recap(store, lid)
        self._send_packet(store, lid)
        self._emit("awaiting_approval", listing, confident=False,
                   reason="revised to your note", revised=bool(text or revised),
                   answers_revised=revised)

    def _revise_answers(self, store, listing: dict, answers: list,
                        note: str) -> int:
        """Answer the model's flagged answers again with your note as the
        instruction. Each stays flagged — a revision is still the model's —
        and is marked `revised` so approval writes it into the form.
        Returns how many changed."""
        todo = [a for a in answers if a.get("source") == "model" and a.get("flagged")]
        if not (todo and note and getattr(self.cfg, "use_local_ai", False)):
            return 0
        from .deterministic import make_answerer
        answerer = make_answerer(store, self.cfg, listing)
        if answerer is None:
            return 0
        changed = 0
        for answer in todo:
            question = {"label": answer.get("label") or "",
                        "type": answer.get("type") or "",
                        "options": answer.get("options") or [],
                        "required": bool(answer.get("required"))}
            reply = answerer.revise(question, answer.get("value") or "", note)
            if reply and reply["answer"] != answer.get("value"):
                answer.update(value=reply["answer"], flagged=True, revised=True)
                if reply.get("note"):     # adapted from a saved paragraph
                    answer["note"] = reply["note"]
                changed += 1
        return changed

    # ------------------------------------------------------ remote sign-in

    def _name_auth_steps(self, store, listing: dict):
        """The walk parked: say precisely which sign-in step it is (an emailed
        or texted code, an authenticator, a security question, a sign-in),
        and email you at once — a code will not wait for a digest."""
        lid = listing["id"]
        items = store.review_items(lid, unresolved_only=True)
        steps = [i for i in items if i["kind"] in remoteauth.AUTH_KINDS]
        asked = [i for i in items if i["kind"] == "question"
                 and remoteauth.classify(None, i["question"]) == "security_question"]
        if not steps and not asked:
            return
        now = time.time()
        codes = [i for i in steps if i["kind"] == "verify"]
        if codes and self.bridge is not None:
            state = self.bridge.run_command("page_state", {}, timeout=10.0) or {}
            form = self.bridge.run_command("read_form", {}, timeout=10.0) or {}
            text = (self.bridge.run_command("page_text", {}, timeout=10.0)
                    or {}).get("text") or ""
            labels = [f.get("label") or "" for f in form.get("fields") or []]
            kind = remoteauth.classify(state.get("auth") or "verify_code", text,
                                       "\n".join(labels))
            for item in codes:
                fields = {"kind": kind, "created_at": now}
                if kind == "security_question":
                    question = next((l for l in labels if l), "")
                    fields["context"] = question or item.get("context") or ""
                store.update_review_item(item["id"], **fields)
        for item in asked:
            # Never guessed at or remembered: a security answer is a secret.
            store.update_review_item(item["id"], kind="security_question",
                                     context=item["question"], created_at=now)
        self._send_auth_request(store, lid)
        self._emit("log", listing, message="needs a sign-in step from you — "
                                           "you can finish it from the review page")

    def _service_remote_auth(self, store):
        """Act on the codes, sign-ins and answers you sent from the review
        page or the app, oldest first."""
        for item in store.review_items_in_auth_state("provided", "resend"):
            if self._halted():
                return
            listing = store.get_listing(item["listing_id"])
            if listing is None or listing.get("status") not in (
                    "needs_review", "awaiting_approval", "prepared"):
                store.update_review_item(item["id"], auth_state="", answer="")
                continue
            try:
                self._finish_auth_step(store, listing, item)
            except Exception as e:
                log.exception("remote sign-in step for %s failed", listing["id"])
                self._auth_refused(store, listing, item,
                                   f"AJAP hit an error: {type(e).__name__}")
            finally:
                if self.bridge is not None:
                    self.bridge.clear_job()

    def _finish_auth_step(self, store, listing: dict, item: dict):
        """Put what you sent into the held tab and see what the site says."""
        lid, kind = listing["id"], item["kind"]
        value = item.get("answer") or ""
        resend = item.get("auth_state") == "resend"
        store.update_review_item(item["id"], auth_state="applying")
        if self.bridge is None:
            self._auth_refused(store, listing, item, "no autofill bridge")
            return
        self._arm(store, listing)
        state = None if self._tab_released(store, lid) else self._probe_tab()
        if state is None:
            self._auth_tab_gone(store, listing, item)
            return
        step = self._auth_step()
        if resend:
            problem = step.resend()
            store.update_review_item(
                item["id"], auth_state="", answer="",
                auth_error=f"Could not ask for a new code: {problem}" if problem
                else "", created_at=item["created_at"] if problem else time.time())
            self._emit("log", listing, message=problem and
                       f"could not ask for a new code: {problem}" or
                       "asked the site to send a new code")
            return
        secrets_sent = [value]
        if kind == "login":
            site = remoteauth.site_for(item, listing)
            creds = store.get_credentials(site) or {}
            secrets_sent.append(creds.get("password") or "")
            problem = step.sign_in(creds.get("email") or "",
                                   creds.get("password") or "")
            store.update_credentials(
                site, status="failed" if problem else "signed_in",
                login_url=state.get("url") or listing.get("url") or "")
        else:
            problem = step.enter(kind, value)
        if problem:
            self._auth_refused(store, listing, item,
                               remoteauth.redact(problem, *secrets_sent))
            return
        store.resolve_review_item(item["id"], "entered")
        self._emit("log", listing, message="the site accepted what you sent — "
                                           "carrying on with the application")
        self._continue_after_auth(store, listing)

    def _auth_tab_gone(self, store, listing: dict, item: dict):
        """The held tab closed before your code or sign-in arrived."""
        lid = listing["id"]
        self._tab_reopened(store, lid)
        if item["kind"] == "login":
            # The details are in the credential store: the walk reopens the
            # posting and signs in with them.
            store.resolve_review_item(item["id"], "entered")
            self._continue_after_auth(store, listing)
            return
        # A code belongs to the session it was sent to, and that is gone.
        self._open(listing)
        state = self._probe_tab() or {}
        if state.get("auth") in ("verify_code", "sms", "mfa") \
                and item["kind"] in remoteauth.CODE_KINDS:
            problem = self._auth_step().resend()
            store.update_review_item(
                item["id"], auth_state="", answer="", created_at=time.time(),
                auth_error="The tab had closed, so that code could not be "
                           "used. AJAP reopened it and "
                           + ("asked for a new code — enter the newest one."
                              if not problem else
                              f"could not ask for a new code ({problem}) — "
                              "enter the newest code you have."))
            self._send_auth_request(store, lid)
            return
        # Reopened somewhere else: the walk signs in again and, if the site
        # wants a new code, parks on it and emails you.
        store.resolve_review_item(item["id"], "expired")
        self._continue_after_auth(store, listing)

    def _auth_refused(self, store, listing: dict, item: dict, why: str):
        """Back to you, with the site's reason."""
        store.update_review_item(item["id"], auth_state="", answer="",
                                 auth_error=why[:300])
        self._emit("auth_refused", listing, kind=item["kind"],
                   message=f"the site did not accept it: {why}")
        self._send_auth_request(store, listing["id"])
        self._chime()

    def _continue_after_auth(self, store, listing: dict):
        """Carry on with the application from the tab that just got past its
        sign-in step — right here, or next when the run is paused (or the
        engine needs the desktop, which only a run prepares)."""
        lid = listing["id"]
        if (store.application(lid) or {}).get("presence"):
            store.save_application(lid, presence="")
        self._at_mac.discard(lid)
        self._later.discard(lid)
        if (self.control.paused.is_set() and not self._on_review_thread()) \
                or (needs_desktop(self.cfg) and self._on_review_thread()):
            self.resume_application(lid)
            return
        self._apply_one(store, store.get_listing(lid) or listing, resume=True)

    def _auth_step(self) -> "remoteauth.AuthStep":
        return remoteauth.AuthStep(self.bridge, wait=self._wait,
                                   halted=self._halted,
                                   load_secs=self.cfg.page_load_secs)

    def _channel_send(self, name: str):
        """The notification channel's `name` function (Messages or email —
        notify.channel), or None when no channel is on or it lacks one."""
        module = notify.channel_module(self.cfg)
        send = getattr(module, name, None) if module is not None else None
        if module is not None and send is None:
            log.warning("the %s channel cannot %s", notify.channel(self.cfg),
                        name)
        return send

    def _sent_verb(self) -> str:
        return ("messaged" if notify.channel(self.cfg) == "imessage"
                else "emailed")

    def _send_auth_request(self, store, listing_id: str):
        """Message/email what the site wants — whatever email_mode says."""
        send = self._channel_send("send_auth_request")
        if send is None:
            return
        if send(self.cfg, store, listing_id):
            self._emit("log", listing_id=listing_id,
                       message=f"{self._sent_verb()} you for the sign-in step")

    # ------------------------------------------------------------- plumbing

    def _arm(self, store, listing: dict):
        """Point the bridge at this job. Before the tab opens, or its content
        script asks for a job that isn't set yet and does nothing."""
        if self.bridge is None:
            return
        docs = {d["kind"]: d["path"] for d in store.docs()}
        profile = store.profile_all()
        priority = [p.strip() for p in
                    (profile.get("school_options_priority") or "").split(",")
                    if p.strip()]
        self.bridge.set_job(
            listing.get("url", ""), profile, school_priority=priority,
            resume_path=docs.get("resume", ""),
            closest_match=uses_closest_match(self.cfg),
            never_submit=bool(getattr(self.cfg, "never_submit", True)),
            checkbox_mode=getattr(self.cfg, "checkbox_mode", "consent"),
            screening_note=self._screening_note(store, listing))

    def _screening_note(self, store, listing: dict) -> str:
        """"resume mentions <company>" when it does: the "have you worked
        here / been referred" answers then go to review, not straight in."""
        company = (listing.get("company") or "").strip()
        if not company:
            return ""
        if self._resume_text is None:
            from .deterministic import load_resume_text
            self._resume_text = load_resume_text(store, self.cfg)
        if fieldmap.company_mentioned(self._resume_text, company):
            return f"resume mentions {company}"
        return ""

    def _open(self, listing: dict):
        url = listing.get("url")
        if not url:
            return
        app = getattr(self.cfg, "browser_app", None) or "Google Chrome"
        if not browser.app_exists(app):
            available = browser.installed_browsers()
            raise RuntimeError(
                f"{app!r} is not installed — nothing will open. "
                + (f"Installed: {', '.join(available)}. Pick one in the "
                   "Browser dropdown." if available else
                   "No supported browser found."))
        # Both open Chromium on AJAP's own profile, with the extension loaded.
        settle = self.cfg.page_load_secs
        if getattr(self.cfg, "window_per_job", False) and not needs_desktop(self.cfg):
            # The extension fills a window it does not have to be in front of,
            # so it opens behind whatever you are doing unless you are watching.
            opened = browser.open_window(
                url, app=app, settle_secs=settle, cfg=self.cfg,
                background=not getattr(self.cfg, "watch_mode", False))
        else:
            # A screen-driving engine acts on whatever is in front, so it always
            # takes focus; only the DOM engine can work in a background tab.
            background = (not getattr(self.cfg, "watch_mode", False)
                          and not needs_desktop(self.cfg))
            opened = browser.open_url(url, settle_secs=settle,
                                      background=background, app=app,
                                      cfg=self.cfg)
        if opened is False:
            raise RuntimeError(f"could not launch {app} to open the posting")

    def _prepare_desktop(self):
        if self._executor is None:
            self._executor = self.executor_factory()
            problem = permissions.check_executor(self._executor)
            if problem:
                self._executor = None  # re-check once permission is granted
                raise RuntimeError(problem)
        # Chrome may live on a different display than last time.
        follow = getattr(getattr(self._executor, "screen", None), "follow", None)
        if follow:
            follow()
        # Only the api engine talks to OpenAI in this process; the Codex
        # engine's model lives in the codex CLI and needs no API client (or
        # OPENAI_API_KEY, which openai.OpenAI() would demand).
        if self._client is None and getattr(self.cfg, "engine", "") != "codex":
            self._client = self.client_factory()

    def _probe_tab(self):
        """The held tab's page_state, or None if it does not answer."""
        if self.bridge is None:
            return None
        deadline = time.time() + TAB_PROBE_SECS
        while time.time() < deadline and not self._halted():
            state = self.bridge.run_command("page_state", {}, timeout=5.0)
            if state and not state.get("error"):
                return state
            self._wait(0.5)
        return None

    # The review service runs while no run is going — usually with
    # control.stopped still set from the last Stop — so it answers to its own
    # event rather than the worker's.
    def _on_review_thread(self) -> bool:
        return threading.current_thread() is self._review_thread

    def _halted(self) -> bool:
        return (self._review_stop if self._on_review_thread()
                else self.control.stopped).is_set()

    def _wait(self, secs: float):
        (self._review_stop if self._on_review_thread()
         else self.control.stopped).wait(secs)

    def _job_control(self) -> Control:
        return Control() if self._on_review_thread() else self.control

    def _tab_answers(self) -> bool:
        return self._probe_tab() is not None

    @staticmethod
    def _at_submit(state: dict) -> bool:
        return bool(state.get("submit_label")) or flow.decide(state).final

    def _close_tab(self, listing: dict):
        close_job_tabs(self.bridge, listing,
                       app=getattr(self.cfg, "browser_app", None))

    def _close_finished_tabs(self, store) -> int:
        """Close the tabs of jobs finished some other way — skipped on the
        review page or by text, archived or deleted by Donna — and, on the
        first pass, the ones left over from before. Each job once: a posting
        you reopen yourself afterwards stays open. Returns the jobs swept."""
        now = time.time()
        if now - getattr(self, "_swept_at", 0.0) < SWEEP_EVERY_SECS:
            return 0
        self._swept_at = now
        if getattr(getattr(self.bridge, "state", None), "close_tabs",
                   None) is None or not hasattr(store, "conn"):
            return 0
        swept = self.__dict__.setdefault("_swept", set())
        count = 0
        for listing in finished_recently(store, now - SWEEP_DAYS * 86400):
            if listing["id"] not in swept:
                swept.add(listing["id"])
                # Queued for the extension only: a sweep must not sit through
                # AppleScript timeouts for jobs whose tabs are long gone.
                close_job_tabs(self.bridge, listing, fallback=False)
                count += 1
        if count:
            log.info("queued the tabs of %d finished job(s) to close", count)
        return count

    def _send_recap(self, store, listing_id: str):
        send = self._channel_send("send_recap")
        if send is not None:
            send(self.cfg, store, listing_id)

    def _send_packet(self, store, listing_id: str):
        """The review packet (packet.py): written for the review page and
        texted to this person when it changed. Never fails a job."""
        try:
            if packet.deliver(self.cfg, store, listing_id):
                self._emit("log", listing_id=listing_id,
                           message="texted you the review packet (PDF)")
        except Exception as e:
            log.warning("review packet for %s failed: %s", listing_id, e)

    def _send_digest(self, store):
        """One message/email of everything waiting on you (email_mode
        "when_waiting")."""
        send = self._channel_send("send_digest")
        if send is None:
            return
        if send(self.cfg, store):
            self._emit("log", message=f"{self._sent_verb()} a digest of what "
                                      "waits on you")

    def _chime(self):
        if getattr(self.cfg, "notify_on_ready", True):
            notify.ping(getattr(self.cfg, "notify_sound", notify.DEFAULT_SOUND))

    def _emit(self, etype: str, listing: dict = None, **fields):
        event = {"type": etype}
        if listing:
            event.update(listing_id=listing.get("id"),
                         company=listing.get("company"),
                         title=listing.get("title"))
        event.update(fields)
        try:
            self.on_event(event)
        except Exception:
            log.exception("event handler failed on %s", etype)
