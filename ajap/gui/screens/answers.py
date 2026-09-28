"""Answers & accounts: what AJAP remembers on your behalf.

Saved answers are reused on every later form that asks the same question.
Saved accounts are the logins AJAP created or used on application portals;
passwords stay hidden until you ask to see or copy one.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from .. import widgets as w
from ..util import fmt_time
from . import Screen


class AnswersScreen(Screen):
    name = "answers"
    title = "Answers & accounts"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.rowconfigure(1, weight=1)
        self.header("Answers AJAP reuses on later forms, and the logins it "
                    "keeps for application sites.")
        tabs = ttk.Notebook(self)
        tabs.grid(row=1, column=0, sticky="nsew")
        self.tabs = tabs
        qa = w.frame(tabs, padding=(0, 12, 0, 0))
        accounts = w.frame(tabs, padding=(0, 12, 0, 0))
        tabs.add(qa, text="Saved answers")
        tabs.add(accounts, text="Saved accounts")
        self._build_qa(qa)
        self._build_accounts(accounts)

    # ============================================================ answers

    def _build_qa(self, f):
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)
        top = w.frame(f)
        top.grid(row=0, column=0, sticky="we", pady=(0, 8))
        top.columnconfigure(1, weight=1)
        w.label(top, "Search").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.qa_search = tk.StringVar()
        search = ttk.Entry(top, textvariable=self.qa_search,
                           style="Search.TEntry")
        search.grid(row=0, column=1, sticky="we")
        search.bind("<KeyRelease>", lambda _e: self.refresh_qa())
        self.qa_count = w.label(top, "", "Muted")
        self.qa_count.grid(row=0, column=2, padx=(12, 0))
        self.qa_table = w.Table(f, [("question", "Question", 380, True),
                                    ("answer", "Answer", 320, True)],
                                self.app.theme, selectmode="browse")
        self.qa_table.grid(row=1, column=0, sticky="nsew")
        self.qa_table.tree.bind("<<TreeviewSelect>>", lambda _e: self._qa_pick())

        edit = w.Card(f, padding=(14, 10))
        edit.grid(row=2, column=0, sticky="we", pady=(10, 0))
        body = edit.body
        body.columnconfigure(0, weight=0)   # labels hug their text
        body.columnconfigure(1, weight=1)
        w.label(body, "Question").grid(row=0, column=0, sticky="w",
                                       padx=(0, 10))
        self.qa_q = tk.StringVar()
        ttk.Entry(body, textvariable=self.qa_q).grid(row=0, column=1,
                                                     sticky="we")
        w.label(body, "Answer").grid(row=1, column=0, sticky="nw",
                                     padx=(0, 10), pady=(6, 0))
        self.qa_a = w.text(body, self.app.theme, height=3, wrap="word")
        self.qa_a.grid(row=1, column=1, sticky="we", pady=(6, 0))
        buttons = w.frame(body)
        buttons.grid(row=2, column=1, sticky="w", pady=(8, 0))
        ttk.Button(buttons, text="Save answer", style="Primary.TButton",
                   command=self.qa_save).pack(side="left")
        ttk.Button(buttons, text="New", command=self.qa_new).pack(
            side="left", padx=(8, 0))
        ttk.Button(buttons, text="Delete", command=self.qa_delete).pack(
            side="left", padx=(8, 0))
        self.qa_msg = w.label(buttons, "", "Muted")
        self.qa_msg.pack(side="left", padx=(12, 0))

    def refresh_qa(self):
        needle = self.qa_search.get().strip().lower()
        rows = [r for r in self.app.store.qa_all()
                if not needle or needle in (r["question"] + " "
                                            + (r["answer"] or "")).lower()]
        self._qa_rows = {str(i): r for i, r in enumerate(rows)}
        self.qa_table.replace([(iid, (r["question"],
                                      (r["answer"] or "").replace("\n", " ")),
                                ()) for iid, r in self._qa_rows.items()])
        self.qa_count.configure(
            text="%d saved answer%s" % (len(rows), "" if len(rows) == 1
                                        else "s") if rows else
            "No matches" if needle else
            "None yet — answers you give in Review are saved here")

    def _qa_pick(self):
        ids = self.qa_table.selected()
        if not ids:
            return
        row = self._qa_rows[ids[0]]
        self.qa_q.set(row["question"])
        self.qa_a.delete("1.0", "end")
        self.qa_a.insert("1.0", row["answer"] or "")

    def qa_new(self):
        self.qa_table.tree.selection_remove(*self.qa_table.selected())
        self.qa_q.set("")
        self.qa_a.delete("1.0", "end")
        self.qa_msg.configure(text="Type a question and its answer, then "
                                   "Save answer.", style="Card.Muted.TLabel")

    def qa_save(self):
        question = self.qa_q.get().strip()
        if not question:
            self.qa_msg.configure(text="Type the question first.",
                                  style="Card.Warn.TLabel")
            return
        self.app.store.qa_save(question, self.qa_a.get("1.0", "end").strip())
        self.refresh_qa()
        self.qa_msg.configure(text="Saved.", style="Card.Good.TLabel")

    def qa_delete(self):
        question = self.qa_q.get().strip()
        if not question:
            w.say(self.qa_msg, "Select a saved answer to delete.",
                  "Card.Warn.TLabel")
            return
        self.app.store.qa_delete(question)
        self.qa_new()
        self.refresh_qa()
        self.qa_msg.configure(text="Deleted.", style="Card.Muted.TLabel")

    # ============================================================ accounts

    def _build_accounts(self, f):
        f.columnconfigure(0, weight=1)
        f.rowconfigure(0, weight=1)
        self.acct_table = w.Table(
            f, [("site", "Site", 220, True), ("email", "Email", 220, True),
                ("status", "Status", 110, False),
                ("updated", "Last used", 130, False)],
            self.app.theme, selectmode="browse")
        self.acct_table.grid(row=0, column=0, sticky="nsew")
        self.acct_table.tree.bind("<<TreeviewSelect>>",
                                  lambda _e: self._hide_password())
        bar = w.frame(f)
        bar.grid(row=1, column=0, sticky="we", pady=(10, 0))
        bar.columnconfigure(4, weight=1)
        ttk.Button(bar, text="Show password",
                   command=self.reveal).grid(row=0, column=0)
        ttk.Button(bar, text="Copy password",
                   command=self.copy_password).grid(row=0, column=1,
                                                    padx=(8, 0))
        ttk.Button(bar, text="Forget account", style="Danger.TButton",
                   command=self.delete_account).grid(row=0, column=2,
                                                     padx=(8, 0))
        self.password_label = w.label(bar, "", "Muted")
        self.password_label.grid(row=0, column=4, sticky="w", padx=(14, 0))

    def refresh_accounts(self):
        rows = self.app.store.all_credentials(with_passwords=False)
        self.acct_table.replace([
            (r["site"], (r["site"], r.get("email") or "",
                         r.get("status") or "",
                         fmt_time(r.get("updated_at") or r.get("created_at"))),
             ()) for r in rows])
        self._hide_password()
        if not rows:
            self.password_label.configure(
                text="No saved accounts yet. AJAP adds one whenever it signs "
                     "in to, or creates an account on, a job site.")

    def _site(self):
        ids = self.acct_table.selected()
        if not ids:
            self.password_label.configure(text="Select an account first.",
                                          style="Warn.TLabel")
            return None
        return ids[0]

    def _password(self, site) -> str:
        row = self.app.store.get_credentials(site) or {}
        return row.get("password") or ""

    def _hide_password(self):
        self.password_label.configure(text="", style="Muted.TLabel")

    def reveal(self):
        site = self._site()
        if site:
            self.password_label.configure(
                text="Password: " + (self._password(site) or "(none)"),
                style="TLabel")

    def copy_password(self):
        site = self._site()
        if site:
            self.clipboard_clear()
            self.clipboard_append(self._password(site))
            self.password_label.configure(text="Copied to the clipboard.",
                                          style="Good.TLabel")

    def delete_account(self):
        site = self._site()
        if site and messagebox.askyesno(
                "Forget account", "Forget the saved login for %s? The account "
                "itself stays on the site." % site, parent=self):
            self.app.store.delete_credentials(site)
            self.refresh_accounts()

    # ============================================================ hooks

    def refresh(self):
        self.refresh_qa()
        self.refresh_accounts()

    def on_person_changed(self):
        self.qa_search.set("")
        self.qa_new()
        self.qa_msg.configure(text="")
