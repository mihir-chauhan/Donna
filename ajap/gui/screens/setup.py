"""First-run setup: eight short steps from nothing to ready to apply.

Shown instead of Home on first launch (no profile yet, or setup never
finished) and from Settings ("Run setup again"). Every step is prefilled from
what is already saved, and Next saves that step — profile keys through
`store.profile_set_many`, settings through `app.save_config` — so leaving
halfway keeps everything entered so far. Skip moves on without saving; Back
saves what it can, then goes back. Nothing here is set only here: every
field is also on Profile, Find jobs or Settings.

Whether setup is finished lives in the database's `meta` table, so it follows
the data directory rather than the machine — and so each person has their
own. The wizard always works on the selected person (`app.store`, `app.cfg`):
their profile and documents, and their own Gmail and review password, while
the job, submit and pace steps edit the settings everyone shares.
"""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import filedialog, ttk

from .. import readiness
from .. import widgets as w
from ..util import JOB_TYPES
from . import Screen
from .find import KNOWN_SEASONS
from .profile import (DEFAULT_ANSWERS, SCREENING_NOTE, after_import,
                      store_document, sync_sponsorship)

SETUP_FLAG = "setup_done"

YOU_FIELDS = [("first_name", "First name"), ("last_name", "Last name"),
              ("preferred_name", "Preferred name"), ("pronouns", "Pronouns"),
              ("email", "Email"), ("phone", "Phone"),
              ("city", "City"), ("state", "State / province"),
              ("country", "Country"), ("linkedin", "LinkedIn"),
              ("github", "GitHub"), ("website", "Website / portfolio")]
#: What a default answer starts as when the profile has none yet.
ANSWER_DEFAULTS = {"willing_to_relocate": "Yes",
                   "work_arrangement": "Onsite, hybrid or remote",
                   "how_did_you_hear": "LinkedIn", "over_18": "Yes",
                   "previously_employed": "No", "relatives_at_company": "No",
                   "referred": "No", "non_compete": "No"}
QUEUE_ORDERS = (("newest", "Newest postings first"),
                ("found", "In the order AJAP found them"),
                ("job_type", "By job type: new grad, then internships, "
                             "then co-ops"))
GMAIL_HELP = ("Gmail needs an app password, not your normal one: turn on "
              "2-Step Verification in your Google Account, open "
              "myaccount.google.com/apppasswords, create one called AJAP "
              "and paste the 16 letters here.")
TAILSCALE_HELP = ("Tailscale links this Mac and your phone privately. Install "
                  "it on both (tailscale.com/download) and sign in with the "
                  "same account; the review link then works from anywhere, "
                  "and never from the public internet.")


# ------------------------------------------------------------ the flag

def needs_setup(store) -> bool:
    """True on first launch: no profile yet, or setup never finished."""
    return not store.profile_all() or not store.meta_get(SETUP_FLAG)


def mark_setup_done(store) -> None:
    store.meta_set(SETUP_FLAG, "1")


def full_name(profile: dict) -> str:
    """'First Last' from the profile's name fields ('' when neither is set)."""
    return " ".join(p for p in (profile.get("first_name"),
                                profile.get("last_name")) if p)


# ------------------------------------------------------------ the screen

class SetupScreen(Screen):
    name = "setup"
    title = "Set up AJAP"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.rowconfigure(1, weight=1)
        self.steps = [
            ("Welcome", "What AJAP does", self._welcome, None),
            ("You", "How forms will know you", self._you, self._save_you),
            ("Resume", "Resume & documents", self._resume, None),
            ("Jobs", "What to look for", self._jobs, self._save_jobs),
            ("Answers", "Default answers", self._answers,
             self._save_answers),
            ("Submitting", "How to submit", self._submitting,
             self._save_submitting),
            ("Phone", "Review on your phone", self._phone, self._save_phone),
            ("Done", "You're set", self._done, None),
        ]
        self.step = 0
        self.vars = {}

        head = w.frame(self)
        head.grid(row=0, column=0, sticky="we", pady=(0, 12))
        head.columnconfigure(0, weight=1)
        self.title_label = w.label(head, self.title, "H1")
        self.title_label.grid(row=0, column=0, sticky="w")
        self.retitle()
        self.step_label = w.label(head, "", "Muted")
        self.step_label.grid(row=0, column=1, sticky="e")
        self.progress = ttk.Progressbar(head, maximum=len(self.steps) - 1,
                                        mode="determinate")
        self.progress.grid(row=1, column=0, columnspan=2, sticky="we",
                           pady=(8, 0))

        self.scroll = w.ScrollFrame(self, app.theme)
        self.scroll.grid(row=1, column=0, sticky="nsew")
        self.scroll.body.columnconfigure(0, weight=1)

        bar = w.frame(self, padding=(0, 10, 0, 0))
        bar.grid(row=2, column=0, sticky="we")
        bar.columnconfigure(1, weight=1)
        self.back_btn = ttk.Button(bar, text="Back", command=self.back)
        self.back_btn.grid(row=0, column=0)
        self.message = w.wrap(w.label(bar, "", "Muted"), bar, pad=330)
        self.message.grid(row=0, column=1, sticky="we", padx=12)
        self.skip_btn = w.link(bar, "Skip this step", self.skip)
        self.skip_btn.grid(row=0, column=2, padx=(0, 10))
        self.next_btn = ttk.Button(bar, text="Next", style="Primary.TButton",
                                   command=self.next)
        self.next_btn.grid(row=0, column=3)

    # ------------------------------------------------------------ steps

    def restart(self):
        self.step = 0

    def on_person_changed(self):
        self.restart()

    def on_show(self):
        self._render()

    def refresh(self):
        """Not a redraw: the App refreshes every screen after background work
        (re-applying filters after a sponsorship change, say), and redrawing
        here would throw away what is being typed into the current step.
        Each step reads what is saved whenever it is shown."""

    def _render(self):
        body = self.scroll.body
        for child in body.winfo_children():
            child.destroy()
        self.vars = {}
        short, title, build, _save = self.steps[self.step]
        last = len(self.steps) - 1
        self.step_label.configure(text="Step %d of %d · %s" % (
            self.step + 1, len(self.steps), short))
        self.progress.configure(value=self.step)
        card = w.Card(body, title)
        card.grid(row=0, column=0, sticky="we")
        build(card.body)
        self.back_btn.configure(state="normal" if self.step else "disabled")
        if 0 < self.step < last:
            self.skip_btn.grid()
        else:
            self.skip_btn.grid_remove()
        self.next_btn.configure(text="Get started" if self.step == 0 else
                                "Go to Home" if self.step == last else
                                "Save & continue")
        self.say("")
        self.scroll.canvas.yview_moveto(0)

    def say(self, text: str, kind: str = "Muted"):
        w.say(self.message, text, kind + ".TLabel")

    def _save_step(self) -> str:
        save = self.steps[self.step][3]
        return save() if save is not None else ""

    def next(self):
        error = self._save_step()
        if error:
            self.say(error, "Bad")
            return
        if self.step == len(self.steps) - 1:
            self.finish()
            return
        self.step += 1
        self._render()

    def back(self):
        if self.step == 0:
            return
        self._save_step()          # keep what is valid; errors are dropped
        self.step -= 1
        self._render()

    def skip(self):
        if self.step < len(self.steps) - 1:
            self.step += 1
            self._render()

    def finish(self):
        mark_setup_done(self.app.store)
        self.app.run_checks(slow=False)
        self.app.log("Setup finished.")
        self.restart()
        self.app.show("home")

    # ------------------------------------------------------------ helpers

    def _text(self, parent, text: str, row: int = 0, kind: str = "",
              pady=(0, 8)):
        w.wrap(w.label(parent, text, kind), parent).grid(
            row=row, column=0, columnspan=2, sticky="we", pady=pady)
        return row + 1

    def _field_grid(self, parent, fields, values: dict, row: int,
                    choices: dict = None, secret=()) -> int:
        """Label-over-field pairs in two columns. Returns the next free row."""
        parent.columnconfigure(0, weight=1, uniform="setup")
        parent.columnconfigure(1, weight=1, uniform="setup")
        choices = choices or {}
        for i, (key, text) in enumerate(fields):
            r, c = row + (i // 2) * 2, i % 2
            pad = (0, 12) if c == 0 else (0, 0)
            w.label(parent, text).grid(row=r, column=c, sticky="w",
                                       padx=pad, pady=(8 if i > 1 else 0, 0))
            var = tk.StringVar(value=values.get(key) or "")
            if key in choices:
                entry = ttk.Combobox(parent, textvariable=var, width=12,
                                     values=choices[key])
            else:
                entry = ttk.Entry(parent, textvariable=var, width=12,
                                  show="•" if key in secret else "")
            entry.grid(row=r + 1, column=c, sticky="we", padx=pad,
                       pady=(2, 0))
            self.vars[key] = var
        return row + ((len(fields) + 1) // 2) * 2

    def _heading(self, parent, text: str, row: int) -> int:
        w.label(parent, text, "Bold").grid(row=row, column=0, columnspan=2,
                                           sticky="w", pady=(14, 4))
        return row + 1

    def _save_profile(self, keys) -> int:
        """Write the given keys' fields where they differ from the profile."""
        saved = self.app.store.profile_all()
        edits = {k: self.vars[k].get().strip() for k in keys
                 if k in self.vars
                 and self.vars[k].get().strip() != (saved.get(k) or "")}
        return self.app.store.profile_set_many(edits)

    def _int(self, key: str, label: str, low: int = 0):
        try:
            value = int(self.vars[key].get().strip())
        except ValueError:
            value = None
        if value is None or value < low:
            raise ValueError("%s: enter a whole number of %d or more."
                             % (label, low))
        return value

    # ------------------------------------------------------ 1 welcome

    def _welcome(self, body):
        row = self._text(body, "AJAP finds internship, new-grad and co-op "
                         "postings, fills in the applications for you, and "
                         "keeps a recap of every answer so you can check it "
                         "before anything is sent.")
        row = self._text(body, "It runs on this Mac: forms are filled by the "
                         "AJAP browser extension, and questions it cannot "
                         "answer from your profile — and cover letters — are "
                         "written by Claude through Claude Code (`claude -p`) "
                         "on your own Claude plan, so your resume and those "
                         "questions are sent to Anthropic. Install Claude "
                         "Code and run `claude auth login` first.", row)
        row = self._text(body, "In manual mode nothing is submitted until you "
                         "approve it — here, or from your phone.", row)
        self._text(body, "This takes about five minutes, and everything can "
                   "be changed later in Profile and Settings.", row, "Muted")

    # ------------------------------------------------------------ 2 you

    def _you(self, body):
        profile = self.app.store.profile_all()
        row = self._text(body, "Forms are filled from these. Import them "
                         "from your profile file, or type them in.", 0,
                         "Muted")
        bar = w.frame(body)
        bar.grid(row=row, column=0, columnspan=2, sticky="we", pady=(0, 10))
        bar.columnconfigure(1, weight=1)
        source = ("%s's profile.json" % self.app.run.name if self.app.multi
                  else "asset/profile.json")
        ttk.Button(bar, text="Import from " + source,
                   command=self.import_profile).grid(row=0, column=0)
        self.import_msg = w.wrap(w.label(bar, "", "Muted"), bar, pad=260)
        self.import_msg.grid(row=0, column=1, sticky="we", padx=(10, 0))
        self._field_grid(body, YOU_FIELDS, profile, row + 1)

    def import_profile(self):
        from ... import profile_file
        before = self.app.store.profile_all().get("needs_sponsorship") or ""
        try:
            result = profile_file.apply_to_store(
                self.app.store,
                asset_dir=getattr(self.app.cfg, "asset_dir", "") or None)
        except (OSError, ValueError) as e:
            self.import_msg.configure(text="Could not import: %s" % e,
                                      style="Card.Bad.TLabel")
            return
        after_import(self.app, before)
        profile = self.app.store.profile_all()
        for key, var in self.vars.items():
            var.set(profile.get(key, ""))
        note = "Imported %d fields." % result["count"]
        if result["warnings"]:
            note += " Missing: " + ", ".join(result["warnings"][:3])
        self.import_msg.configure(text=note, style="Card.Good.TLabel")

    def _save_you(self) -> str:
        email = self.vars["email"].get().strip()
        if email and "@" not in email:
            return "That email address does not look right."
        old_full = full_name(self.app.store.profile_all())
        self._save_profile([k for k, _l in YOU_FIELDS])
        profile = self.app.store.profile_all()
        full = full_name(profile)
        # Full name is on Profile, not here: fill it in, and keep it in step
        # with a changed first or last name unless it was typed differently.
        if full and profile.get("full_name", "") in ("", old_full):
            self.app.store.profile_set("full_name", full)
        return ""

    # --------------------------------------------------------- 3 resume

    def _resume(self, body):
        row = self._text(body, "Your resume is uploaded to every application "
                         "and is what Claude answers questions from. "
                         "A PDF works best.", 0, "Muted")
        self.doc_labels = {}
        for kind, text, required in (("resume", "Resume", True),
                                     ("transcript", "Transcript (optional)",
                                      False)):
            row = self._heading(body, text, row)
            line = w.frame(body)
            line.grid(row=row, column=0, columnspan=2, sticky="we")
            line.columnconfigure(1, weight=1)
            ttk.Button(line, text="Choose…",
                       command=lambda k=kind: self.choose_document(k)).grid(
                row=0, column=0)
            shown = w.wrap(w.label(line, ""), line, pad=120)
            shown.grid(row=0, column=1, sticky="we", padx=(10, 0))
            self.doc_labels[kind] = (shown, required)
            row += 1
        self._show_documents()

    def _show_documents(self):
        docs = self.app.store.docs()
        for kind, (shown, required) in self.doc_labels.items():
            names = [d["label"] for d in docs if d["kind"] == kind]
            if names:
                shown.configure(text=", ".join(names), style="Card.TLabel")
            else:
                shown.configure(text="None yet — AJAP cannot apply without "
                                "one." if required else "None",
                                style="Card.Warn.TLabel" if required
                                else "Card.Muted.TLabel")

    def choose_document(self, kind: str, path: str = None):
        filetypes = [("PDF", "*.pdf"), ("All files", "*")]
        path = path or filedialog.askopenfilename(
            parent=self, title="Choose your %s" % kind, filetypes=filetypes)
        if not path:
            return
        try:
            store_document(self.app.store, kind, path)
        except OSError as e:
            self.say("Could not add it: %s" % e, "Bad")
            return
        self._show_documents()
        self.say("Added %s." % os.path.basename(path), "Good")
        self.app.run_checks(slow=False)

    # ----------------------------------------------------------- 4 jobs

    def _jobs(self, body):
        cfg, profile = self.app.cfg, self.app.store.profile_all()
        body.columnconfigure(0, weight=1, uniform="setup")
        body.columnconfigure(1, weight=1, uniform="setup")
        for column, text in enumerate(("Kinds of job", "Seasons")):
            w.label(body, text, "Bold").grid(row=0, column=column,
                                             sticky="w", pady=(0, 4))
        row = 1
        self.type_vars = {}
        for i, (code, text) in enumerate(JOB_TYPES):
            var = tk.BooleanVar(value=code in cfg.job_types)
            w.check(body, text, var).grid(row=row + i, column=0, sticky="w")
            self.type_vars[code] = var
        self.season_vars = {}
        for i, season in enumerate(KNOWN_SEASONS):
            var = tk.BooleanVar(value=season in cfg.terms)
            w.check(body, season, var).grid(row=row + i, column=1, sticky="w")
            self.season_vars[season] = var
        row += max(len(JOB_TYPES), len(KNOWN_SEASONS))

        row = self._heading(body, "Work authorization", row)
        row = self._field_grid(body, [
            ("work_authorization", "Authorized to work in the US?"),
            ("needs_sponsorship", "Will you need visa sponsorship?")],
            profile, row, choices={"work_authorization": ("Yes", "No"),
                                   "needs_sponsorship": ("Yes", "No")})
        row = self._text(body, "If you need sponsorship, AJAP skips jobs open "
                         "only to US citizens or needing a security "
                         "clearance.", row, "Muted", pady=(4, 0))

        row = self._heading(body, "Where", row)
        row = self._field_grid(body, [("location_preference",
                                       "Preferred locations")], profile, row)
        self.us_first = tk.BooleanVar(value=cfg.us_first)
        w.check(body, "Apply to every US job before any outside the US",
                self.us_first).grid(row=row, column=0, columnspan=2,
                                    sticky="w", pady=(6, 0))
        row += 1

        row = self._heading(body, "Order to apply in", row)
        self.order_var = tk.StringVar(value=cfg.queue_order)
        for value, text in QUEUE_ORDERS:
            w.radio(body, text, self.order_var, value).grid(
                row=row, column=0, columnspan=2, sticky="w")
            row += 1
        self._text(body, "Jobs you move to the top of the queue always go "
                   "first.", row, "Muted", pady=(2, 0))

    def _save_jobs(self) -> str:
        types = [code for code, var in self.type_vars.items() if var.get()]
        if not types:
            return "Pick at least one kind of job."
        cfg = self.app.cfg
        others = [t for t in cfg.terms if t not in self.season_vars]
        seasons = [s for s, var in self.season_vars.items() if var.get()]
        if not seasons and not others:
            return "Pick at least one season."
        before = self.app.store.profile_all().get("needs_sponsorship")
        self._save_profile(["work_authorization", "needs_sponsorship",
                            "location_preference"])
        cfg.job_types = types
        cfg.terms = seasons + others
        cfg.us_first = bool(self.us_first.get())
        cfg.queue_order = self.order_var.get()
        self.app.save_config()
        needs = self.vars["needs_sponsorship"].get().strip()
        if needs != (before or ""):
            sync_sponsorship(self.app, needs)
        return ""

    # -------------------------------------------------------- 5 answers

    def _answers(self, body):
        profile = self.app.store.profile_all()
        values = {key: profile.get(key) or ANSWER_DEFAULTS.get(key, "")
                  for key, _l, _c in DEFAULT_ANSWERS}
        row = self._text(body, "Most forms ask these. AJAP answers them "
                         "from here; pick a suggestion or type your own.", 0,
                         "Muted")
        row = self._field_grid(
            body, [(key, text) for key, text, _c in DEFAULT_ANSWERS], values,
            row, choices={key: c for key, _t, c in DEFAULT_ANSWERS if c})
        self._text(body, SCREENING_NOTE, row, "Info", pady=(12, 0))

    def _save_answers(self) -> str:
        self._save_profile([key for key, _l, _c in DEFAULT_ANSWERS])
        return ""

    # ----------------------------------------------------- 6 submitting

    def _submitting(self, body):
        cfg = self.app.cfg
        self.mode_var = tk.StringVar(value=cfg.submit_mode)
        row = 0
        for value, text, help_ in (
                ("manual", "Manual — I approve every application",
                 "AJAP fills the form, keeps the tab open and waits for your "
                 "approval here or on your phone."),
                ("auto", "Automatic when AJAP is sure",
                 "Submits by itself only when every required answer came "
                 "from your profile or saved answers and nothing needs a "
                 "look. Anything else waits for you.")):
            w.radio(body, text, self.mode_var, value).grid(
                row=row, column=0, columnspan=2, sticky="w",
                pady=(8 if row else 0, 0))
            w.wrap(w.label(body, help_, "Muted"), body, pad=34).grid(
                row=row + 1, column=0, columnspan=2, sticky="we",
                padx=(26, 0))
            row += 2
        row = self._heading(body, "Pace", row)
        row = self._field_grid(body, [
            ("max_per_hour", "Most applications per hour (0 = no limit)"),
            ("max_per_day", "Most per day (0 = no limit)")],
            {"max_per_hour": str(cfg.max_per_hour),
             "max_per_day": str(cfg.max_per_day)}, row)
        row = self._heading(body, "Tabs waiting for approval", row)
        row = self._field_grid(body, [("max_held_tabs",
                                       "Most tabs held open")],
                               {"max_held_tabs": str(cfg.max_held_tabs)}, row)
        self.policy_var = tk.StringVar(value=cfg.held_tab_policy)
        for value, text in (("close_oldest", "At the limit, close the oldest "
                             "(it is reopened and refilled when approved)"),
                            ("pause", "At the limit, pause until I review "
                                      "some")):
            w.radio(body, text, self.policy_var, value).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(4, 0))
            row += 1
        self.awake_var = tk.BooleanVar(value=cfg.keep_awake)
        w.check(body, "Keep this Mac awake while applying or holding tabs",
                self.awake_var).grid(row=row, column=0, columnspan=2,
                                     sticky="w", pady=(10, 0))

    def _save_submitting(self) -> str:
        try:
            per_hour = self._int("max_per_hour", "Per hour")
            per_day = self._int("max_per_day", "Per day")
            held = self._int("max_held_tabs", "Tabs held open", low=1)
        except ValueError as e:
            return str(e)
        cfg = self.app.cfg
        cfg.submit_mode = self.mode_var.get()
        cfg.max_per_hour, cfg.max_per_day = per_hour, per_day
        cfg.max_held_tabs = held
        cfg.held_tab_policy = self.policy_var.get()
        cfg.keep_awake = bool(self.awake_var.get())
        self.app.save_config()
        return ""

    # ---------------------------------------------------------- 7 phone

    def _phone(self, body):
        cfg = self.app.cfg
        row = self._text(body, "AJAP reaches you through Messages on this "
                         "Mac: it texts you when something is ready, sends "
                         "the questions it couldn't answer with a suggested "
                         "answer, and you reply right in Messages. It also "
                         "serves a password-protected review page; email is "
                         "optional.", 0, "Muted")
        from ... import imessage
        row = self._heading(body, "Messages", row)
        row = self._text(
            body, "Texts go to %s (change it in Settings > Messages). To let "
            "AJAP read your replies, give the app running it Full Disk "
            "Access: System Settings > Privacy & Security > Full Disk "
            "Access." % (imessage.contact_for(cfg)
                         or cfg.imessage_handle or "your contact"),
            row, "Info")
        if self.app.multi:
            row = self._text(body, "The password and Gmail below are %s's "
                             "own: they sign in to see only their jobs, and "
                             "recaps go to their inbox." % self.app.run.name,
                             row, "Info")
        row = self._heading(body, "Review page password", row)
        row = self._field_grid(body, [("password", "New password (8+ "
                                                   "characters)")],
                               {}, row, secret=("password",))
        self.password_state = w.label(body, "")
        self.password_state.grid(row=row - 1, column=1, sticky="w")
        self._show_password_state()

        row = self._heading(body, "Email (optional)", row)
        self.email_on = tk.BooleanVar(value=cfg.email_enabled)
        w.check(body, "Email me when something is ready", self.email_on).grid(
            row=row, column=0, columnspan=2, sticky="w")
        row = self._field_grid(body, [("smtp_user", "Gmail address"),
                                      ("smtp_password", "Gmail app password")],
                               {"smtp_user": cfg.smtp_user,
                                "smtp_password": cfg.smtp_password},
                               row + 1, secret=("smtp_password",))
        row = self._text(body, GMAIL_HELP, row, "Muted", pady=(4, 0))
        self.email_mode = tk.StringVar(value=cfg.email_mode)
        for value, text in (("per_application", "One email per application"),
                            ("when_waiting", "One summary when AJAP has to "
                                             "wait for me")):
            w.radio(body, text, self.email_mode, value).grid(
                row=row, column=0, columnspan=2, sticky="w", pady=(4, 0))
            row += 1
        line = w.frame(body)
        line.grid(row=row, column=0, columnspan=2, sticky="we", pady=(8, 0))
        line.columnconfigure(1, weight=1)
        ttk.Button(line, text="Send test email",
                   command=self.send_test).grid(row=0, column=0)
        self.email_msg = w.wrap(w.label(line, "", "Muted"), line, pad=140)
        self.email_msg.grid(row=0, column=1, sticky="we", padx=(10, 0))
        row += 1

        row = self._heading(body, "Tailscale", row)
        self.tailscale_msg = w.wrap(w.label(body, "Checking…", "Muted"), body)
        self.tailscale_msg.grid(row=row, column=0, columnspan=2, sticky="we")
        self._text(body, TAILSCALE_HELP, row + 1, "Muted", pady=(4, 0))
        if self.app.services:            # shells out to the Tailscale CLI
            self.app.run_bg(readiness.tailscale_ip, self._show_tailscale)
        else:
            self._show_tailscale("", None)

    def _show_password_state(self):
        done = bool(self.app.cfg.review_password_hash)
        self.password_state.configure(
            text="✓ A password is set" if done else "Not set yet",
            style="Card.Good.TLabel" if done else "Card.Warn.TLabel")

    def _show_tailscale(self, ip, error):
        if not self.tailscale_msg.winfo_exists():
            return
        if ip and error is None:
            self.tailscale_msg.configure(
                text="Connected — this Mac is %s." % ip,
                style="Card.Good.TLabel")
        else:
            self.tailscale_msg.configure(
                text="Not connected. Without it the review page only works "
                     "on this Mac.", style="Card.Warn.TLabel")

    def _save_email(self) -> str:
        user = self.vars["smtp_user"].get().strip()
        if user and "@" not in user:
            return "That Gmail address does not look right."
        cfg = self.app.cfg
        cfg.smtp_user = user
        cfg.smtp_password = self.vars["smtp_password"].get().strip()
        cfg.email_enabled = bool(self.email_on.get())
        cfg.email_mode = self.email_mode.get()
        self.app.save_config()
        return ""

    def _save_phone(self) -> str:
        plain = self.vars["password"].get()
        if plain:
            from ... import webreview
            try:
                webreview.set_password(self.app.cfg, plain)
            except ValueError as e:
                return "Review page password: %s." % e
            self.vars["password"].set("")
            self.app.restart_review_server()
            self._show_password_state()
        return self._save_email()

    def send_test(self):
        error = self._save_email()
        if error:
            self.email_msg.configure(text=error, style="Card.Bad.TLabel")
            return
        cfg = self.app.cfg
        self.email_msg.configure(text="Sending…", style="Card.Muted.TLabel")

        def work():
            from ... import mailer
            return mailer.send_test(cfg)

        def done(result, error):
            if not self.email_msg.winfo_exists():
                return
            ok, text = result if error is None else (False, str(error))
            self.email_msg.configure(text=text, style="Card.Good.TLabel"
                                     if ok else "Card.Bad.TLabel")

        self.app.run_bg(work, done)

    # ----------------------------------------------------------- 8 done

    def _done(self, body):
        row = self._text(body, "That's everything AJAP needs. Next:")
        for i, line in enumerate((
                "1.  Find jobs — check where AJAP looks and press "
                "Find jobs now.",
                "2.  Home — press Start applying. AJAP fills applications "
                "one by one, at your pace.",
                "3.  Review — approve each one here or from the emailed "
                "link on your phone.")):
            self._text(body, line, row + i, pady=(0, 6))
        self._text(body, "Change any of this later in Profile, Find jobs and "
                   "Settings, or run setup again from Settings.",
                   row + 3, "Muted", pady=(8, 0))
