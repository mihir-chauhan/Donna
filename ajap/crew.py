"""Everyone's application workers, side by side.

One Controller per person, each a complete, separate stack: that person's
effective config (people.Person.config), their own database (Person.store),
their own bridge on their own port with their own extension copy, their own
browser app and profile, keep-awake assertion and held tabs. Nothing is
shared between two stacks but the process (and the `claude` CLI the text
engine calls) — so both people apply to the same queue at the same time
without one ever touching the other's browser, answers or applications.

Events come out tagged: on_event(person_id, event), with event["person_id"]
set as well.

Stacks are made lazily (controller(person_id)) and kept, because a controller
services approvals from the review page between runs. reload(household) after
people are added or changed restarts only the stacks whose person changed.
"""
from __future__ import annotations

import copy
import logging
import threading

from . import config
from .bridge import Bridge
from .controller import Controller, needs_desktop

log = logging.getLogger("ajap.crew")


def _snapshot(household) -> dict:
    return {p.id: copy.copy(p) for p in household.people}


def _make_bridge(cfg, person):
    return Bridge.for_config(cfg, db_path=person.db_path)


class Crew:
    """Runs one Controller per person, in parallel."""

    def __init__(self, household, client_factory, executor_factory,
                 on_event=None, shared: config.AppConfig = None,
                 ask_user=None, bridge_factory=None, controller_class=None):
        """
        household:      people.Household — who is applying.
        client_factory / executor_factory / ask_user: as for Controller.
        on_event:       (person_id, event) -> None, from any thread.
        shared:         the shared settings (default: the household's).
        bridge_factory: (cfg, person) -> bridge; tests pass fakes. Default a
                        real Bridge on the person's port.
        controller_class: what each stack runs (default Controller); the
                        Donna daemon's headless host passes a subclass.
        """
        self.household = household
        self.client_factory = client_factory
        self.executor_factory = executor_factory
        self.ask_user = ask_user
        self.on_event = on_event or (lambda person_id, event: None)
        self.shared = shared if shared is not None else household.shared_config()
        self._bridge_factory = bridge_factory or _make_bridge
        self._controller_class = controller_class or Controller
        self._controllers: dict = {}
        self._bridges: dict = {}
        self._bridge_errors: dict = {}
        self._lock = threading.RLock()
        # What each person looked like when their stack was made: the
        # registry's Person objects are edited in place (Household.update),
        # so reload() compares against copies.
        self._seen = _snapshot(household)

    # ---------------------------------------------------------------- lookup

    @property
    def people(self) -> list:
        return list(self.household.people)

    def _ids(self, person_ids) -> list:
        if person_ids is None:
            return self.household.ids
        if isinstance(person_ids, str):
            person_ids = [person_ids]
        for person_id in person_ids:
            self.household.require(person_id)
        return list(person_ids)

    def config(self, person_id: str) -> config.AppConfig:
        """The effective config this person's controller runs with."""
        with self._lock:
            ctl = self._controllers.get(person_id)
            if ctl is not None:
                return ctl.cfg
        return self.household.require(person_id).config(self.shared)

    def bridge(self, person_id: str):
        """This person's bridge (started on first use), or None when it could
        not be started or the extension link is off."""
        with self._lock:
            if person_id not in self._bridges:
                self._start_bridge(self.household.require(person_id))
            return self._bridges.get(person_id)

    def bridge_error(self, person_id: str) -> str:
        """Why this person has no bridge ("" when they have one)."""
        self.bridge(person_id)
        return self._bridge_errors.get(person_id, "")

    def _start_bridge(self, person):
        cfg = person.config(self.shared)
        bridge, error = None, ""
        if not getattr(cfg, "enable_autofill_bridge", False):
            error = "the extension link is turned off"
        else:
            candidate = self._bridge_factory(cfg, person)
            start = getattr(candidate, "start", None)
            if start is None or start():
                bridge = candidate
            else:
                error = getattr(candidate, "bind_error", "") or \
                    f"could not start the bridge on port {cfg.autofill_port}"
                log.error("no bridge for %s: %s", person.id, error)
        self._bridges[person.id] = bridge
        self._bridge_errors[person.id] = error

    def controller(self, person_id: str) -> Controller:
        """This person's controller, made on first use and kept."""
        with self._lock:
            ctl = self._controllers.get(person_id)
            if ctl is None:
                person = self.household.require(person_id)
                bridge = self.bridge(person_id)
                ctl = self._controller_class(
                    client_factory=self.client_factory,
                    executor_factory=self.executor_factory,
                    cfg=person.config(self.shared), ask_user=self.ask_user,
                    on_event=self._tagger(person_id), poller=None,
                    bridge=bridge, store_factory=person.store,
                    make_bridge=False)
                ctl.bridge_error = self._bridge_errors.get(person_id, "")
                self._controllers[person_id] = ctl
            return ctl

    def _tagger(self, person_id: str):
        def emit(event: dict):
            event = dict(event, person_id=person_id)
            try:
                self.on_event(person_id, event)
            except Exception:
                log.exception("event handler failed on %s", event.get("type"))
        return emit

    # --------------------------------------------------------------- control

    def is_running(self, person_id: str) -> bool:
        with self._lock:
            ctl = self._controllers.get(person_id)
        return bool(ctl is not None and ctl.is_running)

    def start(self, person_ids=None) -> list:
        """Start these people's workers (default: everyone). Returns the ids
        now running.

        An engine that drives the screen (the Claude engines) has one mouse
        and one keyboard to work with, so only one person runs it at a time;
        the others are told why."""
        started = []
        for person_id in self._ids(person_ids):
            ctl = self.controller(person_id)
            if ctl.is_running:
                started.append(person_id)
                continue
            if needs_desktop(ctl.cfg):
                busy = [pid for pid in self.household.ids
                        if pid != person_id and self.is_running(pid)]
                if busy:
                    self._tagger(person_id)({
                        "type": "error",
                        "message": f"the {ctl.cfg.engine} engine drives the "
                                   f"screen, and {busy[0]} is using it — only "
                                   "one person can run it at a time"})
                    continue
            ctl.start()
            started.append(person_id)
        return started

    def stop(self, person_ids=None, reason: str = "stopped by you"):
        for person_id in self._ids(person_ids):
            ctl = self._existing(person_id)
            if ctl is not None:
                ctl.stop(reason=reason)

    def pause(self, person_ids=None):
        for person_id in self._ids(person_ids):
            ctl = self._existing(person_id)
            if ctl is not None and ctl.is_running:
                ctl.pause()

    def resume(self, person_ids=None):
        for person_id in self._ids(person_ids):
            ctl = self._existing(person_id)
            if ctl is not None and ctl.is_running:
                ctl.resume()

    def _existing(self, person_id: str):
        with self._lock:
            return self._controllers.get(person_id)

    def start_review_service(self, person_ids=None):
        """Service everyone's approvals, sign-in codes and revisions between
        runs. Skipped for a person whose autofill engine has no bridge to
        submit through (start explains that to them)."""
        for person_id in self._ids(person_ids):
            ctl = self.controller(person_id)
            if getattr(ctl.cfg, "engine", "") == "autofill" and ctl.bridge is None:
                continue
            ctl.start_review_service()

    def shutdown(self, person_ids=None):
        """Stop these people's stacks (default: everyone) and release what
        they hold: workers, review services, keep-awake, bridges and ports."""
        with self._lock:
            for person_id in self._ids(person_ids):
                self._release(person_id)

    # ---------------------------------------------------------------- reload

    def reload(self, household, shared: config.AppConfig = None) -> list:
        """Take a changed registry (people added, removed or edited) and, with
        `shared`, changed shared settings. A person whose own settings changed
        gets a fresh stack — restarted if it was running; everyone else keeps
        theirs, with the new shared settings swapped in. Returns the ids that
        were restarted."""
        with self._lock:
            if shared is not None:
                self.shared = shared
            old, new = self._seen, {p.id: p for p in household.people}
            self.household, self._seen = household, _snapshot(household)
            gone = [pid for pid in old if pid not in new]
            changed = [pid for pid in new if pid in old and new[pid] != old[pid]
                       and (pid in self._controllers or pid in self._bridges)]
            running = [pid for pid in changed if self.is_running(pid)]
            reviewing = [pid for pid in changed if self._reviewing(pid)]
            for pid in gone + changed:
                self._release(pid)
            for pid, ctl in self._controllers.items():
                ctl.cfg = new[pid].config(self.shared)
        if reviewing:
            self.start_review_service(reviewing)
        if running:
            self.start(running)
        return changed

    def _reviewing(self, person_id: str) -> bool:
        ctl = self._controllers.get(person_id)
        thread = getattr(ctl, "_review_thread", None)
        return bool(thread is not None and thread.is_alive())

    def _release(self, person_id: str):
        """Shut one person's stack down and forget it (they may be gone from
        the registry already)."""
        ctl = self._controllers.pop(person_id, None)
        if ctl is not None:
            ctl.shutdown()
        bridge = self._bridges.pop(person_id, None)
        self._bridge_errors.pop(person_id, None)
        stop = getattr(bridge, "stop", None)
        if stop is not None:
            try:
                stop()
            except Exception:
                log.exception("stopping %s's bridge", person_id)
