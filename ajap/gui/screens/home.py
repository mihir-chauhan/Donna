"""Home: is everything ready, is it running, and what is it doing.

One big button starts, pauses and resumes. Around it: how applications get
submitted, the pace, the job in flight, what is waiting on you, a readiness
checklist whose every problem links to the screen that fixes it, and a plain-
language log of what happened.

With several people the big button runs everyone at once, and one card per
person, side by side, shows each person's run: its state and job, their
counts, whether they are ready (their own browser and extension port), and a
Start/Stop of their own. The checklist below is the selected person's.
"""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import messagebox, ttk

from .. import readiness, theme as theme_mod
from .. import widgets as w
from ..util import pace_text
from . import Screen

STATUS_WORDS = {"ok": ("✓ Ready", "Good"),
                "warn": ("! Optional", "Warn"),
                "fail": ("✕ Needs fixing", "Bad"),
                "pending": ("… Checking", "Muted")}
HEADLINES = {"idle": "Stopped", "running": "Applying", "paused": "Paused",
             "waiting": "Waiting for the pace limit"}

AUTO_WARNING = (
    "In auto-submit mode AJAP submits an application by itself only when "
    "every required answer came from your profile or your saved answers, "
    "nothing is flagged for review, and there is no CAPTCHA or sign-in "
    "problem. Everything else still waits for your approval.\n\n"
    "Turn on auto-submit?")


def week_count(store) -> int:
    week_ago = time.time() - 7 * 86400
    return sum(1 for r in store.applied_history(limit=2000)
               if (r.get("applied_at") or 0) >= week_ago)


def job_text(app, run) -> tuple:
    """(headline, step) for a person's job in flight."""
    job = run.current
    if job.get("company") or job.get("title"):
        return (" — ".join(p for p in (job.get("company"), job.get("title"))
                           if p), job.get("step", ""))
    if app.running_for(run.id):
        return "Between jobs", (job.get("step")
                                or "Picking the next one from the queue.")
    # "Start" is on every start button there is: the big one ("Start
    # applying", or "Start everyone" with several people) and each card's.
    return "Nothing in progress", "Press Start to work through the queue."


class HomeScreen(Screen):
    name = "home"
    title = "Home"
    per_person = False              # shows everyone when there are several

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.rowconfigure(1, weight=1)
        self.header("AJAP finds jobs, fills the applications, and submits the "
                    "ones you approve.")
        scroll = w.ScrollFrame(self, app.theme)
        scroll.grid(row=1, column=0, sticky="nsew")
        body = scroll.body
        self.body = body
        body.columnconfigure(0, weight=3, uniform="cols")
        body.columnconfigure(1, weight=2, uniform="cols")

        self._build_run_card(body).grid(row=0, column=0, columnspan=2,
                                        sticky="we")
        self.tiles_row = self._build_tiles(body)
        self.people_row = w.frame(body)
        self.person_cards = {}          # person id -> PersonCard
        self._people_sig = None

        self.left = w.frame(body)
        self.left.columnconfigure(0, weight=1)
        self._build_ask_card(self.left)
        self.current_card = self._build_current_card(self.left)
        self.current_card.grid(row=1, column=0, sticky="we")
        self.checks_card = self._build_checks_card(body)

        self.activity = w.Collapsible(body, "Activity", open_=True)
        self.activity.grid(row=4, column=0, columnspan=2, sticky="we",
                           pady=(14, 0))
        self.log_text = w.text(self.activity.body, app.theme, height=9,
                               wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="we")
        self._layout()
        self.show_asks()

    # ---------------------------------------------------------------- build

    def _build_run_card(self, parent):
        card = w.Card(parent, padding=(18, 16))
        body = card.body
        body.columnconfigure(0, weight=0)   # the button, then its status
        body.columnconfigure(1, weight=1)
        self.run_btn = ttk.Button(body, text="Start applying",
                                  style="Big.Primary.TButton",
                                  command=self.app.toggle_run)
        self.run_btn.grid(row=0, column=0, rowspan=2, sticky="w")
        status = w.frame(body)
        status.grid(row=0, column=1, rowspan=2, sticky="w", padx=(18, 12))
        self.state_text = w.label(status, "", "H2")
        self.state_text.grid(row=0, column=0, sticky="w")
        actions = w.frame(status)
        actions.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.stop_btn = w.link(actions, "Stop", self.app.stop)
        self.stop_btn.pack(side="left")
        w.link(actions, "Change pace limits",
               lambda: self.app.show("queue")).pack(side="left", padx=(12, 0))

        mode = w.frame(body)
        mode.grid(row=0, column=2, rowspan=2, sticky="e")
        self.pace_text = w.wrap(w.label(body, "", "Muted"), body)
        self.pace_text.grid(row=2, column=0, columnspan=3, sticky="we",
                            pady=(10, 0))
        w.label(mode, "When a form is filled", "Bold").grid(row=0, column=0,
                                                            sticky="w")
        self.mode_var = tk.StringVar(value=self.app.cfg.submit_mode)
        w.radio(mode, "Wait for my approval", self.mode_var, "manual",
                command=self._set_mode).grid(row=1, column=0, sticky="w")
        w.radio(mode, "Auto-submit when fully confident", self.mode_var,
                "auto", command=self._set_mode).grid(row=2, column=0,
                                                     sticky="w")
        self.watch_var = tk.BooleanVar(value=self.app.cfg.watch_mode)
        # With several people there is no one "Right now" card to hold it.
        self.watch_all = w.check(mode, "Watch (bring each tab to the front)",
                                 self.watch_var, command=self._set_watch)
        self.watch_all.grid(row=3, column=0, sticky="w", pady=(4, 0))
        return card

    def _build_tiles(self, parent):
        row = w.frame(parent)
        self.tiles = {}
        specs = (("queued", "Queued", "queue"),
                 ("approval", "Waiting for approval", "review"),
                 ("needs", "Need you", "review"),
                 ("week", "Applied this week", "applied"))
        for i, (key, text, target) in enumerate(specs):
            row.columnconfigure(i, weight=1, uniform="tiles")
            card = w.Card(row, padding=(14, 10))
            card.grid(row=0, column=i, sticky="we",
                      padx=(0 if i == 0 else 10, 0))
            number = w.label(card.body, "0", "Tile")
            number.grid(row=0, column=0, sticky="w")
            w.label(card.body, text, "Muted").grid(row=1, column=0, sticky="w")
            for widget in (card, card.body, number):
                widget.bind("<Button-1>", lambda _e, t=target: self.app.show(t))
            self.tiles[key] = number
        return row

    def _build_current_card(self, parent):
        card = w.Card(parent, "Right now")
        body = card.body
        self.job_title = w.label(body, "", "Bold")
        self.job_title.grid(row=0, column=0, sticky="w")
        self.job_step = w.wrap(w.label(body, "", "Muted"), body)
        self.job_step.grid(row=1, column=0, sticky="we", pady=(2, 0))
        row = w.frame(body)
        row.grid(row=2, column=0, sticky="w", pady=(8, 0))
        w.check(row, "Watch it (bring each tab to the front)", self.watch_var,
                command=self._set_watch).pack(side="left")
        self.skip_btn = w.link(row, "Skip this job", self.app.skip_current)
        self.skip_btn.pack(side="left", padx=(14, 0))
        return card

    def _build_ask_card(self, parent):
        card = w.Card(parent, "AJAP has a question",
                      "Answer it here; skipping leaves the field for review.")
        self.ask_card = card
        body = card.body
        self.ask_q = w.wrap(w.label(body, "", "Bold"), body)
        self.ask_q.grid(row=0, column=0, sticky="we")
        self.ask_ctx = w.wrap(w.label(body, "", "Muted"), body)
        self.ask_ctx.grid(row=1, column=0, sticky="we")
        self.ask_var = tk.StringVar()
        entry = ttk.Entry(body, textvariable=self.ask_var)
        entry.grid(row=2, column=0, sticky="we", pady=(6, 0))
        entry.bind("<Return>", lambda _e: self._answer())
        buttons = w.frame(body)
        buttons.grid(row=3, column=0, sticky="w", pady=(8, 0))
        ttk.Button(buttons, text="Answer", style="Primary.TButton",
                   command=self._answer).pack(side="left")
        ttk.Button(buttons, text="Skip question",
                   command=lambda: self._answer(skip=True)).pack(
                       side="left", padx=(8, 0))

    def _build_checks_card(self, parent):
        card = w.Card(parent, "Ready to go?",
                      "Everything AJAP needs, and where to fix it.")
        self.checks_body = card.body
        self.checks_body.columnconfigure(1, weight=1)
        w.link(card.header, "Check again", self.app.recheck).grid(
            row=0, column=1, sticky="e")
        return card

    # --------------------------------------------------------------- layout

    def _layout(self):
        """One person: tiles, then 'Right now' beside the checklist. Several:
        a card per person, then the selected person's checklist."""
        multi = self.app.multi
        if multi:
            self.tiles_row.grid_remove()
            self._build_people()
            self.people_row.grid(row=1, column=0, columnspan=2, sticky="we",
                                 pady=(12, 0))
            self.current_card.grid_remove()
            self.left.grid(row=2, column=0, columnspan=2, sticky="we",
                           pady=(12, 0), padx=0)
            self.checks_card.grid(row=3, column=0, columnspan=2, sticky="nsew",
                                  pady=(12, 0))
            self.watch_all.grid()
        else:
            self._clear_people()
            self.people_row.grid_remove()
            self.tiles_row.grid(row=1, column=0, columnspan=2, sticky="we",
                                pady=(12, 0))
            self.current_card.grid()
            self.left.grid(row=2, column=0, columnspan=1, sticky="nsew",
                           pady=(12, 0), padx=(0, 12))
            self.checks_card.grid(row=2, column=1, columnspan=1,
                                  sticky="nsew", pady=(12, 0))
            self.watch_all.grid_remove()

    def _clear_people(self):
        for child in self.people_row.winfo_children():
            child.destroy()
        self.person_cards = {}
        self._people_sig = None

    def _build_people(self):
        sig = [(r.id, r.name) for r in self.app.runs.values()]
        if sig == self._people_sig:
            return
        self._clear_people()
        self._people_sig = sig
        for i, run in enumerate(self.app.runs.values()):
            self.people_row.columnconfigure(i, weight=1, uniform="people")
            card = PersonCard(self.people_row, self.app, run.id, i)
            card.grid(row=0, column=i, sticky="nsew",
                      padx=(0 if i == 0 else 12, 0))
            self.person_cards[run.id] = card

    def on_people_changed(self):
        self._layout()

    # ---------------------------------------------------------------- update

    def refresh(self):
        app, cfg = self.app, self.app.cfg
        state = app.group_state()
        button = {"idle": "Start applying", "running": "Pause",
                  "waiting": "Pause", "paused": "Resume"}[state]
        if app.multi and state == "idle":
            button = "Start everyone"
        self.run_btn.configure(text=button, style="Big.Primary.TButton"
                               if state in ("idle", "paused")
                               else "Big.TButton")
        self.state_text.configure(text=HEADLINES[state])
        self.stop_btn.configure(state="normal" if app.anyone_running
                                else "disabled")
        if app.multi:
            self.pace_text.configure(text=(
                "Pace limits count for each person separately: %s per hour, "
                "%s per day." % (cfg.max_per_hour or "no limit",
                                 cfg.max_per_day or "no limit")))
        else:
            store = app.store
            self.pace_text.configure(text=pace_text(
                store.applies_since(3600), cfg.max_per_hour,
                store.applies_since(86400), cfg.max_per_day))
        self.mode_var.set(cfg.submit_mode)
        self.watch_var.set(cfg.watch_mode)
        title = self.checks_card.title_label
        title.configure(text="Is %s ready?" % app.run.name if app.multi
                        else "Ready to go?")

        if app.multi:
            self._build_people()
            for card in self.person_cards.values():
                card.refresh()
        else:
            self._refresh_single()
        self.show_checks()

    def _refresh_single(self):
        app, store = self.app, self.app.store
        counts = store.counts()
        values = {"queued": counts.get("queued", 0),
                  "approval": counts.get("awaiting_approval", 0),
                  "needs": counts.get("needs_review", 0),
                  "week": week_count(store)}
        for key, value in values.items():
            self.tiles[key].configure(text=str(value))
        title, step = job_text(app, app.run)
        self.job_title.configure(text=title)
        self.job_step.configure(text=step)
        self.skip_btn.configure(state="normal" if app.current.get(
            "listing_id") else "disabled")

    def tick(self):
        self.refresh()

    def on_event(self, event):
        if self.app.active == self.name:
            self.refresh()

    def show_checks(self):
        sig = (self.app.person_id,
               [(c.key, c.status, c.detail) for c in self.app.checks])
        if sig == getattr(self, "_checks_sig", None):
            return
        self._checks_sig = sig
        body = self.checks_body
        for child in body.winfo_children():
            child.destroy()
        for i, check in enumerate(self.app.checks):
            word, kind = STATUS_WORDS.get(check.status, STATUS_WORDS["pending"])
            w.label(body, check.label, "Bold").grid(
                row=i * 2, column=0, columnspan=2, sticky="w",
                pady=(8 if i else 0, 0))
            w.label(body, word, kind).grid(row=i * 2, column=2, sticky="e")
            w.wrap(w.label(body, check.detail, "Muted"), body, pad=90).grid(
                row=i * 2 + 1, column=0, columnspan=2, sticky="we")
            if check.status in ("fail", "warn") and check.fix:
                w.link(body, "Fix", lambda s=check.fix: self.app.show(s)).grid(
                    row=i * 2 + 1, column=2, sticky="e")
        for card in self.person_cards.values():
            card.refresh_readiness()

    def show_asks(self):
        asks = self.app.pending_asks
        if not asks:
            self.ask_card.grid_remove()
            return
        req = asks[0]
        more = "  (+%d more)" % (len(asks) - 1) if len(asks) > 1 else ""
        self.ask_q.configure(text=req["question"] + more)
        self.ask_ctx.configure(text=req.get("context") or "")
        self.ask_var.set(self.app.store.qa_lookup(req["question"], 0.75) or "")
        self.ask_card.grid(row=0, column=0, sticky="we", pady=(0, 12))

    def append_log(self, entry):
        stamp = time.strftime("%H:%M", time.localtime(entry[0]))
        self.log_text.configure(state="normal")
        self.log_text.insert("end", "%s   %s\n" % (stamp, entry[1]))
        lines = int(self.log_text.index("end-1c").split(".")[0])
        if lines > 400:
            self.log_text.delete("1.0", "%d.0" % (lines - 400))
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # --------------------------------------------------------------- actions

    def _set_mode(self):
        mode = self.mode_var.get()
        cfg = self.app.cfg
        if mode == cfg.submit_mode:
            return
        if mode == "auto" and not messagebox.askyesno(
                "Auto-submit", AUTO_WARNING, parent=self):
            self.mode_var.set(cfg.submit_mode)
            return
        cfg.submit_mode = mode
        self.app.save_config()
        self.app.log("Submit mode: %s." % (
            "auto-submit when fully confident" if mode == "auto"
            else "wait for your approval"))

    def _set_watch(self):
        self.app.cfg.watch_mode = bool(self.watch_var.get())
        self.app.save_config()

    def _answer(self, skip: bool = False):
        self.app.answer_ask("" if skip else self.ask_var.get().strip())


class PersonCard(w.Card):
    """One person's run on Home: state, job, counts, readiness, controls."""

    def __init__(self, parent, app, person_id: str, index: int):
        super().__init__(parent, padding=(14, 12))
        self.app, self.person_id = app, person_id
        body = self.body
        body.columnconfigure(0, weight=0)   # the dot; the name hugs it
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="●", style=theme_mod.person_style(
            index, "Card.")).grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.name = w.link(body, "", self.select)
        self.name.grid(row=0, column=1, sticky="w")
        self.state = w.label(body, "", "Muted")
        self.state.grid(row=0, column=2, sticky="e")

        self.job = w.wrap(w.label(body, "", "Bold"), body)
        self.job.grid(row=1, column=0, columnspan=3, sticky="we", pady=(6, 0))
        self.step = w.wrap(w.label(body, "", "Muted"), body)
        self.step.grid(row=2, column=0, columnspan=3, sticky="we")
        self.counts = w.wrap(w.label(body, ""), body)
        self.counts.grid(row=3, column=0, columnspan=3, sticky="we",
                         pady=(6, 0))
        self.where = w.wrap(w.label(body, "", "Muted"), body)
        self.where.grid(row=4, column=0, columnspan=3, sticky="we",
                        pady=(6, 0))
        self.ready = w.wrap(w.label(body, ""), body)
        self.ready.grid(row=5, column=0, columnspan=3, sticky="we")

        buttons = w.frame(body)
        buttons.grid(row=6, column=0, columnspan=3, sticky="w", pady=(10, 0))
        self.start_btn = ttk.Button(buttons, text="Start",
                                    command=self.toggle)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(buttons, text="Stop", command=self.stop)
        self.stop_btn.pack(side="left", padx=(6, 0))
        self.skip_btn = w.link(buttons, "Skip this job", self.skip)
        self.skip_btn.pack(side="left", padx=(12, 0))

    @property
    def run(self):
        return self.app.runs[self.person_id]

    def refresh(self):
        app, run = self.app, self.run
        selected = self.person_id == app.person_id
        self.name.configure(text=run.name + ("  (showing)" if selected
                                             else ""))
        busy = app.running_for(self.person_id)
        state = run.state if busy else "idle"
        self.state.configure(text=HEADLINES[state], style="Card.%s.TLabel" % (
            "Good" if state == "running" else "Warn" if busy else "Muted"))
        title, step = job_text(app, run)
        self.job.configure(text=title)
        self.step.configure(text=step)
        store = run.store
        counts = store.counts()
        self.counts.configure(text=(
            "%d queued · %d to approve · %d need you · %d applied this week"
            % (counts.get("queued", 0), counts.get("awaiting_approval", 0),
               counts.get("needs_review", 0), week_count(store))))
        self.where.configure(text="Browser: %s · extension port %s" % (
            run.cfg.browser_app, run.cfg.autofill_port))
        self.refresh_readiness()
        self.start_btn.configure(text={"idle": "Start", "paused": "Resume"}
                                 .get(state, "Pause"))
        self.stop_btn.configure(state="normal" if busy else "disabled")
        self.skip_btn.configure(state="normal" if run.current.get(
            "listing_id") else "disabled")

    def refresh_readiness(self):
        text, kind = readiness.summary(self.run.checks)
        self.ready.configure(text=text, style="Card.%s.TLabel" % kind)

    # --------------------------------------------------------------- actions

    def select(self):
        self.app.select_person(self.person_id)

    def toggle(self):
        self.app.toggle_run([self.person_id])

    def stop(self):
        self.app.stop([self.person_id])

    def skip(self):
        self.app.skip_current(self.person_id)
