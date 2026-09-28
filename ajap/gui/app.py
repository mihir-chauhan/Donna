"""The AJAP window: sidebar, screens, background services, and the runs.

Threading model: the controllers' workers, discovery, and every slow check run
on background threads and never touch Tk. They put messages on `self.events`
(a queue.Queue) and one `root.after` timer drains it on the Tk thread. There is
exactly one such timer, scheduled once and cancelled on close — the old window
stacked a new one on every Refresh.

People: the window serves everyone in the household (ajap.people) at once.
Each person has a `PersonRun` — their effective config, their database, their
bridge (the Crew's), run state and readiness checks — and one of them is
*selected*: `app.person`, `app.cfg` and `app.store` are that person's, so every
screen shows the selected person's data and switching re-renders them all.
Shared settings (filters, submit mode, pace, ...) are saved from whichever
person is selected and copied into everyone else's config; the fields a
person owns (Gmail, review password, browser, ...) go to that person only —
AppConfig.save() does the split. With one person (no data/people.json) all
of this collapses to exactly the single-person window: no switcher, one run.

The App owns, for the life of the window:
  * the Crew (ajap.crew): one controller and autofill bridge per person, so
    each extension can connect before a run starts,
  * the review web page server (when enabled and a password is set),
  * scheduled discovery (when a schedule is set on Find jobs).
A service that fails to start shows a banner; it never takes the window down.

On first launch (no profile yet, or setup never finished) the window opens on
the setup wizard instead of Home; Settings can run it again, for any person.
Recaps of submitted applications past their retention are purged at launch
and daily.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from .. import config, people
from ..config import AppConfig
from ..crew import Crew
from ..db import Store
from . import readiness, theme as theme_mod, widgets as w
from .screens import all_screens
from .screens.setup import SetupScreen, needs_setup
from .util import (PERSON_FIELDS, copy_shared_settings, describe_event,
                   event_job, event_type)

log = logging.getLogger("ajap.gui")

PREFERRED_SIZE = (1180, 800)
MIN_SIZE = (1000, 680)
PUMP_MS = 150
TICK_EVERY = 14              # pump cycles between screen ticks (~2 s)
ACTIVITY_LIMIT = 400
TAKEOVER_IDLE_SECONDS = 10
PURGE_EVERY_SECS = 86400

#: Engines that drive the mouse and keyboard (the opt-in GPT ones).
DESKTOP_ENGINES = ("api", "codex")

def _client_factory():
    import openai  # deferred: only the GPT-6 Astra engine needs it
    return openai.OpenAI()


def pending_checks() -> list:
    return [readiness.Check(k, label, "pending", "checking…", "settings")
            for k, label in (("model", "AI text (Claude)"),
                             ("browser", "Browser"),
                             ("tailscale", "Tailscale"))]


class PersonRun:
    """The window's side of one person: effective config, database, and run."""

    def __init__(self, person, cfg, store=None):
        self.person = person
        self.cfg = cfg
        self._store = store
        self._owns_store = store is None
        self.state = "idle"          # idle | running | paused | waiting
        self.starting = False        # a start is on its way (worker thread)
        self.cancel_start = False    # Stop was pressed while it was
        self.current = {}            # the job in flight, for Home
        self.controller = None       # injected by tests; else the Crew's
        self.bridge = None
        self.bridge_error = ""
        self.checks = readiness.merge(pending_checks())

    @property
    def id(self) -> str:
        return self.person.id

    @property
    def name(self) -> str:
        return self.person.name or self.person.id

    @property
    def store(self):
        if self._store is None:
            self._store = self.person.store()
        return self._store

    def store_factory(self):
        """A new connection to this person's database, for a worker thread."""
        return Store(db_path=self.store.db_path,
                     data_dir=self.store.data_dir or None)

    def close(self):
        if self._owns_store and self._store is not None:
            self._store.close()
            self._store = None


class App:
    """The main window. Construct on the Tk main thread only.

    `services=False` builds every screen without binding ports, starting
    discovery or running checks — for tests and layout inspection. `store`
    and `cfg` (tests) are person 1's database and the shared config.
    """

    def __init__(self, root, store=None, cfg=None, store_factory=None,
                 services: bool = True, household=None):
        self.root = root
        shared = cfg or (household.shared_config() if household is not None
                         else AppConfig.load())
        self.shared = shared
        self.household = household or people.Household.load(shared=shared)
        self.theme = theme_mod.install(root)
        self.services = services

        self.runs = {}                      # person id -> PersonRun
        self._given_store = store
        self._given_factory = store_factory
        for person in self.household.people:
            self._add_run(person)
        self.person_id = self.household.primary.id

        self.events = queue.Queue()
        # Lazy: nothing binds or starts until a bridge or controller is asked
        # for, so building the window without services starts nothing.
        self.crew = Crew(self.household, _client_factory,
                         self._executor_factory,
                         on_event=lambda pid, e: self.events.put(
                             ("event", e, pid)),
                         shared=self.shared, ask_user=self.ask_user)
        self.controller_factory = None      # tests inject (app, person) -> fake
        self.pending_asks = []              # questions from a Claude engine
        self.activity = []                  # [(epoch, text)]
        self.review_server = None
        self.review_error = ""
        self.poller = None
        self._poll_sig = None
        self.find_busy = False
        self.last_poll = None
        self._takeover = None
        self._after_id = None
        self._tick = 0
        self._closing = False
        self._last_purge = 0.0
        self.active = None                  # the screen in front

        root.title("AJAP — Automatic Job Applier")
        self._build()
        self._fit_window()
        root.protocol("WM_DELETE_WINDOW", self.close)
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            root.bind_all(seq, self._on_wheel)
        try:                    # Tk 9: trackpads send this, not <MouseWheel>
            root.bind_all("<TouchpadScroll>", self._on_touchpad)
        except tk.TclError:     # Tk 8.6 has no such event
            pass
        for seq in ("<Command-s>", "<Control-s>"):
            root.bind_all(seq, self._on_save_shortcut)

        if services:
            self._start_bridges()
            self._start_review_server()
            self._sync_poller()
            self._start_review_service()
            self.run_checks()
        self.purge_old_recaps()
        self.show("setup" if needs_setup(self.store) else "home")
        self._after_id = root.after(PUMP_MS, self._pump)

    # ============================================================ people

    def _add_run(self, person) -> PersonRun:
        if person.is_primary and not self.household.explicit:
            cfg = self.shared          # no people.json: exactly as before
        else:
            cfg = person.config(self.shared)
        store = self._given_store if person.is_primary else None
        run = PersonRun(person, cfg, store)
        if person.is_primary and self._given_factory is not None:
            run.store_factory = self._given_factory
        self.runs[person.id] = run
        return run

    @property
    def multi(self) -> bool:
        """More than one person: show the switcher and per-person columns."""
        return len(self.runs) > 1

    @property
    def run(self) -> PersonRun:
        return self.runs[self.person_id]

    @property
    def person(self):
        return self.run.person

    @property
    def cfg(self):
        return self.run.cfg

    @property
    def store(self):
        return self.run.store

    @property
    def store_factory(self):
        return self.run.store_factory

    @property
    def controller(self):
        """The selected person's controller, or None before there is one
        (the screens then act on the database directly)."""
        if self.run.controller is None and self._via_crew() and self.services:
            return self.crew.controller(self.person_id)
        return self.run.controller

    @controller.setter
    def controller(self, value):
        self.run.controller = value

    @property
    def bridge(self):
        return self.run.bridge

    @bridge.setter
    def bridge(self, value):
        self.run.bridge = value

    @property
    def bridge_error(self) -> str:
        return self.run.bridge_error

    @property
    def run_state(self) -> str:
        return self.run.state

    @run_state.setter
    def run_state(self, value):
        self.run.state = value

    @property
    def current(self) -> dict:
        return self.run.current

    @current.setter
    def current(self, value):
        self.run.current = value

    @property
    def checks(self) -> list:
        return self.run.checks

    @checks.setter
    def checks(self, value):
        self.run.checks = value

    def select_person(self, person_id: str) -> bool:
        """Show another person's data on every screen. False if cancelled."""
        if person_id == self.person_id or person_id not in self.runs:
            return person_id == self.person_id
        pending = self.unsaved()
        if pending and not messagebox.askyesno(
                "Unsaved changes", "You have unsaved changes to %s. Switch "
                "to %s and discard them?" % (" and ".join(pending),
                                             self.runs[person_id].name),
                parent=self.root):
            return False
        self.person_id = person_id
        self.pending_asks_changed()
        for screen in self.screens.values():
            screen.on_person_changed()
            screen.retitle()
        self.switcher.refresh()
        self.run_checks(slow=False)
        self.update_chrome()
        self._setup_banner()
        if self.active is not None:
            self.screens[self.active].on_show()
        return True

    def _setup_banner(self):
        """Point at the wizard while the selected person is not set up."""
        if self.multi and needs_setup(self.store):
            self.banners.show("setup", "%s is not set up yet." % self.run.name,
                              self.run_setup, "Set up %s" % self.run.name)
        else:
            self.banners.hide("setup")

    def load_household(self):
        """The registry as it is on disk now. Edit this, never the copy held
        since launch: a settings save rewrites people.json behind it."""
        return people.Household.load(path=self.household.path,
                                     shared=self.shared)

    def reload_people(self):
        """After people were added or removed: follow the registry, give new
        people their services, drop the ones who left, redraw."""
        self.household = self.load_household()
        wanted = {p.id: p for p in self.household.people}
        for pid in [pid for pid in self.runs if pid not in wanted]:
            run = self.runs.pop(pid)
            self._stop_person(run)
        for pid, person in wanted.items():
            run = self.runs.get(pid)
            if run is not None:
                run.person = person
                if run.cfg is self.shared and self.household.explicit:
                    # Person 1 just stopped being the implicit person: from
                    # now on their own settings live in people.json.
                    run.cfg = person.config(self.shared)
                elif self.household.explicit:
                    self._apply_person(run, person)
            else:
                self._add_run(person)
        # Keep household order (person 1 first).
        self.runs = {pid: self.runs[pid] for pid in wanted}
        self._reload_crew()
        if self.services:
            self.restart_review_server()
            self._sync_poller()
        if self.person_id not in self.runs:
            self.person_id = self.household.primary.id
        for screen in self.screens.values():
            screen.on_people_changed()
            screen.on_person_changed()
            screen.retitle()
        self.switcher.refresh()
        self.run_checks()
        self.update_chrome()
        if self.active is not None:
            self.screens[self.active].on_show()

    def _apply_person(self, run: PersonRun, person) -> None:
        """Bring a run's config in line with its (reloaded) registry entry."""
        fresh = person.config(self.shared)
        for key in PERSON_FIELDS | set(config.RUNTIME_FIELDS):
            setattr(run.cfg, key, getattr(fresh, key))

    def _stop_person(self, run: PersonRun):
        """Someone left: the Crew releases their stack on reload; a
        controller made here (tests) is stopped here."""
        if run.controller is not None:
            try:
                getattr(run.controller, "shutdown", run.controller.stop)()
            except Exception:
                log.exception("stopping %s's controller", run.id)
        run.close()

    def _reload_crew(self):
        """Hand the Crew the registry and shared settings as they are now.
        It restarts only the stacks of people whose own settings changed;
        their bridges are fetched again."""
        changed = self.crew.reload(self.load_household(), shared=self.shared)
        for pid in changed or []:
            if pid in self.runs:
                self.runs[pid].bridge = None
        if self.services:
            self._start_bridges()

    # ================================================================ layout

    def _build(self):
        root = self.root
        root.columnconfigure(1, weight=1)
        root.rowconfigure(0, weight=1)

        side = ttk.Frame(root, style="Side.TFrame", padding=(10, 18, 10, 12),
                         width=210)
        side.surface = "Side."
        side.grid(row=0, column=0, sticky="ns")
        side.grid_propagate(False)
        side.columnconfigure(0, weight=1)
        w.label(side, "AJAP", "H1").grid(row=0, column=0, sticky="w",
                                         padx=14)
        w.label(side, "Applies to jobs for you", "Muted").grid(
            row=1, column=0, sticky="w", padx=14, pady=(0, 16))
        self.switcher = PersonSwitcher(side, self)
        self.switcher.grid(row=2, column=0, sticky="we")

        self.nav = {}
        self.screens = {}
        self._screen_labels = {}
        content = ttk.Frame(root, style="TFrame")
        content.grid(row=0, column=1, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(1, weight=1)
        self.banners = w.BannerArea(content)
        self.banners.grid(row=0, column=0, sticky="we", padx=24, pady=(12, 0))

        for i, (name, title, cls) in enumerate(all_screens()):
            btn = ttk.Button(side, text=title, style="Nav.TButton",
                             command=lambda n=name: self.show(n))
            btn.grid(row=3 + i, column=0, sticky="we", pady=1)
            self.nav[name] = btn
            self._screen_labels[name] = title
            self.screens[name] = cls(content, self)
        # Reached from first launch and Settings, not the sidebar.
        self.screens[SetupScreen.name] = SetupScreen(content, self)

        side.rowconfigure(20, weight=1)
        self.state_label = w.label(side, "", "Muted")
        self.state_label.grid(row=21, column=0, sticky="w", padx=14)
        self.engine_label = w.label(side, "", "Muted")
        self.engine_label.grid(row=22, column=0, sticky="w", padx=14,
                               pady=(2, 0))
        self.switcher.refresh()
        self.update_chrome()

    def _fit_window(self):
        """Open at the preferred size, clamped to the screen; never smaller
        than the size at which every screen still fits whole."""
        self.root.update_idletasks()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        width = max(min(PREFERRED_SIZE[0], int(sw * 0.94)), 640)
        height = max(min(PREFERRED_SIZE[1], int(sh * 0.9)), 480)
        self.root.geometry("%dx%d" % (width, height))
        self.root.minsize(min(MIN_SIZE[0], width), min(MIN_SIZE[1], height))

    def show(self, name: str):
        """Bring one screen to the front."""
        if self.active == name:
            self.screens[name].on_show()
            return
        if self.active is not None:
            self.screens[self.active].grid_remove()
            if self.active in self.nav:
                self.nav[self.active].configure(style="Nav.TButton")
        self.active = name
        self.screens[name].grid(row=1, column=0, sticky="nsew")
        if name in self.nav:
            self.nav[name].configure(style="NavActive.TButton")
        self.screens[name].on_show()

    def run_setup(self, person_id: str = None):
        """Open the setup wizard at its first step, for `person_id` (default:
        the selected person)."""
        if person_id is not None and not self.select_person(person_id):
            return
        self.screens[SetupScreen.name].restart()
        self.show(SetupScreen.name)

    def update_chrome(self):
        """Sidebar badges and the run-state line (the selected person's)."""
        counts = self.store.counts()
        queued = counts.get("queued", 0)
        waiting = (counts.get("awaiting_approval", 0)
                   + counts.get("needs_review", 0))
        badges = {"queue": queued, "review": waiting}
        for name, btn in self.nav.items():
            n = badges.get(name)
            btn.configure(text=self._screen_labels[name]
                          + ("   %d" % n if n else ""))
        state = {"idle": ("○ Stopped", "Muted"),
                 "running": ("● Applying", "Good"),
                 "paused": ("‖ Paused", "Warn"),
                 "waiting": ("◔ Waiting (pace limit)", "Warn")}
        text, kind = state.get(self.run_state, state["idle"])
        if self.multi:
            busy = sum(1 for r in self.runs.values() if self.running_for(r.id))
            if busy:
                text = "● %d of %d applying" % (busy, len(self.runs))
                kind = "Good"
        self.state_label.configure(text=text, style="Side.%s.TLabel" % kind)
        engine = {"autofill": "Local engine (free)",
                  "api": "GPT-6 Astra engine",
                  "codex": "GPT via Codex (ChatGPT plan)"}
        self.engine_label.configure(
            text=engine.get(self.cfg.engine, self.cfg.engine))
        self.switcher.update_states()
        return counts

    # ============================================================ services

    def _start_bridges(self):
        """Each person's extension link (the Crew's), so it connects before
        a run; a banner names whoever's could not start."""
        for run in self.runs.values():
            if run.bridge is None:
                run.bridge = self.crew.bridge(run.id)
                run.bridge_error = "" if run.bridge is not None else \
                    self.crew.bridge_error(run.id)
            key = self._person_key("bridge", run.id)
            if run.bridge is None and getattr(run.cfg, "enable_autofill_bridge",
                                              False):
                self.banners.show(
                    key, "%sThe browser extension cannot connect: %s"
                    % (self._whose(run), run.bridge_error or "not started"),
                    lambda: self.show("settings"), "Settings")
            else:
                self.banners.hide(key)

    def _person_key(self, base: str, person_id: str) -> str:
        """A banner key: plain for person 1 (as always), tagged otherwise."""
        return base if person_id == people.PRIMARY_ID else \
            "%s:%s" % (base, person_id)

    def _whose(self, run: PersonRun) -> str:
        return "%s: " % run.name if self.multi else ""

    def review_ready(self) -> bool:
        """The page is on and at least one person can sign in to it."""
        if not self.cfg.review_enabled:
            return False
        return any(r.cfg.review_password_hash for r in self.runs.values())

    def _start_review_server(self):
        """Serve the review page when it is on and has a password.

        One server for everyone: with several people it is given the
        household, and each person signs in to see only their own jobs.
        """
        self.stop_review_server()
        if not self.review_ready():
            return
        port = self.cfg.review_port
        try:
            from .. import webreview
            if self.multi:
                server = webreview.ReviewServer(self.household)
            else:
                server = webreview.ReviewServer(
                    self.cfg, store_factory=self.store_factory)
            ok = server.start()
        except Exception as e:                  # missing module, port taken
            server, ok = None, False
            self.review_error = str(e)
        if ok is False or server is None:
            self.review_error = self.review_error or (
                "port %s may be in use" % port)
            self.banners.show(
                "review", "The review web page could not start: "
                + self.review_error, lambda: self.show("settings"), "Settings")
            return
        self.review_server, self.review_error = server, ""
        self.banners.hide("review")

    def stop_review_server(self):
        if self.review_server is not None:
            try:
                self.review_server.stop()
            except Exception:
                log.exception("stopping the review server")
            self.review_server = None

    def restart_review_server(self):
        """Follow a new password or a changed household. A page already
        serving the household re-reads it in place; anything else restarts."""
        if not self.services:
            return
        server = self.review_server
        if self.multi and self.review_ready() and server is not None \
                and getattr(server, "household", None) is not None:
            server.reload()             # re-reads people.json
            return
        self._start_review_server()

    def _sync_poller(self):
        """Match scheduled discovery to the config: start, stop or re-time."""
        sig = (bool(self.cfg.auto_poll), int(self.cfg.poll_interval_secs),
               tuple(self.runs))
        if sig == self._poll_sig:
            return
        self._poll_sig = sig
        if self.poller is not None:
            self.poller.stop()
            self.poller = None
        if not self.cfg.auto_poll:
            return
        try:
            from ..sources import Poller
            self.poller = Poller(
                cfg=self.shared,
                household=self.household if self.multi else None,
                on_update=lambda s: self.events.put(("poll", s)))
            self.poller.start()
        except Exception as e:
            self.poller = None
            self.log("Scheduled job search could not start: %s" % e)

    def next_poll_at(self) -> float:
        fn = getattr(self.poller, "next_poll_at", None)
        return fn() if fn else 0.0

    def find_jobs_now(self):
        """One discovery pass on a worker thread, whatever the schedule.

        With several people the postings are fetched once and filed into
        everyone's queue (each against their own profile and ledger).
        """
        if self.find_busy:
            return False
        self.find_busy = True
        self.log("Searching for new jobs…")
        cfg, household, multi = self.shared, self.household, self.multi
        factory = self.store_factory

        def work():
            from ..sources import Poller, household_summary
            # Reuse the scheduled poller when there is one: its lock is what
            # stops a manual search overlapping a scheduled one.
            poller = self.poller or Poller(cfg=cfg)
            if multi:
                return household_summary(poller.poll_household(household))
            store = factory()
            try:
                return poller.poll_once(store)
            finally:
                store.close()

        def done(summary, error):
            self.find_busy = False
            if error is not None:
                self.log("Job search failed: %s" % error)
                self.screens["find"].on_poll(None, str(error))
                return
            self._on_poll(summary)

        self.run_bg(work, done)
        return True

    def reapply_filters(self, person_ids=None):
        """Move existing listings between queued and filtered per new filters,
        for everyone (default) or the given people."""
        targets = [self.runs[pid] for pid in (person_ids or list(self.runs))
                   if pid in self.runs]
        jobs = [(r.name, r.cfg, r.store_factory) for r in targets]
        multi = self.multi

        def work():
            from ..sources import reclassify_existing
            results = []
            for name, cfg, factory in jobs:
                store = factory()
                try:
                    results.append((name, reclassify_existing(store, cfg)))
                finally:
                    store.close()
            return results

        def done(results, error):
            if error is not None:
                self.log("Could not re-apply filters: %s" % error)
                return
            for name, result in results or []:
                self.log("%sFilters re-applied: %s" % (
                    "%s: " % name if multi else "", ", ".join(
                        "%s %s" % (v, k.replace("_", " "))
                        for k, v in (result or {}).items())))
            for screen in self.screens.values():
                screen.refresh()

        self.run_bg(work, done)

    def _on_poll(self, summary: dict):
        self.last_poll = dict(summary or {}, at=(summary or {}).get("at")
                              or time.time())
        new = (summary or {}).get("new_queued", 0)
        self.log("Job search finished: %d new job%s queued."
                 % (new, "" if new == 1 else "s"))
        self.screens["find"].on_poll(self.last_poll, "")
        self.update_chrome()

    # ------------------------------------------------------------ checks

    def recheck(self):
        """"Check again": show the slow checks as checking at once, so the
        press visibly does something, then run everything again."""
        if self.services:
            for run in self.runs.values():
                run.checks = readiness.merge(run.checks, pending_checks())
        self.run_checks()

    def run_checks(self, slow: bool = True):
        """Refresh everyone's readiness checklist: quick part now, slow part
        (Claude login, the browser, Tailscale) on a worker when `slow`."""
        for run in self.runs.values():
            quick = readiness.quick_checks(run.cfg, run.store, run.bridge,
                                           run.bridge_error)
            run.checks = readiness.merge(run.checks, quick)
        self.screens["home"].show_checks()
        if not (slow and self.services):
            return
        targets = [(r.id, r.cfg) for r in self.runs.values()]

        def work():
            return {pid: readiness.slow_checks(cfg) for pid, cfg in targets}

        def done(results, error):
            if error is not None:
                return
            for pid, checks in (results or {}).items():
                if pid in self.runs:
                    run = self.runs[pid]
                    run.checks = readiness.merge(run.checks, checks)
            self.screens["home"].show_checks()

        self.run_bg(work, done)

    # ============================================================ the runs

    def _via_crew(self) -> bool:
        """Runs go through the Crew, unless a test injected controllers."""
        return self.controller_factory is None

    def running_for(self, person_id: str) -> bool:
        run = self.runs.get(person_id)
        if run is None:
            return False
        if run.starting:
            return True
        if self._via_crew():
            return bool(self.crew.is_running(person_id))
        return bool(run.controller is not None
                    and getattr(run.controller, "is_running", True))

    @property
    def running(self) -> bool:
        """The selected person's run is going."""
        return self.running_for(self.person_id)

    @property
    def anyone_running(self) -> bool:
        return any(self.running_for(pid) for pid in self.runs)

    def ensure_controller(self, person_id: str = None):
        """A person's controller, made on first use and kept: it services
        approvals from the review page even between runs. The Crew keeps
        its own (and replaces one whose person changed)."""
        run = self.runs[person_id or self.person_id]
        if not self._via_crew():
            if run.controller is None:
                run.controller = self.controller_factory(self, run.person)
            return run.controller
        return self.crew.controller(run.id)

    def _start_review_service(self):
        """Submit approved applications even before Start is pressed."""
        try:
            self.crew.start_review_service()
        except Exception as e:
            self.log("Approvals will not be submitted until you press "
                     "Start: %s" % e)

    def _executor_factory(self):
        from ..executor import PyAutoGuiExecutor  # needs a display
        from ..screen import Screen
        return PyAutoGuiExecutor(Screen(), takeover=self._takeover)

    def _targets(self, person_ids) -> list:
        ids = list(self.runs) if person_ids is None else list(person_ids)
        return [self.runs[pid] for pid in ids if pid in self.runs]

    def _can_start(self, run: PersonRun) -> tuple:
        """(why this person cannot start, the screen that fixes it), or
        ("", "") when they can."""
        if run.cfg.engine == "autofill" and run.bridge is None:
            return (run.bridge_error or "the extension link is turned off",
                    "settings")
        if not run.store.profile_all():
            return ("%s profile is empty, so every form would be left blank."
                    % ("the" if self.multi else "your"), "profile")
        return "", ""

    def start(self, person_ids=None) -> bool:
        """Start working through the queue — for everyone by default, else the
        given people. False (with a reason shown) if nobody could start."""
        started = False
        for run in self._targets(person_ids):
            if self._start_one(run):
                started = True
        self.update_chrome()
        self.screens["home"].refresh()
        return started

    def _start_one(self, run: PersonRun) -> bool:
        if self.running_for(run.id):
            return True
        key = self._person_key("start", run.id)
        why, fix = self._can_start(run)
        if why:
            self.banners.show(key, "%sCannot start: %s" % (self._whose(run),
                                                          why),
                              lambda pid=run.id, s=fix: self._fix(pid, s),
                              fix.capitalize())
            return False
        self.banners.hide(key)
        try:
            controller = self.ensure_controller(run.id)
        except Exception as e:
            run.controller = None
            messagebox.showerror("Cannot start", str(e), parent=self.root)
            return False
        if run.cfg.engine in DESKTOP_ENGINES and self._takeover is None:
            self._start_takeover(controller)
        if self._via_crew() and self.services:
            # Off the Tk thread: a controller whose last run is still
            # finishing joins that worker (up to seconds) before starting, and
            # the window must not freeze meanwhile. A screen-driving engine
            # runs one person at a time; the Crew says why in an error event.
            self._start_in_background(run)
            return True
        if self._via_crew():
            if run.id not in self.crew.start([run.id]):
                return False
        else:
            controller.start()
        run.state = "running"
        return True

    def _start_in_background(self, run: PersonRun):
        pid = run.id
        run.starting, run.cancel_start = True, False
        run.state = "running"

        def done(started, error):
            target = self.runs.get(pid)
            if target is None:
                return
            target.starting = False
            if target.cancel_start and pid in (started or []):
                target.cancel_start = False
                self.crew.stop([pid])      # Stop was pressed mid-start
                started = []
            if error is not None or pid not in (started or []):
                target.state = "idle"
                if error is not None:
                    self.log("Could not start: %s" % error, pid)
            self.update_chrome()
            self.screens["home"].refresh()

        self.run_bg(lambda: self.crew.start([pid]), done)

    def _fix(self, person_id: str, screen: str):
        if self.select_person(person_id):
            self.show(screen)

    def _each(self, action: str, person_ids, state: str = None):
        for run in self._targets(person_ids):
            if self._via_crew():
                getattr(self.crew, action)([run.id])
            elif run.controller is not None:
                getattr(run.controller, action)()
            else:
                continue
            if state is not None:
                run.state = state
        self.update_chrome()
        self.screens["home"].refresh()

    def pause(self, person_ids=None):
        self._each("pause", self._busy(person_ids), "paused")

    def resume(self, person_ids=None):
        self._each("resume", [r.id for r in self._targets(person_ids)
                              if r.state == "paused"], "running")

    def _busy(self, person_ids) -> list:
        return [r.id for r in self._targets(person_ids)
                if self.running_for(r.id)]

    def toggle_run(self, person_ids=None):
        """The big button: Start, Pause or Resume depending on the state —
        for everyone at once."""
        busy = self._busy(person_ids)
        if not busy:
            self.start(person_ids)
        elif all(self.runs[pid].state == "paused" for pid in busy):
            self.resume(busy)
        else:
            self.pause(busy)

    def group_state(self, person_ids=None) -> str:
        """idle | running | paused | waiting across the given people (all)."""
        busy = self._busy(person_ids)
        if not busy:
            return "idle"
        states = {self.runs[pid].state for pid in busy}
        if states == {"paused"}:
            return "paused"
        if "running" in states:
            return "running"
        return "waiting" if "waiting" in states else "running"

    def stop(self, person_ids=None):
        # Controllers are kept: stopping a run leaves approvals serviced.
        for run in self._targets(person_ids):
            if run.starting:
                run.cancel_start = True
            if self._via_crew():
                self.crew.stop([run.id])
            elif run.controller is not None:
                run.controller.stop()
            run.state = "idle"
            run.current = {}
        if not self.anyone_running:
            self._stop_takeover()
        self.update_chrome()
        self.screens["home"].refresh()

    def skip_current(self, person_id: str = None):
        run = self.runs[person_id or self.person_id]
        if self.running_for(run.id):
            self.ensure_controller(run.id).skip_current()
            self.log("Skipping the current job.", run.id)

    def run_now(self, listing_id: str) -> str:
        """Work this listing next — the selected person's run only (a job
        picked up from Review is theirs alone). Returns what happened, for
        the caller to say."""
        self.store.send_to_front(listing_id)
        if self.running:
            self.controller.run_now(listing_id)
            return "It is next."
        return ("Started." if self.start([self.person_id])
                else "Moved to the top of the queue.")

    def _start_takeover(self, controller):
        """The computer-use engine moves the mouse; yield it when you move it."""
        control = getattr(controller, "control", None)
        if control is None:
            return
        try:
            from ..takeover import TakeoverMonitor
            self._takeover = TakeoverMonitor(
                control, idle_seconds=TAKEOVER_IDLE_SECONDS)
            self._takeover.start()
            self.log("This engine uses the mouse. Move it to take over; it "
                     "resumes %ds after you stop." % TAKEOVER_IDLE_SECONDS)
        except Exception as e:
            self._takeover = None
            self.log("Mouse takeover is unavailable: %s" % e)

    def _stop_takeover(self):
        if self._takeover is not None:
            self._takeover.stop()
            self._takeover = None

    # ------------------------------------------ questions (computer-use engine)

    def ask_user(self, question: str, context: str = "") -> str:
        """Called on the worker thread; blocks it until Home gets an answer.

        Shown inline on Home, not as a modal: a modal stole focus mid-form and
        closing it sent whatever was typed. Skipping answers "".
        """
        reply = queue.Queue(maxsize=1)
        self.events.put(("ask", {"question": question, "context": context,
                                 "reply": reply}))
        return reply.get()

    def answer_ask(self, answer: str):
        if self.pending_asks:
            req = self.pending_asks.pop(0)
            req["reply"].put(answer)
            self.pending_asks_changed()

    def pending_asks_changed(self):
        self.screens["home"].show_asks()

    # ============================================================ events

    def run_bg(self, work, done):
        """Run work() on a thread; call done(result, error) on the Tk thread."""
        def target():
            try:
                result, error = work(), None
            except Exception as e:           # reported, never raised into Tk
                log.exception("background task failed")
                result, error = None, e
            self.events.put(("call", done, result, error))

        threading.Thread(target=target, daemon=True, name="ajap-gui-bg").start()

    def _pump(self):
        self._after_id = None
        if self._closing:
            return
        while True:
            try:
                item = self.events.get_nowait()
            except queue.Empty:
                break
            try:
                self._dispatch(item)
            except Exception:
                log.exception("handling %r", item[0])
        self._tick += 1
        if self._tick % TICK_EVERY == 0:
            self._periodic()
        self._after_id = self.root.after(PUMP_MS, self._pump)

    def _dispatch(self, item):
        kind = item[0]
        if kind == "event":
            self.on_controller_event(item[1], item[2] if len(item) > 2
                                     else None)
        elif kind == "poll":
            self._on_poll(item[1])
        elif kind == "call":
            _kind, done, result, error = item
            done(result, error)
        elif kind == "ask":
            self.pending_asks.append(item[1])
            self.pending_asks_changed()
            self.log("AJAP has a question for you — see Home.")

    def _periodic(self):
        for run in self.runs.values():
            if not self.running_for(run.id) and run.state != "idle":
                run.state = "idle"           # it stopped itself (run cap)
        if time.time() - self._last_purge >= PURGE_EVERY_SECS:
            self.purge_old_recaps()
        self.update_chrome()
        if self.active:
            self.screens[self.active].tick()

    def on_controller_event(self, event: dict, person_id: str = None):
        """Update a person's run state and current job, log it, tell the
        screens. Untagged events belong to the selected person."""
        run = self.runs.get(person_id or self.person_id) or self.run
        etype = event_type(event)
        listing_id, company, title = event_job(event)
        if etype in ("started", "resumed"):
            run.state = "running"
        elif etype == "paused":
            run.state = "paused"
        elif etype == "stopped":
            run.state = "idle"
            run.current = {}
        elif etype == "pace_wait":
            run.state = "waiting"
            run.current = {"step": describe_event(event)}
        elif etype in ("applying", "filled", "awaiting_approval",
                       "submitting"):
            run.state = "running"
            steps = {"applying": "Opening and filling the form",
                     "filled": "Filled — checking the answers",
                     "awaiting_approval": "Waiting for your approval",
                     "submitting": "Submitting"}
            run.current = {"listing_id": listing_id, "company": company,
                           "title": title, "step": steps[etype]}
        elif etype in ("submitted", "submit_failed", "needs_review"):
            if run.current.get("listing_id") in ("", listing_id):
                run.current = {}
        text = describe_event(event)
        if text:
            self.log(text, run.id)
        self.update_chrome()
        event = dict(event, person_id=run.id)
        for screen in self.screens.values():
            screen.on_event(event)

    def log(self, text: str, person_id: str = None):
        """Add a line to the activity log; tagged with the person's name
        when there are several."""
        if self.multi and person_id in self.runs:
            text = "%s · %s" % (self.runs[person_id].name, text)
        entry = (time.time(), text)
        self.activity.append(entry)
        del self.activity[:-ACTIVITY_LIMIT]
        log.info("%s", text)
        self.screens["home"].append_log(entry)

    def purge_old_recaps(self):
        """Delete recaps of applications submitted past the retention days,
        for everyone. The Applied entry stays; only the answers and cover
        letter go."""
        self._last_purge = time.time()
        for run in self.runs.values():
            purge = getattr(run.store, "purge_old_recaps", None)
            if purge is None:
                continue
            try:
                removed = purge(run.cfg.recap_retention_days)
            except Exception:
                log.exception("purging old recaps")
                continue
            if removed:
                log.info("purged %s old recap(s) for %s", removed, run.id)

    # ============================================================ config

    def save_config(self):
        """Save the selected person's config — shared settings to
        config.json, their own to people.json (AppConfig.save splits) — copy
        the shared ones to everyone else, and let the workers and services
        follow."""
        cfg = self.cfg
        cfg.save()
        if cfg is not self.shared:
            copy_shared_settings(cfg, self.shared)
        for run in self.runs.values():
            if run.cfg is not cfg:
                copy_shared_settings(cfg, run.cfg)
        if self.household.explicit:
            for mine, theirs in people.PERSON_OWNED.items():
                setattr(self.person, mine, getattr(cfg, theirs))
        self._reload_crew()          # the workers run with their own copies
        if self.services:
            self._sync_poller()
        self.run_checks(slow=False)
        self.update_chrome()

    # ============================================================ input

    def _on_wheel(self, event):
        target = self._scroll_target(event)
        if target is not None and target.wheel(event):
            return "break"
        return None

    def _on_touchpad(self, event):
        target = self._scroll_target(event)
        if target is not None and target.touchpad(event):
            return "break"
        return None

    def _scroll_target(self, event):
        widget = getattr(event, "widget", None)
        if isinstance(widget, str) or widget is None:
            try:
                widget = self.root.winfo_containing(event.x_root, event.y_root)
            except (KeyError, tk.TclError):
                return None
        return w.wheel_target(widget)

    def _on_save_shortcut(self, _event=None):
        save = getattr(self.screens.get(self.active), "save", None)
        if save is not None:
            save()
        return "break"

    # ============================================================ closing

    def unsaved(self) -> list:
        return [text for text in (s.unsaved() for s in self.screens.values())
                if text]

    def close(self, force: bool = False):
        """Stop every worker and service, then destroy the window."""
        pending = self.unsaved()
        if pending and not force and not messagebox.askyesno(
                "Unsaved changes", "You have unsaved changes to %s. Close "
                "anyway?" % " and ".join(pending), parent=self.root):
            return
        self._closing = True
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except tk.TclError:
                pass
        for req in self.pending_asks:
            req["reply"].put("")
        self.pending_asks = []
        if self.poller is not None:
            self.poller.stop()
        for run in self.runs.values():
            if run.controller is not None:       # made here, not the Crew's
                try:
                    getattr(run.controller, "shutdown", run.controller.stop)()
                except Exception:
                    log.exception("stopping %s's controller", run.id)
        try:
            self.crew.shutdown()                 # workers, bridges, ports
        except Exception:
            log.exception("stopping the crew")
        self._stop_takeover()
        self.stop_review_server()
        for run in self.runs.values():
            run.close()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


# ------------------------------------------------------------------ sidebar

class PersonSwitcher(ttk.Frame):
    """Who the window is showing: a coloured dot and name per person, and
    "+ Add person". Hidden while there is only one person."""

    def __init__(self, parent, app):
        super().__init__(parent, style="Side.TFrame")
        self.app = app
        self.columnconfigure(1, weight=1)
        self.rows = {}              # person id -> (dot label, button)
        self._sig = None

    def refresh(self):
        app = self.app
        sig = [(r.id, r.name) for r in app.runs.values()]
        if sig != self._sig:
            self._sig = sig
            for child in self.winfo_children():
                child.destroy()
            self.rows = {}
            if app.multi:
                self._build(app)
        if not app.multi:
            self.grid_remove()
            return
        self.grid()
        for pid, (_dot, button) in self.rows.items():
            button.configure(style="NavActive.TButton"
                             if pid == app.person_id else "Nav.TButton")
        self.update_states()

    def _build(self, app):
        w.label(self, "PEOPLE", "Muted").grid(row=0, column=0, columnspan=2,
                                             sticky="w", padx=14,
                                             pady=(0, 2))
        for i, run in enumerate(app.runs.values()):
            dot = ttk.Label(self, text="●", style=theme_mod.person_style(
                i, "Side."))
            dot.grid(row=1 + i, column=0, sticky="w", padx=(14, 0))
            button = ttk.Button(self, text=run.name, style="Nav.TButton",
                                command=lambda pid=run.id:
                                app.select_person(pid))
            button.grid(row=1 + i, column=1, sticky="we", pady=1)
            self.rows[run.id] = (dot, button)
        w.link(self, "+ Add person", self.add_person).grid(
            row=1 + len(app.runs), column=0, columnspan=2, sticky="w",
            padx=14, pady=(2, 0))
        ttk.Separator(self, orient="horizontal").grid(
            row=2 + len(app.runs), column=0, columnspan=2, sticky="we",
            padx=14, pady=(10, 10))

    def update_states(self):
        """The dot turns into a ring while that person is not applying."""
        for pid, (dot, _button) in self.rows.items():
            dot.configure(text="●" if self.app.running_for(pid) else "○")

    def add_person(self):
        from .people_dialog import add_person
        add_person(self.app)


def main():
    config.load_env()  # OPENAI_API_KEY (Astra) / ANTHROPIC_API_KEY (cover letters)
    logging.basicConfig(level=logging.INFO)
    try:
        root = tk.Tk()
    except tk.TclError as e:
        print("AJAP could not open a window: %s" % e)
        print("Run it on a machine with a graphical session.")
        return
    config.ensure_dirs()
    App(root)
    root.mainloop()
