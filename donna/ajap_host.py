"""AJAP, run headlessly inside the Donna daemon — no Tk window.

This Mac is always on and nobody opens the AJAP app, so the daemon hosts what
the window used to (ajap/gui/app.py): per person, AJAP's own Controller —
through ajap.crew.Crew, exactly one stack each — with

  * their bridge on their own port (38765 for person 1, then 38767, ...), started with
    the daemon so the extension in their Chrome profile can call in;
  * the review service (approved applications are submitted between runs,
    sign-in codes typed into held tabs) — also started with the daemon, so an
    "approve 2" texted at midnight goes through;
  * the review web page (one server for the household, review_port 38766)
    and scheduled discovery, when the shared config turns them on;
  * the run itself, started / paused / resumed / stopped by text through
    Donna's tools (ajap_start, ajap_pause, ...).

Everything AJAP already does is unchanged: pacing (max_per_hour/day), the
submit mode, the first-N approval warm-up, review packets, held tabs, each
person's browser_app + chrome_profile. The one change for a headless Mac:
watch_mode is off, so each job's window opens in the background.

Messages have one owner — Donna's loop (daemon.ajap_first answers AJAP's
Q/C/A replies, daemon.ajap_service sends its questions) — so the hosted
controllers never start their own messages thread (HostedController).

"Apply to 5 today" is a run target: once that many applications went
through (submitted, or filled and waiting on the person) since it was set,
the run stops itself and Donna says so. What each person last asked for is
kept in their Donna state (kb "ajap_run"), so a daemon restart picks a run
back up (settings.ajap_autostart).
"""
from __future__ import annotations

import copy
import json
import logging
import re
import threading
import time
from contextlib import closing

from ajap.controller import Controller, needs_desktop

log = logging.getLogger("donna.ajap_host")

STATE_KEY = "ajap_run"
# Statuses that count toward a target: the application went through, or is
# filled in and waiting on the person.
COUNTED = ("applied", "awaiting_approval", "prepared", "needs_review")
# A target run that keeps failing stops after this many attempts per target.
ATTEMPTS_PER_TARGET = 3
TARGET_REASON = "target reached"


def _today(now: float = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now or time.time()))


def _clock(ts: float) -> str:
    return time.strftime("%-I:%M %p", time.localtime(ts))


class HostedController(Controller):
    """AJAP's Controller, as the daemon runs it: Donna owns Messages, and a
    run may carry a target ("apply to 5")."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.target = 0
        self.target_since = 0.0
        # Batch review: after batch_size processed applications no new one
        # starts (batch_hold) until the person went through what waits on
        # them. Approvals keep being submitted meanwhile — the worker still
        # services reviews every step; only new jobs wait.
        self.batch_size = 0
        self.batch_since = 0.0
        self.batch_hold = False

    def _start_messages(self):
        """Never a second reader of the chats: the daemon's loop reads the
        replies (ajap_first) and texts AJAP's questions (ajap_service)."""
        return

    def set_target(self, count: int, since: float = None):
        self.target = max(0, int(count or 0))
        self.target_since = float(since or time.time())

    def progress(self, store) -> tuple:
        """(counted, attempted) applications since the target was set."""
        if not self.target_since:
            return 0, 0
        rows = store.conn.execute(
            "SELECT l.status FROM listings l WHERE EXISTS (SELECT 1 FROM "
            "apply_log a WHERE a.listing_id = l.id AND a.started_at >= ?)",
            (self.target_since,)).fetchall()
        statuses = [r[0] for r in rows]
        return sum(1 for s in statuses if s in COUNTED), len(statuses)

    def set_batch(self, size: int, since: float = None, hold: bool = False):
        self.batch_size = max(0, int(size or 0))
        self.batch_since = float(since or time.time())
        self.batch_hold = bool(hold)

    def release_batch(self):
        """The next batch: counting starts again now."""
        self.batch_since = time.time()
        self.batch_hold = False

    def batch_progress(self, store) -> int:
        """Applications processed (settled, whatever the outcome) this batch."""
        if not self.batch_since:
            return 0
        return store.conn.execute(
            "SELECT COUNT(*) FROM listings l WHERE l.status NOT IN "
            "('queued', 'applying') AND EXISTS (SELECT 1 FROM apply_log a "
            "WHERE a.listing_id = l.id AND a.started_at >= ?)",
            (self.batch_since,)).fetchone()[0]

    def _room_for_another(self, store) -> bool:
        if self.batch_hold:
            return False
        if self.batch_size > 0:
            done = self.batch_progress(store)
            if done >= self.batch_size:
                self.batch_hold = True
                self._emit("batch_done", processed=done,
                           size=self.batch_size, since=self.batch_since)
                return False
        if self.target > 0:
            done, tried = self.progress(store)
            if done >= self.target or tried >= self.target * ATTEMPTS_PER_TARGET:
                self._emit("target_reached", count=done, target=self.target,
                           attempted=tried)
                self.stop(reason=f"{TARGET_REASON}: {done} of {self.target}"
                          + (f" after {tried} tries" if done < self.target
                             else ""))
                return False
        return super()._room_for_another(store)


REQUEUE_FILE = "ajap_requeue.json"


def _data_root() -> str:
    from ._cap_browser import data_root
    return data_root()


def _requeue_one(store, job) -> int:
    """Put one job back at the front of the queue to be done from scratch.
    1 when requeued, 0 when unknown or already applied."""
    job = job if isinstance(job, dict) else {"id": job}
    lid = job.get("id") or ""
    row = store.get_listing(lid)
    if row is None or row["status"] == "applied":
        return 0
    url = (job.get("url") or "").strip()
    ids = [lid]
    if url and url != row["url"]:
        new = store.replace_listing(lid, url)
        if new is None:
            return 0
        lid = new["id"]
        ids.append(lid)
    for table in ("review_items", "msg_items"):
        for one in ids:
            try:
                store.conn.execute(f"DELETE FROM {table} WHERE listing_id=?",
                                   (one,))
            except Exception:
                pass                  # an older database without it
    # The letter stays (it was written for this job) and so do your edits
    # (saved to Q&A memory too, and written back over the new walk); the rest
    # is redone.
    from ajap import webreview
    app = store.application(lid) or {}
    kept = webreview.user_edits(app.get("answers"))
    webreview.remember_answers(store, [webreview.remember_edit(dict(a))
                                       for a in kept])
    store.conn.execute(
        "UPDATE applications SET answers=?, confident=0, review_state='none',"
        " review_note=NULL, presence='' WHERE listing_id=?",
        (json.dumps(kept), lid))
    store.conn.commit()
    store.set_status(lid, "queued", reason=job.get("reason") or
                     "re-queued to redo with the fixed walk")
    store.send_to_front(lid)
    return 1


def _client_factory():
    import openai  # only the GPT computer-use engine needs it
    return openai.OpenAI()


def _no_executor():
    raise RuntimeError("the screen-driving engines need the AJAP app; "
                       "headless runs use the autofill engine")


class AjapHost:
    """Everyone's AJAP stack inside the daemon. `hub` is daemon.Donna (kb,
    event); `crew` / `household` / `bridge_factory` are for tests."""

    def __init__(self, hub, household=None, crew=None, review_page=True,
                 discovery=True, bridge_factory=None):
        self.hub = hub
        self._bridge_factory = bridge_factory
        self._household = household
        self._crew = crew
        self._review_page = review_page
        self._discovery = discovery
        self.review_server = None
        self.review_error = ""
        self.poller = None
        self._lock = threading.RLock()
        self._closing = False
        self.app_open = False           # the AJAP app holds the ports
        self._expect_stop = {}          # pid -> why we asked it to stop
        self.last = {}                  # pid -> {event type: event}
        self.current = {}               # pid -> job being filled
        self.submitted = {}             # pid -> count since the daemon started

    # ------------------------------------------------------------ wiring
    @property
    def household(self):
        if self._household is None:
            from ajap import config, people
            shared = config.AppConfig.load()
            # Nobody watches this Mac: every job's window opens behind.
            shared.watch_mode = False
            self._household = people.Household.load(shared=shared)
        return self._household

    @property
    def crew(self):
        with self._lock:
            if self._crew is None:
                from ajap.crew import Crew
                self._crew = Crew(self.household, _client_factory,
                                  _no_executor, on_event=self._on_event,
                                  shared=self.household.shared_config(),
                                  controller_class=HostedController,
                                  bridge_factory=self._bridge_factory)
            return self._crew

    def people(self) -> list:
        return list(self.household.ids)

    @property
    def ops(self):
        """Every AJAP endpoint by text (ajap_ops.Ops)."""
        if getattr(self, "_ops", None) is None:
            from .ajap_ops import Ops
            self._ops = Ops(self, self.hub)
        return self._ops

    def reload_config(self) -> list:
        """Settings changed (config.json / people.json): every stack takes
        them; a person whose own settings changed gets a fresh stack
        (restarted if it was running — Crew.reload)."""
        from ajap import config, people
        shared = config.AppConfig.load()
        shared.watch_mode = False
        household = people.Household.load(shared=shared)
        with self._lock:
            self._household = household
            if self._crew is None:
                return []
            changed = self._crew.reload(household, shared=shared)
            for pid in self.people():
                ctl = self._crew._existing(pid)
                if ctl is not None:
                    ctl.batch_size = int(getattr(ctl.cfg, "review_batch_size",
                                                 0) or 0)
            return changed

    def controller(self, person_id: str):
        """This person's controller (made on first use), or None."""
        if person_id not in self.people():
            return None
        try:
            return self.crew.controller(person_id)
        except Exception as e:
            log.warning("no AJAP controller for %s: %s", person_id, e)
            return None

    def cfg(self, person_id: str):
        return self.crew.config(person_id)

    def _kb(self, person_id: str):
        fn = getattr(self.hub, "kb", None)
        return fn(person_id) if fn else None

    def _state(self, person_id: str) -> dict:
        k = self._kb(person_id)
        return dict((k.get(STATE_KEY) if k else None) or {})

    def _save(self, person_id: str, **fields) -> None:
        k = self._kb(person_id)
        if k is None:
            return
        state = self._state(person_id)
        state.update(fields, updated=time.time())
        k.set(STATE_KEY, state)

    # ------------------------------------------------------------ services
    def start_services(self) -> None:
        """Bridges and the review service for everyone, the review page and
        discovery when configured. Each failure is logged, never fatal.

        When the AJAP app is open it owns the bridge ports, and with them the
        queue, the review page and discovery: the host then steps aside
        (app_open) and tries again from housekeeping once the app is gone."""
        self.app_open = False
        for pid in self.people():
            try:
                self._bring_up(pid)
            except Exception as e:
                log.warning("AJAP services for %s failed: %s", pid, e)
        if self.app_open:
            log.warning("the AJAP app owns the queue right now; Donna hosts "
                        "it once the app is closed")
            return
        self._start_shared()

    def _bring_up(self, person_id: str) -> bool:
        if self.crew.bridge(person_id) is None:
            why = self.crew.bridge_error(person_id)
            if "another running copy of AJAP" in why:
                self.app_open = True
            log.warning("AJAP bridge for %s not started: %s", person_id, why)
            return False
        self.crew.start_review_service([person_id])
        return True

    def _start_shared(self) -> None:
        if self._review_page and self.review_server is None:
            self._start_review_server()
        if self._discovery and self.poller is None:
            self._start_poller()

    def _retry(self) -> None:
        """Bridges that could not bind (the app was open): try again, with a
        fresh stack, so the controller gets the bridge."""
        crew = self._crew
        if crew is None:
            return
        missing = [pid for pid in self.people()
                   if pid in crew._bridges and crew._bridges[pid] is None
                   and not self.is_running(pid)]
        if not missing:
            return
        self.app_open = False
        for pid in missing:
            with crew._lock:
                crew._release(pid)
            try:
                if self._bring_up(pid):
                    log.info("AJAP bridge for %s is up now", pid)
            except Exception as e:
                log.info("AJAP bridge retry for %s failed: %s", pid, e)
        if not self.app_open:
            self._start_shared()

    def _start_review_server(self) -> None:
        shared = self.household.shared_config()
        if not getattr(shared, "review_enabled", False):
            return
        cfgs = [self.cfg(pid) for pid in self.people()]
        if not any(getattr(c, "review_password_hash", "") for c in cfgs):
            return
        try:
            from ajap import webreview
            if len(cfgs) > 1:
                server = webreview.ReviewServer(self.household)
            else:
                pid = self.people()[0]
                person = self.household.require(pid)
                server = webreview.ReviewServer(cfgs[0],
                                                store_factory=person.store)
            if server.start() is False:
                self.review_error = (f"port {shared.review_port} may be in "
                                     "use (is the AJAP app open?)")
                log.warning("review page not started: %s", self.review_error)
                return
            self.review_server = server
            log.info("review page up on port %s", shared.review_port)
        except Exception as e:
            self.review_error = str(e)
            log.warning("review page not started: %s", e)

    def _start_poller(self) -> None:
        shared = self.household.shared_config()
        if not getattr(shared, "auto_poll", False):
            return
        try:
            from ajap.sources import Poller
            self.poller = Poller(
                cfg=shared, household=self.household
                if len(self.people()) > 1 else None)
            self.poller.start()
            log.info("scheduled job discovery on (every %ss)",
                     shared.poll_interval_secs)
        except Exception as e:
            self.poller = None
            log.warning("job discovery not started: %s", e)

    def apply_requeues(self, path: str = None) -> dict:
        """Jobs a task asked to have redone on the code that is starting now.

        A fix to how applications are filled only loads at Donna's next
        restart; re-queuing the jobs it fixes before then would have the old
        code fill them again. So the task writes REQUEUE_FILE instead:
        {"<person>": [{"id": ..., "url": optional employer link}, ...]}, and
        the new code applies it here, before any run starts: each job goes
        back to the front of the queue with nothing of its last pass kept
        (a new link replaces the old one, keeping its board link), and a
        batch that was waiting on those very jobs no longer holds the run.
        Returns {person: count}; the file is renamed so it runs once."""
        import json
        import os
        path = path or os.path.join(_data_root(), REQUEUE_FILE)
        if not os.path.exists(path):
            return {}
        try:
            with open(path, encoding="utf-8") as fh:
                wanted = json.load(fh) or {}
            os.replace(path, path + f".done-{int(time.time())}")
        except (OSError, ValueError) as e:
            log.warning("requeue file unreadable: %s", e)
            return {}
        done = {}
        for pid, jobs in wanted.items():
            if pid not in self.people() or not isinstance(jobs, list):
                continue
            try:
                with closing(self.household.require(pid).store()) as st:
                    done[pid] = sum(_requeue_one(st, job) for job in jobs)
            except Exception as e:
                log.warning("requeue for %s failed: %s", pid, e)
                continue
            if done[pid]:
                batch = self._state(pid).get("batch") or {}
                if batch.get("state") == "reviewing":
                    self._save(pid, batch={"state": "running",
                                           "since": time.time()})
                log.info("AJAP requeued %d job(s) for %s to redo", done[pid], pid)
        return done

    def autostart(self) -> list:
        """Pick up the runs people had going before the daemon restarted."""
        try:
            self.apply_requeues()
        except Exception as e:          # never keeps a run from starting
            log.warning("requeues not applied: %s", e)
        started = []
        for pid in self.people():
            state = self._state(pid)
            want = state.get("want")
            if want not in ("running", "paused"):
                continue
            target = int(state.get("target") or 0)
            if target and state.get("target_day") != _today():
                # "5 today" was yesterday's; don't run on into today.
                self._save(pid, want="stopped", target=0)
                continue
            line = self._start(pid, target, state.get("target_since"),
                               persist=False)
            if self.is_running(pid):
                if want == "paused":
                    self.controller(pid).pause()
                started.append(pid)
                log.info("AJAP picked up %s's run: %s", pid, line)
            else:
                log.warning("AJAP could not pick up %s's run: %s", pid, line)
        return started

    def housekeeping(self, now: float = None) -> int:
        """Daily, as the app did at launch: drop the recaps of applications
        submitted past recap_retention_days. Returns how many went."""
        now = time.time() if now is None else now
        if now - getattr(self, "_last_retry", 0.0) >= 60:
            self._last_retry = now
            try:
                self._retry()
            except Exception as e:
                log.info("AJAP retry failed: %s", e)
        if now - getattr(self, "_last_purge", 0.0) < 86400:
            return 0
        self._last_purge = now
        removed = 0
        for pid in self.people():
            try:
                with closing(self.household.require(pid).store()) as store:
                    purge = getattr(store, "purge_old_recaps", None)
                    if purge is not None:
                        removed += int(purge(self.cfg(pid)
                                             .recap_retention_days) or 0)
            except Exception as e:
                log.warning("purging %s's old recaps failed: %s", pid, e)
        return removed

    def shutdown(self) -> None:
        """Daemon exit: stop the stacks but keep what people asked for, so
        the next start picks their runs back up."""
        self._closing = True
        if self.poller is not None:
            self.poller.stop()
            self.poller = None
        if self.review_server is not None:
            try:
                self.review_server.stop()
            except Exception as e:
                log.info("stopping the review page: %s", e)
            self.review_server = None
        if self._crew is not None:
            try:
                self._crew.shutdown()
            except Exception as e:
                log.warning("AJAP shutdown failed: %s", e)

    # ------------------------------------------------------------ control
    def is_running(self, person_id: str) -> bool:
        ctl = self._crew and self._crew._existing(person_id)
        return bool(ctl is not None and ctl.is_running)

    def is_paused(self, person_id: str) -> bool:
        ctl = self._crew and self._crew._existing(person_id)
        return bool(ctl is not None and ctl.is_running
                    and ctl.control.paused.is_set())

    def _why_not(self, person_id: str) -> str:
        """Why this person's run cannot start ("" when it can)."""
        cfg = self.cfg(person_id)
        if needs_desktop(cfg):
            return (f"the {cfg.engine} engine drives the screen, which needs "
                    "the AJAP app; switch to the autofill engine to run "
                    "headless")
        if getattr(cfg, "engine", "") == "autofill" and \
                self.crew.bridge(person_id) is None:
            why = self.crew.bridge_error(person_id) or "not started"
            if "another running copy of AJAP" in why:
                return ("the AJAP app is open on the Mac and runs the queue "
                        "itself — press Start there, or quit it and I'll "
                        "take over within a minute")
            return "the extension link isn't up: " + why
        person = self.household.require(person_id)
        with closing(person.store()) as store:
            if not store.profile_all():
                return "their AJAP profile is empty, so every form would be blank"
            if not store.counts().get("queued"):
                return "nothing is queued to apply to"
        return ""

    def start(self, person_id: str, limit: int = 0) -> str:
        return self._start(person_id, int(limit or 0))

    def _start(self, person_id: str, limit: int = 0, since: float = None,
               persist: bool = True) -> str:
        if person_id not in self.people():
            return "AJAP isn't set up for them."
        ctl = self.controller(person_id)
        if ctl is None:
            return "AJAP couldn't be loaded for them."
        with self._lock:
            if limit:
                since = since or time.time()
                ctl.set_target(limit, since)
            elif not ctl.is_running:
                ctl.set_target(0)
            if not ctl.is_running:
                batch = self._state(person_id).get("batch") or {}
                reviewing = batch.get("state") == "reviewing"
                ctl.set_batch(int(getattr(ctl.cfg, "review_batch_size", 0)
                                  or 0),
                              batch.get("since") if reviewing else None,
                              hold=reviewing)
            if ctl.is_running:
                if ctl.control.paused.is_set():
                    ctl.resume()
                if persist:
                    self._save(person_id, want="running", target=ctl.target,
                               target_since=ctl.target_since,
                               target_day=_today(ctl.target_since or None))
                return "Already running" + self._target_note(person_id) + "."
            why = self._why_not(person_id)
            if why:
                return f"Not started: {why}."
            if person_id not in self.crew.start([person_id]):
                return "Not started: " + (self._last_error(person_id)
                                          or "AJAP refused to start.")
            if persist:
                self._save(person_id, want="running", target=ctl.target,
                           target_since=ctl.target_since,
                           target_day=_today(ctl.target_since or None))
        cfg = ctl.cfg
        mode = ("submits confident ones itself (after the first-applications "
                "approval warm-up)" if cfg.submit_mode == "auto"
                else "holds every application for approval")
        pace = []
        if int(getattr(cfg, "max_per_hour", 0) or 0):
            pace.append(f"{cfg.max_per_hour}/hour")
        if int(getattr(cfg, "max_per_day", 0) or 0):
            pace.append(f"{cfg.max_per_day}/day")
        return ("Started" + self._target_note(person_id) + f"; it {mode}"
                + (f", paced at {', '.join(pace)}" if pace else "")
                + "; windows open in the background.")

    def _target_note(self, person_id: str) -> str:
        ctl = self._crew and self._crew._existing(person_id)
        if ctl is None or not ctl.target:
            return ""
        with closing(self.household.require(person_id).store()) as store:
            done, _ = ctl.progress(store)
        return f" (target {ctl.target}, {done} done so far)"

    def stop(self, person_id: str, reason: str = "stopped by you") -> str:
        ctl = self._crew and self._crew._existing(person_id)
        self._save(person_id, want="stopped", target=0, batch={})
        if ctl is None or not ctl.is_running:
            return "Not running."
        self._expect_stop[person_id] = reason
        self.crew.stop([person_id], reason=reason)
        cur = self.current.get(person_id)
        return ("Stopped" + (f"; {cur} goes back in the queue unless it had "
                             "already finished" if cur else "")
                + ". Approvals keep being submitted in the background.")

    def pause(self, person_id: str) -> str:
        ctl = self._crew and self._crew._existing(person_id)
        if ctl is None or not ctl.is_running:
            return "Not running, so nothing to pause."
        if ctl.control.paused.is_set():
            return "Already paused."
        ctl.pause()
        self._save(person_id, want="paused")
        return "Paused (the job in flight stops where it is)."

    def resume(self, person_id: str) -> str:
        ctl = self._crew and self._crew._existing(person_id)
        if ctl is None or not ctl.is_running:
            return "Not running — start it instead."
        if not ctl.control.paused.is_set():
            return "Already running."
        ctl.resume()
        self._save(person_id, want="running")
        return "Resumed."

    # ------------------------------------------------------------ status
    def _last_error(self, person_id: str) -> str:
        ev = self.last.get(person_id, {}).get("error")
        return str((ev or {}).get("message") or "")

    def status(self, person_id: str) -> str:
        """One or two lines on the run, for the brain."""
        if person_id not in self.people():
            return "AJAP isn't set up for them."
        ctl = self._crew and self._crew._existing(person_id)
        running = bool(ctl is not None and ctl.is_running)
        lines = []
        if not running:
            stopped = self.last.get(person_id, {}).get("stopped")
            why = (stopped or {}).get("reason") or ""
            lines.append("Run: stopped" + (f" ({why})" if why else "")
                         + ". Start it with ajap_start.")
        else:
            paused = ctl.control.paused.is_set()
            cur = self.current.get(person_id)
            pace = self.last.get(person_id, {}).get("pace_wait")
            state = "paused" if paused else "running"
            if not paused and cur:
                state += f", filling {cur} now"
            elif not paused and pace and pace.get("until", 0) > time.time():
                state += (", waiting out the pace limit until "
                          + _clock(pace["until"]))
            elif not paused:
                state += ", between jobs"
            if ctl.batch_hold:
                state += (", holding new applications until they've gone "
                          "through the batch list (ajap_batch continue "
                          "resumes)")
            elif ctl.batch_size:
                with closing(self.household.require(person_id).store()) as st:
                    n = ctl.batch_progress(st)
                state += f", batch {n}/{ctl.batch_size}"
            lines.append("Run: " + state + self._target_note(person_id) + ".")
        n = self.submitted.get(person_id, 0)
        if n:
            lines.append(f"Submitted since Donna started: {n}.")
        bridge = self._crew and self._crew._bridges.get(person_id)
        if bridge is not None:
            hits = getattr(getattr(bridge, "state", None), "hits", {}) or {}
            heard = sum(int(v or 0) for v in hits.values())
            lines.append(f"Extension link: listening on port {bridge.port}; "
                         + ("the extension has called in." if heard else
                            "the extension hasn't called in yet (it does "
                            "once a job's window opens)."))
        elif self._crew is not None and person_id in self._crew._bridges:
            lines.append("Extension link: down — "
                         + (self._crew._bridge_errors.get(person_id) or "?"))
        return "\n".join(lines)

    # ------------------------------------------------------------ events
    def _on_event(self, person_id: str, event: dict) -> None:
        etype = str(event.get("type") or "")
        if etype != "log":
            self.last.setdefault(person_id, {})[etype] = dict(event,
                                                                at=time.time())
            log.info("AJAP %s: %s %s", person_id, etype, " ".join(
                str(event.get(k)) for k in ("company", "reason", "message")
                if event.get(k))[:200])
        if etype == "applying":
            label = event.get("company") or "a job"
            if event.get("title"):
                label += f" ({event['title']})"
            self.current[person_id] = label
        elif etype in ("awaiting_approval", "needs_review", "skipped",
                       "submitted", "error", "halted", "stopped",
                       "submit_failed"):
            if etype != "error" or event.get("listing_id"):
                self.current.pop(person_id, None)
        if etype == "submitted":
            self.submitted[person_id] = self.submitted.get(person_id, 0) + 1
        if etype == "stopped":
            self._on_stopped(person_id, str(event.get("reason") or ""))
        if etype == "batch_done" and not self._closing:
            threading.Thread(target=self._on_batch_done,
                             args=(person_id, event), daemon=True,
                             name="donna-ajap-batch").start()

    # ------------------------------------------------------------ batches
    def _on_batch_done(self, person_id: str, event: dict) -> None:
        """A batch is processed: text the numbered list of what waits on
        them, or — nothing waiting — go straight on to the next batch."""
        ctl = self._crew and self._crew._existing(person_id)
        if ctl is None:
            return
        try:
            text = self.ops.pending(person_id)      # remembers the numbers
            with closing(self.household.require(person_id).store()) as st:
                ids = self.ops.pending_ids(st)
                went = st.conn.execute(
                    "SELECT COUNT(*) FROM listings WHERE status='applied' AND "
                    "applied_at >= ?", (float(event.get("since") or 0),)
                ).fetchone()[0]
        except Exception as e:
            log.warning("batch list for %s failed: %s", person_id, e)
            ctl.release_batch()
            return
        n = int(event.get("processed") or 0)
        if not ids:
            ctl.release_batch()
            self._save(person_id, batch={"state": "running",
                                         "since": ctl.batch_since})
            log.info("batch of %d for %s: nothing waiting; next batch", n,
                     person_id)
            return
        self._save(person_id, batch={"state": "reviewing",
                                     "since": ctl.batch_since,
                                     "ids": ids[:25], "at": time.time()})
        head = (f"Batch done: {n} processed"
                + (f", {went} went through on their own" if went else "")
                + f". {len(ids)} need{'s' if len(ids) == 1 else ''} you "
                "before I start the next one:")
        # Examples with their own job numbers (the same # every AJAP text
        # about that job uses).
        nums = re.findall(r"^#(\d+) ", text, re.M) or ["1"]
        a, b = nums[0], nums[-1]
        show = f"show me {a} and {b}" if a != b else f"show me {a}"
        tail = (f'Reply with the job #: "{show}", "approve {a}", '
                f'"skip {b}", or "continue".')
        plain = f"{head}\n{text}\n{tail}"
        event = getattr(self.hub, "event", None)
        if event is not None:
            # In Donna's voice (and after any reply she is in the middle
            # of: an event turn waits its turn), the numbered lines as is.
            event(person_id,
                  f"AJAP finished a batch: {n} processed"
                  + (f", {went} submitted on their own" if went else "")
                  + f"; it is holding new ones until they go through these "
                  f"{len(ids)}. Text them the list below with a one-line "
                  "intro and a one-line close in your voice and their style "
                  f"(how to answer, with the job #: \"{show}\", \"approve "
                  f"{a}\", \"skip {b}\", or \"continue\"). Keep every line "
                  "exactly as written, #number first — each job's # is the "
                  "same one every AJAP text about it uses, and their "
                  "replies use it. Send it as one text; don't call "
                  "ajap_pending.\n" + text,
                  plain)
            return
        send = getattr(self.hub, "send", None)
        if send is not None:
            send(person_id, plain)

    def batch_check(self, person_id: str) -> str:
        """After an action on a job: once nothing from the batch list still
        waits on them, the next batch starts. "" while it doesn't."""
        batch = self._state(person_id).get("batch") or {}
        ctl = self._crew and self._crew._existing(person_id)
        if batch.get("state") != "reviewing" or ctl is None:
            return ""
        with closing(self.household.require(person_id).store()) as st:
            still = set(self.ops.pending_ids(st))
        if still & set(batch.get("ids") or []):
            return ""
        return self.batch_continue(person_id)

    def batch_continue(self, person_id: str) -> str:
        ctl = self._crew and self._crew._existing(person_id)
        if ctl is None or not ctl.is_running:
            self._save(person_id, batch={})
            return "The run isn't going — start it to begin the next batch."
        was = ctl.batch_hold
        ctl.release_batch()
        self._save(person_id, batch={"state": "running",
                                     "since": ctl.batch_since})
        return ("Batch list done — the next batch is under way."
                if was else "Carrying on.")

    def _on_stopped(self, person_id: str, reason: str) -> None:
        asked = self._expect_stop.pop(person_id, None)
        if self._closing or asked is not None:
            return
        # It stopped by itself: a target reached, or something only a person
        # can fix (a halting error). Either way the run is over.
        self._save(person_id, want="stopped", target=0)
        if reason.startswith(TARGET_REASON):
            event = (f"AJAP (their job-application bot) just finished the run "
                     f"they asked for: {reason}. Tell them in one short text "
                     "— what went through and what (if anything) waits on "
                     "them; check ajap_status if you need the details.")
            fallback = f"AJAP's done: {reason}."
        else:
            event = (f"AJAP (their job-application bot) stopped on its own: "
                     f"{reason or 'no reason given'}. Tell them in one short "
                     "text what happened and the one thing that fixes it, "
                     "if you can tell.")
            fallback = f"AJAP stopped: {reason}."
        fn = getattr(self.hub, "event", None)
        if fn is None:
            return
        threading.Thread(target=fn, args=(person_id, event, fallback),
                         name="donna-ajap-news", daemon=True).start()
