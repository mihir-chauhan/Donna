"""Settings: every option a person might need, in words, grouped by purpose.

Declared as data (SECTIONS) so a test can prove every AppConfig field is
reachable somewhere in the app — here, on another screen (ELSEWHERE), or
deliberately hidden (INTERNAL) — and none shows its raw snake_case name.

With several people most settings are shared, but a few belong to one person
(their browser and its port, their Gmail, their review password, their
account email — people.PERSON_OWNED). Those show the selected person's value
and save to them only; each card holding any says so. The People card at the
top adds, sets up and removes people.
"""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import ttk

from ... import config
from .. import readiness
from .. import theme as theme_mod
from .. import widgets as w
from ..util import PERSON_FIELDS
from . import Screen

F = w.Field
STANDARD_BROWSERS = ("Google Chrome", "Chromium", "Brave Browser",
                     "Microsoft Edge")


def _browser_choices() -> tuple:
    """The standard browsers plus the per-person Chromium copies AJAP made
    ("AJAP Chromium 2", ...), so a second person's browser can be picked."""
    folder = os.path.expanduser("~/Applications")
    try:
        copies = sorted(name[:-4] for name in os.listdir(folder)
                        if name.startswith("AJAP Chromium") and name.endswith(".app"))
    except OSError:
        copies = []
    return STANDARD_BROWSERS + tuple(copies)


BROWSERS = _browser_choices()
SOUND_DIR = "/System/Library/Sounds"

SECTIONS = [
    ("Browser & extension", "left", [
        F("browser_app", "Browser", "choice",
          choices={b: b for b in BROWSERS}),
        F("chrome_profile", "Chrome profile",
          help="Google Chrome only: the profile folder this person's jobs "
               "open in (Default, Profile 1, ...). Blank = the last used."),
        F("enable_autofill_bridge", "Connect to the AJAP browser extension",
          "bool"),
        F("autofill_port", "Extension port", "int",
          help="Changes take effect the next time AJAP starts."),
        F("window_per_job", "Open each job in its own window", "bool"),
        F("checkbox_mode", "Tick checkboxes", "choice", choices={
            "consent": "Only agreements (terms, privacy, accuracy)",
            "all": "Every checkbox (not recommended)",
            "off": "Never"}),
        F("autofill_closest_match", "Pick the closest dropdown option",
          "bool", help="When nothing matches exactly. Every such pick is "
                       "flagged for you to check."),
        F("walk_pages", "Go through multi-page forms (press Next)", "bool"),
        F("max_pages_per_application", "Most pages per form", "int"),
        F("page_load_secs", "Wait for a page to load (seconds)", "int"),
        F("autofill_wait_secs", "Wait for the extension (seconds)", "float"),
        F("autofill_command_secs", "Longest a page may take to fill (seconds)",
          "float", help="A window behind yours fills slowly; cut short, the "
                        "fill is asked for again."),
        F("first_page_secs", "Wait for the posting to load (seconds)", "float",
          help="It opens in a window nobody is looking at, where pages load "
               "slowly and may be loaded a second time before they draw."),
        F("page_change_secs", "Wait for the next page after a click (seconds)",
          "float"),
        F("page_arrive_secs", "Wait for a page on another site (seconds)",
          "float", help="After Apply sends you to the employer's own site."),
        F("use_navigator", "Let Claude find the way to the form", "bool",
          help="When no rule knows which button leads to the application "
               "(a careers page, a dialog), Claude reads the page and picks "
               "one. Never a Submit."),
        F("navigator_max_steps", "Most Claude navigation steps per job", "int"),
        F("navigator_model", "Claude model for navigation", "str"),
        F("use_pilot", "Let Claude look at the page when stuck", "bool",
          help="A screenshot with every button numbered; Claude picks the "
               "next step. Never a Submit."),
        F("pilot_max_steps", "Most screenshot-guided steps per job", "int"),
        F("pilot_model", "Claude model for screenshot-guided steps", "str"),
        F("pilot_timeout_secs", "Screenshot step time limit (seconds)", "float"),
        F("pilot_screenshots", "Show Claude the screenshot", "bool",
          help="Off: Claude decides from the numbered list of buttons alone."),
        F("trail_screenshots", "Screenshot every step for the packet", "bool"),
        F("navigator_timeout_secs", "Claude navigation time limit (seconds)",
          "float"),
    ]),
    ("AI answers", "left", [
        F("use_local_ai", "Answer leftover questions with Claude",
          "bool", help="Paragraph and unmatched questions, through claude -p "
                       "on your Claude plan. Every AI answer is flagged for "
                       "you to check; if Claude fails, the question is left "
                       "for you."),
        F("answers_model", "Claude model for answers"),
        F("answers_timeout_secs", "Claude gives up after (seconds)", "int"),
    ]),
    ("Cover letters", "left", [
        F("cover_letter_engine", "Written by", "choice", choices={
            "claude_code": "Claude plan (claude -p)",
            "claude_api": "Claude API (paid, needs a key)",
            "off": "Nobody — leave cover letters to me"}),
        F("cover_letter_model", "Claude model (Claude options only)"),
    ]),
    ("Accounts", "left", [
        F("auto_accounts", "Sign in or create accounts on job sites for me",
          "bool", help="Passwords are generated per site and kept in Saved "
                       "accounts. CAPTCHAs and email codes come to you."),
        F("account_email", "Email for new accounts",
          help="Blank = the email in your profile."),
        F("inbox_enabled", "Read sign-up codes from my email", "bool",
          help="Verification codes a site emails, taken from that inbox and "
               "typed in for you. Read-only; links in emails are never "
               "opened. Needs an app password below (Gmail: "
               "myaccount.google.com/apppasswords). Off = those steps come "
               "to you."),
        F("imap_user", "Inbox address", help="Blank = the email above."),
        F("imap_password", "Inbox app password", "secret",
          help="Blank = the Gmail app password under Email."),
        F("imap_host", "Inbox mail server",
          help="Blank = worked out from the address (imap.gmail.com)."),
        F("inbox_wait_secs", "Wait for such an email (seconds)", "int"),
        F("auth_result_secs", "Wait for a sign-in to go through (seconds)",
          "int"),
    ]),
    ("Queue & waiting for you", "right", [
        F("queue_order", "Work the queue", "choice", choices={
            "newest": "Newest postings first",
            "found": "In the order they were found",
            "job_type": "By job type (new grad, internships, co-ops)"},
          help="Jobs you prioritise always go first."),
        F("hold_tab_for_review", "Keep filled tabs open until you approve",
          "bool", help="Many forms cannot be resumed once closed."),
        F("max_held_tabs", "Most tabs held open for approval", "int"),
        F("approval_warmup_count", "Always ask me to approve my first", "int",
          help="Applications, per person — even with auto-submit on. "
               "0 = no warm-up."),
        F("portal_warmup_count", "And my first on each portal site", "int",
          help="Workday, iCIMS, Taleo, SuccessFactors, Oracle and the like, "
               "counted per kind of site. 0 = off."),
        F("review_batch_size", "Review in batches of", "int",
          help="When Donna runs AJAP: after this many applications, no new "
               "one starts until you have gone through the ones waiting on "
               "you. 0 = no batches."),
        F("held_tab_policy", "When that many are open", "choice", choices={
            "close_oldest": "Close the oldest (it is refilled on approval)",
            "pause": "Pause until I review some"}),
        F("keep_awake", "Keep this Mac awake while working", "bool",
          help="While applying or holding tabs, so an approval from your "
               "phone can still submit."),
    ]),
    ("Messages", "right", [
        F("notify_channel", "Reach me by", "choice", choices={
            "imessage": "Messages (iMessage from this Mac)",
            "email": "Email (settings below)",
            "off": "Neither — I check the app"}),
        F("imessage_contact", "Message this contact",
          help="A name in Contacts. Blank = the default for this person."),
        F("imessage_handle", "Or this number / Apple ID",
          help="Used when the contact cannot be found."),
        F("imessage_replies", "Answer by replying in Messages", "bool",
          help="Questions AJAP can't answer are texted with a suggestion; "
               "reply to answer, send a sign-in code or approve. Needs Full "
               "Disk Access for the app running AJAP (System Settings > "
               "Privacy & Security)."),
        F("review_packet", "Text me a PDF of each application", "bool",
          help="Every field filled, the cover letter and what needs you, "
               "sent whenever an application waits on you."),
        F("text_review_links", "Put review-page links in texts", "bool",
          help="Off: texts carry reply codes and a PDF instead — the page "
               "is only reachable from this Mac unless Tailscale is set up."),
        F("imessage_poll_secs", "Check for replies every (seconds)",
          "float"),
        F("imessage_assistant", "Answer questions by text", "choice",
          choices={
              "": "Default (every message)",
              "all": "Every message in the chat",
              "addressed": "Only messages starting “ajap …”",
              "off": "Never"},
          help="Text \"what did I apply to today?\" and AJAP answers from "
               "this person's data."),
    ]),
    ("Email recaps", "right", [
        F("email_enabled", "Email me when something is ready", "bool"),
        F("email_mode", "Send", "choice", choices={
            "per_application": "One email per application",
            "when_waiting": "One summary when AJAP has to wait for me"}),
        F("smtp_user", "Gmail address"),
        F("smtp_password", "Gmail app password", "secret",
          help="An app password from myaccount.google.com/apppasswords — "
               "not your normal password."),
        F("notify_email", "Send recaps to", help="Blank = the Gmail address."),
        F("smtp_host", "Mail server"),
        F("smtp_port", "Mail server port", "int"),
    ]),
    ("Review web page", "right", [
        F("review_enabled", "Serve the review page from this Mac", "bool",
          help="Password protected. Reachable from your phone over "
               "Tailscale; never from the public internet."),
        F("review_port", "Port", "int"),
        F("review_base_url", "Link address in emails",
          help="Blank = worked out from Tailscale."),
        F("recap_retention_days", "Keep recaps of submitted applications "
          "(days)", "int", help="Then the answers and cover letter are "
                                "deleted; the Applied entry stays."),
    ]),
    ("Notifications", "right", [
        F("notify_on_ready", "Play a sound when something needs you", "bool"),
        F("notify_sound", "Sound", "choice"),
    ]),
    ("Computer-use engine (paid, optional)", "advanced", [
        F("engine", "Form filling engine", "choice", choices={
            "autofill": "Extension + Claude answers (default)",
            "api": "GPT-6 Astra computer use (paid, needs OPENAI_API_KEY)",
            "codex": "GPT via Codex CLI (ChatGPT plan, needs `codex login`)"}),
        F("model", "OpenAI model"),
        F("codex_model", "Codex model",
          help="Codex engine only. Blank = the Codex CLI's default."),
        F("codex_screenshots", "Codex screenshots", "choice", choices={
            "image": "Returned inline (default)",
            "file": "Saved for view_image"}),
        F("codex_path", "Codex CLI location",
          help="Blank = found on PATH or in Homebrew."),
        F("effort", "Effort", "choice", choices={
            e: e.capitalize() for e in ("low", "medium", "high", "xhigh",
                                        "max")}),
        F("max_turns_per_application", "Most steps per application", "int"),
        F("max_applications_per_run", "Most applications per run (0 = no "
          "limit)", "int"),
        F("max_images_in_context", "Screenshots kept in memory (0 = all)",
          "int"),
        F("defer_questions", "Save questions for Review", "bool",
          help="Off: the engine stops and asks on Home mid-form."),
    ]),
    ("Timing & limits", "advanced", [
        F("page_tool_timeout_secs", "Page command timeout (seconds)",
          "float"),
        F("ats_board_cap", "Most company job boards searched per run", "int"),
        F("ats_workers", "Job boards searched at once", "int"),
        F("allowed_apps", "Apps the computer-use engine may switch to", "list"),
    ]),
]

#: Settings shown on other screens.
ELSEWHERE = {
    "submit_mode": "home", "watch_mode": "home",
    "max_per_hour": "queue", "max_per_day": "queue",
    "resume_source_path": "profile", "review_password_hash": "settings",
    "auto_poll": "find", "poll_interval_secs": "find", "github_repos": "find",
    "job_types": "find", "terms": "find",
}
#: Settings deliberately not editable: the safety interlock, and one left
#: from the removed "prepare a batch" mode.
# never_submit is a safety interlock; the rest are set per person at runtime
# (config.RUNTIME_FIELDS) and never saved.
# answers_engine has one value now ("claude_code"), so there is nothing to pick.
# upload_wait_secs is a patience, not a preference.
INTERNAL = {"never_submit", "answers_engine", "upload_wait_secs",
            *config.RUNTIME_FIELDS}


def review_link(cfg) -> str:
    """The review page's address as emails show it (may run the Tailscale CLI)."""
    try:
        from ... import webreview
        return webreview.base_url(cfg)
    except Exception:
        return "http://127.0.0.1:%s" % cfg.review_port


def sounds() -> dict:
    try:
        names = sorted(os.path.splitext(n)[0] for n in os.listdir(SOUND_DIR))
    except OSError:
        names = ["Glass"]
    return {n: n for n in names}


class SettingsScreen(Screen):
    name = "settings"
    title = "Settings"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.rowconfigure(1, weight=1)
        actions = self.header("How AJAP fills forms, writes cover letters, "
                              "and reaches you. Nothing changes until you "
                              "press Save.")
        ttk.Button(actions, text="Run setup again",
                   command=app.run_setup).pack(side="right")
        self.form = w.ConfigForm(app, on_change=self._changed)
        self.cards = {}
        self.person_notes = []      # labels naming whose settings a card holds
        scroll = w.ScrollFrame(self, app.theme)
        scroll.grid(row=1, column=0, sticky="nsew")
        body = scroll.body
        body.columnconfigure(0, weight=1, uniform="cols")
        body.columnconfigure(1, weight=1, uniform="cols")
        self.people_card = PeopleCard(body, app)
        self.people_card.grid(row=0, column=0, columnspan=2, sticky="we",
                              pady=(0, 12))
        cols = {"left": w.frame(body), "right": w.frame(body)}
        cols["left"].grid(row=1, column=0, sticky="nsew", padx=(0, 12))
        cols["right"].grid(row=1, column=1, sticky="nsew")
        advanced = w.Collapsible(body, "Advanced: computer-use engine, timing "
                                       "and limits")
        advanced.grid(row=2, column=0, columnspan=2, sticky="we",
                      pady=(14, 0))
        self.advanced = advanced
        adv_cols = {0: w.frame(advanced.body), 1: w.frame(advanced.body)}
        advanced.body.columnconfigure(0, weight=1, uniform="adv")
        advanced.body.columnconfigure(1, weight=1, uniform="adv")
        for i, f in adv_cols.items():
            f.grid(row=0, column=i, sticky="nsew", padx=(0, 12) if i == 0
                   else 0)
            f.columnconfigure(0, weight=1)
        counts = {"left": 0, "right": 0, "advanced": 0}
        for title, where, fields in SECTIONS:
            if where == "advanced":
                parent = adv_cols[counts["advanced"]]
            else:
                parent = cols[where]
                parent.columnconfigure(0, weight=1)
            card = w.Card(parent, title)
            card.grid(row=counts[where], column=0, sticky="we",
                      pady=(0, 12))
            counts[where] += 1
            row = 0
            if any(spec.attr in PERSON_FIELDS for spec in fields):
                note = w.wrap(w.label(card.body, "", "Info"), card.body)
                note.grid(row=0, column=0, columnspan=3, sticky="we",
                          pady=(0, 6))
                self.person_notes.append((note, [
                    spec.label for spec in fields
                    if spec.attr in PERSON_FIELDS]))
                row = 1
            for spec in fields:
                if spec.attr == "notify_sound":
                    spec.choices = sounds()
                row = self.form.add(card.body, spec, row)
            self.cards[title] = (card, row)

        self._extend_ai_answers()
        self._extend_email()
        self._extend_messages()
        self._extend_review()
        self.savebar = w.SaveBar(self, self.save, self.revert)
        self.savebar.grid(row=2, column=0, sticky="we")

    # --------------------------------------------------------- extra rows

    def _extra_row(self, title):
        card, row = self.cards[title]
        f = w.frame(card.body)
        f.grid(row=row, column=0, columnspan=2, sticky="we", pady=(10, 0))
        f.columnconfigure(1, weight=1)
        return f

    def _extend_ai_answers(self):
        f = self._extra_row("AI answers")
        ttk.Button(f, text="Check Claude", command=self.check_claude).grid(
            row=0, column=0, sticky="w")
        self.claude_msg = w.wrap(w.label(f, "", "Muted"), f)
        self.claude_msg.grid(row=0, column=1, sticky="we", padx=(10, 0))

    def _extend_messages(self):
        f = self._extra_row("Messages")
        ttk.Button(f, text="Send test message",
                   command=self.send_test_message).grid(row=0, column=0,
                                                        sticky="w")
        self.message_msg = w.wrap(w.label(f, "", "Muted"), f)
        self.message_msg.grid(row=0, column=1, sticky="we", padx=(10, 0))

    def send_test_message(self):
        if self.form.dirty() and not self.save():
            return
        cfg = self.app.cfg
        self.message_msg.configure(text="Sending…", style="Card.Muted.TLabel")

        def work():
            from ... import imessage
            return imessage.send_test(cfg)

        self.app.run_bg(work,
                        lambda r, e: self._result(self.message_msg, r, e))

    def _extend_email(self):
        f = self._extra_row("Email recaps")
        ttk.Button(f, text="Send test email", command=self.send_test).grid(
            row=0, column=0, sticky="w")
        self.email_msg = w.wrap(w.label(f, "", "Muted"), f)
        self.email_msg.grid(row=0, column=1, sticky="we", padx=(10, 0))

    def _extend_review(self):
        f = self._extra_row("Review web page")
        w.label(f, "Password").grid(row=0, column=0, sticky="w")
        self.password_var = tk.StringVar()
        entry = ttk.Entry(f, textvariable=self.password_var, show="•")
        entry.grid(row=0, column=1, sticky="we", padx=(10, 8))
        entry.bind("<Return>", lambda _e: self.set_password())
        ttk.Button(f, text="Set password", command=self.set_password).grid(
            row=0, column=2)
        self.password_msg = w.wrap(w.label(f, "", "Muted"), f)
        self.password_msg.grid(row=1, column=0, columnspan=3, sticky="we")
        w.label(f, "Link").grid(row=2, column=0, sticky="nw", pady=(8, 0))
        self.link_msg = w.wrap(w.label(f, "", "Muted"), f)
        self.link_msg.grid(row=2, column=1, columnspan=2, sticky="we",
                           pady=(8, 0))
        # The page binds the Tailscale address only when it starts, so
        # connecting Tailscale later needs a restart to be reachable.
        w.link(f, "Restart review page", self.restart_review).grid(
            row=4, column=1, columnspan=2, sticky="w", pady=(4, 0))
        w.label(f, "Tailscale").grid(row=3, column=0, sticky="nw",
                                     pady=(4, 0))
        self.tailscale_msg = w.wrap(w.label(f, "checking…", "Muted"), f)
        self.tailscale_msg.grid(row=3, column=1, columnspan=2, sticky="we",
                                pady=(4, 0))

    # ---------------------------------------------------------------- state

    def on_person_changed(self):
        self.form.revert()
        self.password_var.set("")
        self.savebar.say("")
        # A test result belongs to the person it was run for.
        for label in (self.claude_msg, self.message_msg, self.email_msg):
            label.configure(text="", style="Card.Muted.TLabel")

    def on_people_changed(self):
        self.people_card.refresh()

    def _show_person_notes(self):
        """'For Alex only: Gmail address, …' on cards with personal fields."""
        app = self.app
        for note, labels in self.person_notes:
            if app.multi:
                note.configure(text="%s's own: %s. The rest is shared." % (
                    app.run.name, ", ".join(labels)))
                note.grid()
            else:
                note.grid_remove()

    def refresh(self):
        cfg = self.app.cfg
        # Setup and other screens save settings too: show what is saved now,
        # keeping anything typed here and not saved yet.
        if self.form.sync() and not self.form.dirty():
            self.savebar.say("")
        self._show_person_notes()
        self.people_card.refresh()
        self.password_msg.configure(
            text="A password is set." if cfg.review_password_hash
            else "No password yet — the page stays off until you set one.",
            style="Card.Good.TLabel" if cfg.review_password_hash
            else "Card.Warn.TLabel")
        if self.app.services:     # both shell out to Tailscale: off the Tk thread
            self.app.run_bg(lambda: (review_link(cfg), readiness.tailscale_ip()),
                            self._show_network)
        else:
            self._show_network(("http://127.0.0.1:%s" % cfg.review_port, ""),
                               None)

    def _show_network(self, result, error):
        link, ip = result if error is None else ("", "")
        status = ("running" if self.app.review_server is not None
                  else self.app.review_error or "not running")
        self.link_msg.configure(text="%s  (%s)" % (link or "unknown", status))
        self.tailscale_msg.configure(
            text="Connected — this Mac is %s" % ip if ip else
            "Not connected. Install Tailscale on this Mac and your phone to "
            "review from anywhere.")

    def _changed(self):
        # Widgets fire their traces when the form itself loads values into
        # them, too (showing the screen, switching person): say "Unsaved"
        # only when something really differs from what is saved.
        if hasattr(self, "savebar"):
            if self.form.dirty():
                self.savebar.say("Unsaved changes", "Warn")
            elif self.savebar.status.cget("text") == "Unsaved changes":
                self.savebar.say("")

    def unsaved(self) -> str:
        return "settings" if self.form.dirty() else ""

    def save(self):
        before = self._review_sig()
        errors = self.form.save()
        if errors:
            self.savebar.say(errors[0], "Bad")
            return False
        if self._review_sig() != before:
            self.app.restart_review_server()
        self.app.run_checks()
        self.savebar.say("Saved.", "Good")
        self.refresh()
        return True

    def _review_sig(self):
        cfg = self.app.cfg
        return (cfg.review_enabled, cfg.review_port, cfg.review_base_url,
                cfg.review_password_hash)

    def revert(self):
        self.form.revert()
        self.savebar.say("Reverted to what is saved.")

    # -------------------------------------------------------------- actions

    def check_claude(self):
        """Whether `claude -p` can write: installed and logged in. Reads
        local credentials only — no model call, nothing billed."""
        if self.form.dirty() and not self.save():
            return
        self.claude_msg.configure(text="Checking…", style="Card.Muted.TLabel")

        def work():
            from ... import claudecode
            if not claudecode.available():
                return False, ("The `claude` CLI is not installed — install "
                               "Claude Code, then run `claude auth login`.")
            auth = claudecode.auth_status()
            if not auth.get("loggedIn"):
                return False, "Claude Code is installed but not logged in " \
                              "(run `claude auth login`)."
            return True, "Claude is ready (%s plan)." % (
                auth.get("subscriptionType") or "?")

        self.app.run_bg(work, lambda r, e: self._result(self.claude_msg, r, e))

    def send_test(self):
        if self.form.dirty() and not self.save():
            return
        cfg = self.app.cfg
        self.email_msg.configure(text="Sending…", style="Card.Muted.TLabel")

        def work():
            from ... import mailer
            return mailer.send_test(cfg)

        self.app.run_bg(work, lambda r, e: self._result(self.email_msg, r, e))

    def _result(self, target, result, error):
        ok, text = result if error is None else (False, str(error))
        target.configure(text=text, style="Card.Good.TLabel" if ok
                         else "Card.Bad.TLabel")

    def restart_review(self):
        self.app.restart_review_server()
        self.refresh()

    def set_password(self):
        plain = self.password_var.get()
        try:
            from ... import webreview
            webreview.set_password(self.app.cfg, plain)
        except Exception as e:
            self.password_msg.configure(text="Could not set it: %s" % e,
                                        style="Card.Bad.TLabel")
            return
        self.password_var.set("")
        self.app.restart_review_server()
        self.app.run_checks(slow=False)
        self.refresh()


class PeopleCard(w.Card):
    """Who AJAP applies for: add, set up, fix the browser of, or remove."""

    def __init__(self, parent, app):
        super().__init__(parent, "People",
                         "Everyone shares the job search and the queue; "
                         "profiles, resumes, answers, accounts, applications "
                         "and email stay each person's own.")
        self.app = app
        self.rows = w.frame(self.body)
        self.rows.grid(row=0, column=0, sticky="we")
        self.rows.columnconfigure(2, weight=1)
        ttk.Button(self.header, text="+ Add person",
                   command=self.add).grid(row=0, column=1, rowspan=2,
                                          sticky="e", padx=(12, 0))
        self._sig = None

    def refresh(self):
        runs = list(self.app.runs.values())
        sig = [(r.id, r.name, r.person.browser_app, r.cfg.autofill_port)
               for r in runs]
        if sig == self._sig:
            return
        self._sig = sig
        for child in self.rows.winfo_children():
            child.destroy()
        for i, run in enumerate(runs):
            ttk.Label(self.rows, text="●", style=theme_mod.person_style(
                i, "Card.")).grid(row=i, column=0, sticky="w", padx=(0, 6))
            w.label(self.rows, run.name, "Bold").grid(row=i, column=1,
                                                      sticky="w", pady=2)
            w.label(self.rows, "%s · port %s" % (run.person.browser_app,
                                                 run.cfg.autofill_port),
                    "Muted").grid(row=i, column=2, sticky="w", padx=(12, 0))
            links = w.frame(self.rows)
            links.grid(row=i, column=3, sticky="e")
            w.link(links, "Set up", lambda pid=run.id:
                   self.app.run_setup(pid)).pack(side="left")
            if len(runs) > 1:
                w.link(links, "Browser & desktop", lambda pid=run.id:
                       self.browser(pid)).pack(side="left", padx=(12, 0))
            if not run.person.is_primary:
                w.link(links, "Remove", lambda pid=run.id:
                       self.remove(pid)).pack(side="left", padx=(12, 0))

    def add(self):
        from ..people_dialog import add_person
        add_person(self.app)

    def browser(self, person_id: str):
        from ..people_dialog import BrowserSetup
        BrowserSetup(self.app, person_id)

    def remove(self, person_id: str):
        from ..people_dialog import remove_person
        remove_person(self.app, person_id)
