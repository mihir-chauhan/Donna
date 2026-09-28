"""Applied: every application sent, what happened next, and what was sent."""
from __future__ import annotations

import csv
import tkinter as tk
from tkinter import filedialog, ttk

from ...webreview import SOURCE_LABELS
from .. import widgets as w
from ..util import OUTCOME_LABELS, fmt_time, job_type_label
from . import Screen
from .queue import open_urls
from .review import ANSWER_COLUMNS, answer_label

HISTORY_LIMIT = 2000
# Company and Role stretch (and shrink): with fixed widths adding up to more
# than the pane, Kind and Outcome were cut off at the right edge.
COLUMNS = [("date", "Applied", 122, False), ("company", "Company", 130, True),
           ("title", "Role", 180, True), ("type", "Kind", 78, False),
           ("outcome", "Outcome", 96, False)]


class AppliedScreen(Screen):
    name = "applied"
    title = "Applied"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.rows = {}
        self.rowconfigure(2, weight=1)
        actions = self.header("Everything AJAP (or you) submitted. Set the "
                              "outcome as you hear back.")
        ttk.Button(actions, text="Export CSV…",
                   command=self.export_csv).pack(side="right")

        bar = w.frame(self)
        bar.grid(row=1, column=0, sticky="we", pady=(0, 8))
        bar.columnconfigure(1, weight=1)
        w.label(bar, "Search").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.search_var = tk.StringVar()
        search = ttk.Entry(bar, textvariable=self.search_var,
                           style="Search.TEntry")
        search.grid(row=0, column=1, sticky="we")
        search.bind("<KeyRelease>", lambda _e: self.refresh())
        self.count = w.label(bar, "", "Muted")
        self.count.grid(row=0, column=2, padx=(12, 0))
        # Archived applications (archived by text through Donna) stay on
        # record here, marked; untick to hide them.
        self.archived_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Show archived", variable=self.archived_var,
                        command=self.refresh).grid(row=0, column=3,
                                                   padx=(12, 0))

        panes = ttk.Panedwindow(self, orient="horizontal")
        panes.grid(row=2, column=0, sticky="nsew")
        self.table = w.Table(panes, COLUMNS, app.theme, selectmode="browse")
        self.table.tree.bind("<<TreeviewSelect>>", lambda _e: self._render())
        self.table.tree.bind("<Double-1>", lambda _e: self.open_posting())
        panes.add(self.table, weight=3)
        self.detail = w.frame(panes, padding=(14, 0, 0, 0))
        self.detail.columnconfigure(0, weight=1)
        self.detail.rowconfigure(1, weight=1)
        panes.add(self.detail, weight=2)
        w.initial_split(panes, 0.58)
        self._build_detail()

    def _build_detail(self):
        d = self.detail
        head = w.frame(d)
        head.grid(row=0, column=0, sticky="we")
        head.columnconfigure(1, weight=1)
        self.d_title = w.wrap(w.label(head, "", "H2"), head)
        self.d_title.grid(row=0, column=0, columnspan=2, sticky="we")
        self.d_meta = w.wrap(w.label(head, "", "Muted"), head)
        self.d_meta.grid(row=1, column=0, columnspan=2, sticky="we")
        w.label(head, "Outcome", "Bold").grid(row=2, column=0, sticky="w",
                                              pady=(8, 0))
        self.outcome_var = tk.StringVar()
        self.outcome_box = ttk.Combobox(
            head, textvariable=self.outcome_var, state="readonly", width=16,
            values=list(OUTCOME_LABELS.values()))
        self.outcome_box.grid(row=2, column=1, sticky="w", padx=(10, 0),
                              pady=(8, 0))
        self.outcome_box.bind("<<ComboboxSelected>>",
                              lambda _e: self.set_outcome())
        w.link(head, "Open posting", self.open_posting).grid(
            row=3, column=0, sticky="w", pady=(6, 0))

        scroll = w.ScrollFrame(d, self.app.theme)
        scroll.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        self.sent = scroll.body
        self.sent.columnconfigure(0, weight=1)

    # ---------------------------------------------------------------- data

    def refresh(self):
        store = self.app.store
        rows = store.applied_history(
            self.search_var.get().strip(), limit=HISTORY_LIMIT,
            archived=None if self.archived_var.get() else False)
        self.rows = {r["id"]: r for r in rows}
        self.table.replace([
            (r["id"], (fmt_time(r.get("applied_at")), r.get("company") or "",
                       r.get("title") or "", job_type_label(r.get("job_type")),
                       OUTCOME_LABELS.get(r.get("outcome") or "", "")
                       + (" (archived)" if r.get("archived_at") else "")), ())
            for r in rows])
        self.count.configure(text="%d application%s" % (
            len(rows), "" if len(rows) == 1 else "s"))
        if not self.table.selected() and rows:
            self.table.tree.selection_set(rows[0]["id"])
        self._render()

    def on_event(self, event):
        if event.get("type") == "submitted" and self.app.active == self.name \
                and event.get("person_id") in (None, self.app.person_id):
            self.refresh()

    def on_person_changed(self):
        self.search_var.set("")
        self.table.replace([])

    def _selected(self):
        ids = self.table.selected()
        return self.rows.get(ids[0]) if ids else None

    def _render(self):
        for child in self.sent.winfo_children():
            child.destroy()
        row = self._selected()
        if row is None:
            searching = bool(self.search_var.get().strip())
            self.d_title.configure(
                text="Select an application" if self.rows else
                "Nothing matches that search" if searching else
                "Nothing applied to yet")
            self.d_meta.configure(
                text="" if self.rows or searching else
                "Applications AJAP submits (or you mark as submitted in "
                "Review) are listed here.")
            self.outcome_var.set("")
            self.outcome_box.configure(state="disabled")
            return
        self.outcome_box.configure(state="readonly")
        self.d_title.configure(text=" — ".join(
            p for p in (row.get("company"), row.get("title")) if p))
        self.d_meta.configure(text="Applied %s · %s" % (
            fmt_time(row.get("applied_at")), row.get("status_reason") or ""))
        self.outcome_var.set(OUTCOME_LABELS.get(row.get("outcome") or "", ""))

        application = self.app.store.application(row["id"]) or {}
        letter = application.get("cover_letter") or ""
        card = w.Card(self.sent, "Cover letter sent")
        if letter:
            box = w.text(card.body, self.app.theme, height=7, wrap="word")
            box.insert("1.0", letter)
            box.configure(state="disabled")
            box.grid(row=0, column=0, sticky="we")
        else:
            w.label(card.body, "None.", "Muted").grid(row=0, column=0,
                                                      sticky="w")
        card.grid(row=0, column=0, sticky="we", pady=(0, 10))

        answers = application.get("answers") or []
        card = w.Card(self.sent, "Answers sent")
        if answers:
            table = w.Table(card.body, ANSWER_COLUMNS[:3], self.app.theme,
                            height=min(len(answers), 12))
            table.replace([(str(i), (answer_label(a), a.get("value") or "",
                                     SOURCE_LABELS.get(a.get("source"), "")),
                            ()) for i, a in enumerate(answers)])
            table.grid(row=0, column=0, sticky="we")
        else:
            w.wrap(w.label(card.body, "Not kept: recaps are deleted %d days "
                           "after submitting." % self.app.cfg
                           .recap_retention_days, "Muted"), card.body).grid(
                row=0, column=0, sticky="we")
        card.grid(row=1, column=0, sticky="we")

    # ------------------------------------------------------------- actions

    def set_outcome(self):
        row = self._selected()
        if row is None:
            return
        by_label = {v: k for k, v in OUTCOME_LABELS.items()}
        outcome = by_label.get(self.outcome_var.get(), "")
        self.app.store.set_outcome(row["id"], outcome)
        row["outcome"] = outcome
        self.table.tree.set(row["id"], "outcome", OUTCOME_LABELS[outcome])

    def open_posting(self):
        row = self._selected()
        if row and row.get("url"):
            open_urls(self.app, [row["url"]])

    def export_csv(self, path: str = None):
        path = path or filedialog.asksaveasfilename(
            parent=self, title="Export applications", defaultextension=".csv",
            initialfile="ajap-applied.csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return None
        rows = self.app.store.applied_history(limit=100000)
        with open(path, "w", newline="") as f:
            out = csv.writer(f)
            out.writerow(["applied", "company", "role", "kind", "outcome",
                          "link"])
            for r in rows:
                out.writerow([fmt_time(r.get("applied_at")), r.get("company"),
                              r.get("title"), job_type_label(r.get("job_type")),
                              OUTCOME_LABELS.get(r.get("outcome") or "", ""),
                              r.get("url")])
        self.app.log("Exported %d applications to %s." % (len(rows), path))
        return path
