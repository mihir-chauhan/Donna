"""Find jobs: where to look, what to look for, how often — and look now.

"Find jobs now" runs one discovery pass directly (App.find_jobs_now), whatever
the schedule says. The old Refresh button only woke a scheduled poller, so
with the schedule off it silently did nothing.
"""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import ttk

from .. import widgets as w
from ..util import (JOB_TYPES, SCHEDULES, ago, fmt_duration, parse_links,
                    schedule_label, schedule_value, source_label)
from . import Screen
from .queue import shared_queue

KNOWN_SEASONS = ("Summer 2027", "Fall 2026", "Spring 2027", "Winter 2027",
                 "Fall 2027")

SOURCE_FIELDS = [
    w.Field("enable_simplify", "SimplifyJobs internship list", "bool"),
    w.Field("enable_zshah", "Internship list by zshah", "bool"),
    w.Field("enable_ats_direct", "Company job boards directly "
            "(Greenhouse, Lever, Ashby)", "bool"),
    w.Field("enable_jobfinder", "JobFinder (LinkedIn, Handshake, Indeed)",
            "bool", help="Links AJAP can fill are queued; the rest are "
                         "listed for you to apply to by hand."),
    w.Field("jobfinder_db_path", "JobFinder database"),
]

FILTER_FIELDS = [
    w.Field("wanted_roles", "Roles you want",
            help="Plain words. Used to skip borderline titles that are not "
                 "what you want."),
    w.Field("include_keywords", "Title must include one of", "list",
            help="Comma separated. Empty = any title."),
    w.Field("exclude_keywords", "Skip titles containing", "list"),
    w.Field("exclude_companies", "Skip these companies", "list"),
    w.Field("exclude_roles", "Skip these kinds of role", "list"),
    w.Field("skip_no_sponsorship", "Skip jobs that do not sponsor visas",
            "bool"),
    w.Field("skip_citizens_only", "Skip jobs open only to US citizens or "
            "needing a clearance", "bool",
            help="Set for you from your profile's sponsorship answer."),
    w.Field("undergrad_only", "Undergraduate roles only (skip PhD / MBA)",
            "bool"),
    w.Field("us_first", "Apply to every US job before any outside the US",
            "bool"),
    w.Field("skip_workday", "Skip Workday job sites", "bool",
            help="Workday forms are long and not every step fills itself."),
    w.Field("walk_board_postings", "Follow LinkedIn postings to the "
            "employer's form", "bool",
            help="Off: they are listed as \"apply manually\"."),
    w.Field("guess_ats_boards", "Try the company's own job board", "bool",
            help="Greenhouse, Lever and Ashby, under the name's likely token."),
    w.Field("web_resolve_per_cycle", "Web lookups per search", "int",
            help="Claude searches the web for a LinkedIn posting's real "
                 "application link."),
]


class FindScreen(Screen):
    name = "find"
    title = "Find jobs"
    per_person = False          # one search and one queue for everyone

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.rowconfigure(1, weight=1)
        actions = self.header("Choose where AJAP looks and what it keeps. "
                              "New matches go to the end of the queue.")
        self.find_btn = ttk.Button(actions, text="Find jobs now",
                                   style="Primary.TButton",
                                   command=self.find_now)
        self.find_btn.pack(side="right")

        self.form = w.ConfigForm(app, on_change=self._changed)
        scroll = w.ScrollFrame(self, app.theme)
        scroll.grid(row=1, column=0, sticky="nsew")
        body = scroll.body
        body.columnconfigure(0, weight=3, uniform="cols")
        body.columnconfigure(1, weight=2, uniform="cols")

        left = w.frame(body)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.columnconfigure(0, weight=1)
        self._build_sources(left).grid(row=0, column=0, sticky="we")
        self._build_filters(left).grid(row=1, column=0, sticky="we",
                                       pady=(12, 0))

        right = w.frame(body)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        self._build_schedule(right).grid(row=0, column=0, sticky="we")
        self._build_results(right).grid(row=1, column=0, sticky="we",
                                        pady=(12, 0))
        self._build_paste(right).grid(row=2, column=0, sticky="we",
                                      pady=(12, 0))

        self.savebar = w.SaveBar(self, self.save, self.revert)
        self.savebar.grid(row=2, column=0, sticky="we")

    # ---------------------------------------------------------------- build

    def _build_sources(self, parent):
        card = w.Card(parent, "Where to look")
        body = card.body
        row = 0
        for spec in SOURCE_FIELDS[:4]:
            row = self.form.add(body, spec, row)
        row = self.form.add(body, SOURCE_FIELDS[4], row)

        w.label(body, "Other GitHub job lists", "Bold").grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(14, 0))
        row += 1
        w.wrap(w.label(body, "Paste a repo that lists jobs in its README, a "
                       "listings.json or a CSV.", "Muted"), body).grid(
            row=row, column=0, columnspan=2, sticky="we")
        row += 1
        self.repo_list = tk.Listbox(body, height=4, width=30,
                                    activestyle="none",
                                    **self._list_colors())
        self.repo_list.grid(row=row, column=0, columnspan=2, sticky="we",
                            pady=(6, 0))
        row += 1
        add = w.frame(body)
        add.grid(row=row, column=0, columnspan=2, sticky="we", pady=(6, 0))
        add.columnconfigure(0, weight=1)
        self.repo_var = tk.StringVar()
        entry = ttk.Entry(add, textvariable=self.repo_var)
        entry.grid(row=0, column=0, sticky="we")
        entry.bind("<Return>", lambda _e: self.add_repo())
        ttk.Button(add, text="Add", command=self.add_repo).grid(
            row=0, column=1, padx=(6, 0))
        ttk.Button(add, text="Remove", command=self.remove_repo).grid(
            row=0, column=2, padx=(6, 0))
        self.form.register("github_repos", self._get_repos, self._set_repos)
        return card

    def _list_colors(self) -> dict:
        c = self.app.theme.c
        return dict(background=c["field"], foreground=c["text"],
                    selectbackground=c["select"], selectforeground=c["text"],
                    highlightthickness=1, highlightbackground=c["border"],
                    highlightcolor=c["accent"], relief="flat", borderwidth=0,
                    font=self.app.theme.fonts["body"])

    def _build_filters(self, parent):
        card = w.Card(parent, "What to look for")
        body = card.body
        body.columnconfigure(0, weight=1)

        w.label(body, "Kinds of job").grid(row=0, column=0, sticky="w")
        types = w.frame(body)
        types.grid(row=1, column=0, sticky="w", pady=(3, 0))
        self.type_vars = {}
        for value, text in JOB_TYPES:
            var = tk.BooleanVar()
            w.check(types, text, var, command=self._changed).pack(
                side="left", padx=(0, 14))
            self.type_vars[value] = var
        self.form.register(
            "job_types",
            lambda: [v for v, var in self.type_vars.items() if var.get()],
            lambda value: [var.set(v in (value or []))
                           for v, var in self.type_vars.items()])

        w.label(body, "Seasons").grid(row=2, column=0, sticky="w",
                                      pady=(10, 0))
        seasons = w.frame(body)
        seasons.grid(row=3, column=0, sticky="we", pady=(3, 0))
        seasons.columnconfigure(2, weight=1)
        self.season_vars = {}
        for i, season in enumerate(KNOWN_SEASONS):
            var = tk.BooleanVar()
            w.check(seasons, season, var, command=self._changed).grid(
                row=i // 3, column=i % 3, sticky="w", padx=(0, 14))
            self.season_vars[season] = var
        other = w.frame(seasons)
        other.grid(row=2, column=0, columnspan=3, sticky="we", pady=(4, 0))
        other.columnconfigure(1, weight=1)
        w.label(other, "Others:", "Muted").grid(row=0, column=0, sticky="w")
        self.other_seasons = tk.StringVar()
        ttk.Entry(other, textvariable=self.other_seasons).grid(
            row=0, column=1, sticky="we", padx=(6, 0))
        self.other_seasons.trace_add("write", lambda *_: self._changed())
        self.form.register("terms", self._get_terms, self._set_terms)

        row = 4
        for spec in FILTER_FIELDS:
            row = self.form.add(body, spec, row)
        return card

    def _build_schedule(self, parent):
        card = w.Card(parent, "How often to look")
        body = card.body
        self.schedule_var = tk.StringVar()
        box = ttk.Combobox(body, textvariable=self.schedule_var,
                           values=[s[0] for s in SCHEDULES], state="readonly")
        box.grid(row=0, column=0, sticky="we")
        box.bind("<<ComboboxSelected>>", lambda _e: self._changed())
        self.next_run = w.wrap(w.label(body, "", "Muted"), body)
        self.next_run.grid(row=1, column=0, sticky="we", pady=(6, 0))

        def get_auto():
            return schedule_value(self.schedule_var.get())[0]

        def get_interval():
            cfg = self.app.cfg
            label = self.schedule_var.get()
            if label == schedule_label(cfg.auto_poll, cfg.poll_interval_secs):
                return cfg.poll_interval_secs     # unchanged: keep it exact
            return schedule_value(label)[1] or cfg.poll_interval_secs

        def set_schedule(_value):
            self.schedule_var.set(schedule_label(
                self.app.cfg.auto_poll, self.app.cfg.poll_interval_secs))

        self.form.register("auto_poll", get_auto, set_schedule)
        self.form.register("poll_interval_secs", get_interval, set_schedule)
        return card

    def _build_results(self, parent):
        card = w.Card(parent, "Last search")
        self.results = w.wrap(w.label(card.body, "No search yet this session.",
                                      "Muted"), card.body)
        self.results.grid(row=0, column=0, sticky="we")
        return card

    def _build_paste(self, parent):
        card = w.Card(parent, "Add links yourself",
                      "Paste job links, one per line. They go to the front "
                      "of the queue.")
        body = card.body
        self.paste = w.text(body, self.app.theme, height=4, wrap="none")
        self.paste.grid(row=0, column=0, sticky="we")
        row = w.frame(body)
        row.grid(row=1, column=0, sticky="we", pady=(8, 0))
        ttk.Button(row, text="Add to queue", command=self.add_links).pack(
            side="left")
        self.paste_status = w.wrap(w.label(body, "", "Muted"), body)
        self.paste_status.grid(row=2, column=0, sticky="we", pady=(6, 0))
        return card

    # ------------------------------------------------------ custom fields

    def _get_repos(self):
        return list(self.repo_list.get(0, "end"))

    def _set_repos(self, repos):
        self.repo_list.delete(0, "end")
        for repo in repos or []:
            self.repo_list.insert("end", repo)

    def _get_terms(self):
        terms = [s for s, var in self.season_vars.items() if var.get()]
        terms += [t.strip() for t in self.other_seasons.get().split(",")
                  if t.strip() and t.strip() not in terms]
        return terms

    def _set_terms(self, terms):
        terms = list(terms or [])
        for season, var in self.season_vars.items():
            var.set(season in terms)
        self.other_seasons.set(", ".join(t for t in terms
                                         if t not in self.season_vars))

    # --------------------------------------------------------------- actions

    def add_repo(self):
        url = self.repo_var.get().strip()
        if not url.startswith(("https://github.com/", "http://github.com/")):
            self.savebar.say("Paste a https://github.com/… link.", "Warn")
            return
        if url not in self.repo_list.get(0, "end"):
            self.repo_list.insert("end", url)
        self.repo_var.set("")
        self._changed()

    def remove_repo(self):
        for index in reversed(self.repo_list.curselection()):
            self.repo_list.delete(index)
        self._changed()

    def add_links(self):
        urls, rejected = parse_links(self.paste.get("1.0", "end"))
        if not urls:
            self.paste_status.configure(
                text="Paste at least one http(s) link.",
                style="Card.Warn.TLabel")
            return
        result = shared_queue(self.app).add_links(urls)
        added = result["added"]
        rejected += result["rejected"]
        parts = ["Added %d to the front of the queue." % added]
        if result["applied"]:
            parts.append("%d already applied to." % result["applied"])
        if rejected:
            parts.append("Ignored: %s" % ", ".join(rejected[:3]))
        self.paste_status.configure(text=" ".join(parts),
                                    style="Card.Good.TLabel" if added
                                    else "Card.Warn.TLabel")
        if added:
            self.paste.delete("1.0", "end")
            self.app.log("Added %d link%s to the front of the queue."
                         % (added, "" if added == 1 else "s"))
            self.app.update_chrome()

    def find_now(self):
        if self.form.dirty():
            errors = self.form.save()
            if errors:
                self.savebar.say(errors[0], "Bad")
                return
        if self.app.find_jobs_now():
            self.find_btn.configure(state="disabled", text="Searching…")
            self.results.configure(text="Searching every source. This can "
                                        "take a few minutes.")

    def on_poll(self, summary, error: str):
        self.find_btn.configure(state="normal", text="Find jobs now")
        if error:
            self.results.configure(text="The search failed: " + error,
                                   style="Card.Bad.TLabel")
            return
        names = {pid: run.name for pid, run in self.app.runs.items()}
        self.results.configure(text=self._summary_text(summary, names),
                               style="Card.TLabel")

    @staticmethod
    def _summary_text(summary: dict, names: dict = None) -> str:
        lines = ["%s: %d new job%s queued, %d filtered out." % (
            ago(summary.get("at")).capitalize(), summary.get("new_queued", 0),
            "" if summary.get("new_queued", 0) == 1 else "s",
            summary.get("new_filtered", 0))]
        for source, value in sorted((summary.get("by_source") or {}).items()):
            if isinstance(value, dict):
                lines.append("  %s: %d queued, %d filtered" % (
                    source_label(source), value.get("queued", 0),
                    value.get("filtered", 0)))
            else:
                lines.append("  %s: %s new" % (source_label(source), value))
        by_person = summary.get("by_person") or {}
        if len(by_person) > 1:
            lines.append("For each person: " + "; ".join(
                "%s %d new, %d filtered" % (
                    (names or {}).get(pid, pid), s.get("new_queued", 0),
                    s.get("new_filtered", 0))
                for pid, s in by_person.items()))
        errors = summary.get("errors") or []
        if errors:
            lines.append("Problems: " + "; ".join(str(e) for e in errors[:4]))
        return "\n".join(lines)

    # ----------------------------------------------------------------- form

    def _changed(self):
        # Widgets fire their traces when the form itself loads values into
        # them, too (showing the screen, switching person): say "Unsaved"
        # only when something really differs from what is saved.
        if hasattr(self, "savebar"):
            if self.form.dirty():
                self.savebar.say("Unsaved changes", "Warn")
            elif self.savebar.status.cget("text") == "Unsaved changes":
                self.savebar.say("")

    def save(self):
        errors = self.form.save()
        if errors:
            self.savebar.say(errors[0], "Bad")
            return
        self.savebar.say("Saved. Re-checking queued jobs against the new filters…",
                         "Good")
        self.refresh()
        self.app.reapply_filters()

    def revert(self):
        self.form.revert()
        self.savebar.say("Reverted to what is saved.")

    def unsaved(self) -> str:
        return "job search settings" if self.form.dirty() else ""

    def refresh(self):
        # Setup (kinds of job, seasons, US first) and Profile (sponsorship)
        # save these settings too: show them, keeping unsaved edits here.
        if self.form.sync() and not self.form.dirty():
            self.savebar.say("")
        self.tick()

    def tick(self):
        cfg = self.app.cfg
        if not cfg.auto_poll:
            text = "Searches only run when you press Find jobs now."
        else:
            due = self.app.next_poll_at()
            text = ("Next search in %s." % fmt_duration(due - time.time())
                    if due else "The first scheduled search is running.")
        self.next_run.configure(text=text)
        if self.app.find_busy:
            self.find_btn.configure(state="disabled", text="Searching…")
