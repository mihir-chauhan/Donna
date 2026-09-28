"""Review: every application waiting on you, and every way to finish one.

The list is grouped exactly like the review web page and the digest email
(webreview.grouped): Needs your review / Needs you at the Mac / Changes being
made / Approved — submitting / Later / Submitted (recent, read-only).

Filled applications wait for approval (read the cover letter and answers, edit
any, tick "Remember" on the ones worth reusing, then Approve & submit or
Request changes). Jobs that need you (a CAPTCHA, a sign-in, a verification
code, a failed submit) offer "I'm at the Mac now" — handle it in the tab, then
Continue — or "Not now", which parks them under Later until you pick them up.
A code, a password or a security answer can also just be typed here: AJAP
enters it in the tab itself (remoteauth.py), as it does from the review page.
Any job can also be finished by hand ("Submitted it myself") or dropped.
"""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import messagebox, ttk

from ... import remoteauth, webreview
from .. import widgets as w
from ..util import job_type_label
from . import Screen
from .queue import open_urls

BLOCKER_KINDS = ("blocker",) + remoteauth.AUTH_KINDS
# Information, not a question: listed, never given an answer box.
NOTE_KINDS = ("note",)
BLOCKER_HELP = {
    "captcha": "Solve the CAPTCHA in the open browser tab, then press "
               "Continue.",
    "login": "Enter the sign-in details below, or sign in (or create the "
             "account) in the open browser tab and then press Continue.",
    "verify": "Enter the verification code from your email below, or in the "
              "open browser tab and then press Continue.",
    "sms": "Enter the code texted to your phone below, or in the open "
           "browser tab and then press Continue.",
    "mfa": "Enter the code from your authenticator app below, or in the open "
           "browser tab and then press Continue.",
    "security_question": "Answer the site's security question below, or in "
                         "the open browser tab and then press Continue.",
}
AUTH_REFUSALS = {"empty": "Fill that in first.",
                 "invalid": "That does not look like a code.",
                 "gone": "That step is no longer waiting."}
LIST_COLUMNS = [("when", "When", 80, False), ("badge", "Status", 104, False)]
ANSWER_COLUMNS = [("label", "Question", 200, True),
                  ("value", "Answer", 200, True),
                  ("source", "From", 96, False), ("check", "Check", 64, False),
                  ("remember", "Remember", 80, False),
                  ("note", "Note", 160, True)]
REMEMBER_MARKS = {True: "☑ Yes", False: "☐"}
#: Groups whose applications can still be edited and approved here.
EDITABLE_GROUPS = ("review", "changes", "at_mac")
READ_ONLY_GROUPS = ("approved", "submitted")
LEGEND = "  ·  ".join("%s: %s" % pair for pair in webreview.SOURCE_HELP)


def answer_label(answer: dict) -> str:
    """The question, with its form page when the form had several."""
    page = webreview.answer_page(answer)
    label = answer.get("label") or ""
    return "p.%d · %s" % (page, label) if page is not None else label


class ReviewScreen(Screen):
    name = "review"
    title = "Review"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.rowconfigure(1, weight=1)
        self.header("Read what AJAP wrote, change anything, then approve it. "
                    "Nothing is submitted in manual mode until you do.")
        self.selected = None
        self.listing, self.application = {}, {}
        self.cover = None
        self._cover_saved = ""
        self.answers, self._answers_saved = [], []
        self.question_vars, self._questions_shown = {}, {}
        self._list_sig = None

        panes = ttk.Panedwindow(self, orient="horizontal")
        panes.grid(row=1, column=0, sticky="nsew")
        left = w.frame(panes)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)
        self.list = w.Table(left, LIST_COLUMNS, app.theme, selectmode="browse",
                            show="tree headings")
        tree = self.list.tree
        tree.heading("#0", text="Job", anchor="w")
        tree.column("#0", width=150, minwidth=80, stretch=True)
        tree.tag_configure("group", font=app.theme.fonts.get("bold"))
        self.list.grid(row=0, column=0, sticky="nsew")
        tree.bind("<<TreeviewSelect>>", lambda _e: self._select())
        panes.add(left, weight=2)

        self.detail = w.frame(panes, padding=(14, 0, 0, 0))
        self.detail.columnconfigure(0, weight=1)
        self.detail.rowconfigure(1, weight=1)
        panes.add(self.detail, weight=5)
        w.initial_split(panes, 0.42)
        self.entries = {}                   # listing id -> grouped() entry
        self._build_detail()

    # ---------------------------------------------------------------- build

    def _build_detail(self):
        d = self.detail
        head = w.frame(d)
        head.grid(row=0, column=0, sticky="we")
        head.columnconfigure(0, weight=1)
        self.d_title = w.wrap(w.label(head, "", "H2"), head)
        self.d_title.grid(row=0, column=0, sticky="we")
        self.d_state = w.wrap(w.label(head, "", "Warn"), head)
        self.d_state.grid(row=1, column=0, sticky="we", pady=(2, 0))
        self.d_meta = w.wrap(w.label(head, "", "Muted"), head)
        self.d_meta.grid(row=2, column=0, sticky="we")

        self.scroll = w.ScrollFrame(d, self.app.theme)
        self.scroll.grid(row=1, column=0, sticky="nsew", pady=(10, 0))
        self.body = self.scroll.body
        self.body.columnconfigure(0, weight=1)

        bar = w.frame(d)
        bar.grid(row=2, column=0, sticky="we", pady=(10, 0))
        self.primary = ttk.Button(bar, text="Approve & submit",
                                  style="Primary.TButton",
                                  command=self.primary_action)
        self.primary.pack(side="left")
        self.changes_btn = ttk.Button(bar, text="Request changes…",
                                      command=self.request_changes)
        self.changes_btn.pack(side="left", padx=(8, 0))
        self.save_btn = ttk.Button(bar, text="Save edits",
                                   command=self.save_edits)
        self.save_btn.pack(side="left", padx=(8, 0))
        links = w.frame(d)
        links.grid(row=3, column=0, sticky="we", pady=(6, 0))
        self._final_links, self._links = [], []
        for text, command, final in (
                ("Submitted it myself", self.submitted_myself, True),
                ("Skip job", self.skip_job, True),
                ("Open tab", self.open_tab, False),
                ("Copy link", self.copy_link, False)):
            button = w.link(links, text, command)
            button.pack(side="left", padx=(0, 14))
            (self._final_links if final else self._links).append(button)
        self.message = w.wrap(w.label(d, "", "Muted"), d)
        self.message.grid(row=4, column=0, sticky="we", pady=(4, 0))
        self.group = ""
        self._buttons = [self.primary, self.changes_btn, self.save_btn] + \
            self._final_links + self._links

    # ---------------------------------------------------------------- data

    def _groups(self) -> list:
        return webreview.grouped(self.app.store,
                                 self.app.cfg.recap_retention_days)

    def refresh(self, force: bool = False):
        groups = self._groups()
        self.entries = {e["listing"]["id"]: e
                        for _k, _t, entries in groups for e in entries}
        sig = [(key, [(e["listing"]["id"], e["badge"],
                       e["application"].get("presence"),
                       e["application"].get("review_state"))
                      for e in entries]) for key, _t, entries in groups]
        if sig != self._list_sig or force:
            self._list_sig = sig
            self._fill_list(groups)
            ids = [lid for _k, _t, entries in groups
                   for lid in (e["listing"]["id"] for e in entries)]
            if self.selected not in ids:
                self.selected = ids[0] if ids else None
                self._render()
            elif force:
                self._render()
            if self.selected:
                tree = self.list.tree
                tree.selection_set(self.selected)
                # Its group's heading first, so the top of the list shows
                # which group the selection is in.
                parent = tree.parent(self.selected)
                if parent:
                    tree.see(parent)
                tree.see(self.selected)

    def _fill_list(self, groups):
        tree = self.list.tree
        tree.delete(*tree.get_children())
        for key, title, entries in groups:
            if not entries:
                continue
            group = tree.insert("", "end", iid="group:" + key, open=True,
                                text="%s (%d)" % (title, len(entries)),
                                tags=("group",))
            for e in entries:
                listing = e["listing"]
                name = " — ".join(p for p in (listing.get("company"),
                                              listing.get("title")) if p)
                tree.insert(group, "end", iid=listing["id"], text=name,
                            values=(webreview.when_text(e["when"]),
                                    e["badge"]),
                            tags=("flag",) if key in ("review", "at_mac")
                            else ())

    def entry_ids(self, group: str = None) -> list:
        """Listing ids shown in the list, optionally of one group only."""
        tree = self.list.tree
        groups = ["group:" + group] if group else tree.get_children()
        return [iid for g in groups if tree.exists(g)
                for iid in tree.get_children(g)]

    def tick(self):
        self.refresh()

    def on_event(self, event):
        if event.get("type") in ("awaiting_approval", "needs_review",
                                 "submitted", "submit_failed", "parked") \
                and event.get("person_id") in (None, self.app.person_id):
            self.refresh()

    def on_person_changed(self):
        # The same job can be waiting for both people: forget the selection
        # (and any unsaved edits to it) so the new person's copy is drawn.
        self.selected = None
        self._list_sig = None

    def _select(self):
        ids = self.list.selected()
        if ids and ids[0].startswith("group:"):
            children = self.list.tree.get_children(ids[0])
            target = self.selected or (children[0] if children else None)
            if target:
                self.list.tree.selection_set(target)
            return
        if not ids or ids[0] == self.selected:
            return
        if self.dirty() and not messagebox.askyesno(
                "Unsaved edits", "Discard your edits to this application?",
                parent=self):
            self.list.tree.selection_set(self.selected)
            return
        self.selected = ids[0]
        self._render()

    # --------------------------------------------------------------- render

    def _render(self):
        for child in self.body.winfo_children():
            child.destroy()
        self.question_vars = {}
        self._questions_shown = {}
        self.cover = None
        self._cover_saved = ""
        self._answers_saved = []
        self.answers = []
        lid = self.selected
        entry = self.entries.get(lid) if lid else None
        if entry is None:
            self.selected = None
            self.d_title.configure(text="Nothing waiting for you")
            self.d_state.configure(text="")
            self.d_meta.configure(text="Filled applications and jobs that "
                                       "need a hand appear here.")
            for button in self._buttons:
                button.configure(state="disabled")
            return
        store = self.app.store
        listing = store.get_listing(lid) or entry["listing"]
        application = store.application(lid) or entry["application"]
        self.listing, self.application = listing, application
        self.group = entry["group"]
        editable = self.group in EDITABLE_GROUPS
        final = application.get("review_state") in webreview.FINAL_STATES

        self.d_title.configure(text=" — ".join(
            p for p in (listing.get("company"), listing.get("title")) if p))
        self.d_state.configure(
            text="%s · %s" % (webreview.GROUP_TITLES[self.group],
                              entry["badge"]),
            style="Bad.TLabel" if self.group == "at_mac" else
            "Good.TLabel" if self.group in READ_ONLY_GROUPS else "Warn.TLabel")
        meta = [job_type_label(listing.get("job_type")),
                listing.get("location") or "",
                webreview.when_text(entry["when"]), listing.get("url") or ""]
        self.d_meta.configure(text=" · ".join(m for m in meta
                                              if m and m != "—"))
        self.primary.configure(text="Continue" if self._continues() else {
            "later": "Pick it up", "submitted": "Submitted"}.get(
            self.group, "Approve & submit"))
        self.primary.configure(state="disabled" if self.group in
                               READ_ONLY_GROUPS else "normal")
        for button in (self.changes_btn, self.save_btn):
            button.configure(state="normal" if editable else "disabled")
        for button in self._links:
            button.configure(state="normal")
        for button in self._final_links:
            button.configure(state="disabled" if final else "normal")

        row = 0
        items = store.review_items(lid, unresolved_only=True)
        notes = [i for i in items if i.get("kind") in NOTE_KINDS]
        questions = [i for i in items
                     if i.get("kind") not in BLOCKER_KINDS + NOTE_KINDS]
        if application.get("review_note"):
            card = w.Card(self.body, "Your requested changes")
            w.wrap(w.label(card.body, application["review_note"]),
                   card.body).grid(row=0, column=0, sticky="we")
            card.grid(row=row, column=0, sticky="we", pady=(0, 10))
            row += 1
        if entry["blockers"] and not final:
            self._blockers_card(entry["blockers"]).grid(
                row=row, column=0, sticky="we", pady=(0, 10))
            row += 1
        if self.group == "submitted":
            card = w.Card(self.body)
            w.wrap(w.label(card.body, "Submitted. This recap is read-only "
                           "and is deleted %d days after submitting; the job "
                           "stays in Applied." % self.app.cfg
                           .recap_retention_days, "Muted"), card.body).grid(
                row=0, column=0, sticky="we")
            card.grid(row=row, column=0, sticky="we", pady=(0, 10))
            row += 1
        if questions and editable:
            self._questions_card(questions).grid(row=row, column=0,
                                                 sticky="we", pady=(0, 10))
            row += 1
        if notes:
            self._notes_card(notes).grid(row=row, column=0, sticky="we",
                                         pady=(0, 10))
            row += 1
        self._cover_card(application, editable).grid(
            row=row, column=0, sticky="we", pady=(0, 10))
        row += 1
        self._answers_card(application, editable).grid(row=row, column=0,
                                                       sticky="we")
        self.message.configure(text="")

    def _blockers_card(self, blockers):
        presence = self.application.get("presence") or ""
        card = w.Card(self.body, "Something needs you at the Mac")
        row = 0
        for i, item in enumerate(blockers):
            w.wrap(w.label(card.body, item.get("question") or "", "Bold"),
                   card.body).grid(row=row, column=0, sticky="we",
                                   pady=(6 if i else 0, 0))
            row += 1
            if item.get("context"):
                w.wrap(w.label(card.body, item["context"], "Muted"),
                       card.body).grid(row=row, column=0, sticky="we")
                row += 1
            w.wrap(w.label(card.body, BLOCKER_HELP.get(
                item.get("kind"), "Handle it in the open browser tab, then "
                "press Continue."), "Info"), card.body).grid(
                    row=row, column=0, sticky="we")
            row += 1
            if item.get("id") is not None \
                    and item.get("kind") in remoteauth.REMOTE_KINDS:
                self._auth_inputs(card.body, item).grid(
                    row=row, column=0, sticky="we", pady=(4, 0))
                row += 1
        if presence == "later":
            text = "Saved for later. Press Pick it up when you are ready."
        elif presence == "at_mac":
            text = "You are at the Mac: handle it in the tab, then Continue."
        else:
            text = "Handle it now, or come back to it later."
        w.wrap(w.label(card.body, text, "Muted"), card.body).grid(
            row=row, column=0, sticky="we", pady=(8, 0))
        buttons = w.frame(card.body)
        buttons.grid(row=row + 1, column=0, sticky="w", pady=(6, 0))
        if presence != "later":
            if presence != "at_mac":
                ttk.Button(buttons, text="I'm at the Mac now",
                           command=self.at_mac).pack(side="left",
                                                     padx=(0, 8))
            ttk.Button(buttons, text="Not now — come back later",
                       command=self.later).pack(side="left")
        return card

    def _auth_inputs(self, parent, item):
        """A code / sign-in / answer entry for one sign-in step. What is typed
        is handed to the controller, which enters it in the held tab."""
        box = w.frame(parent)
        box.columnconfigure(1, weight=1)
        row = 0
        asked = time.strftime("%H:%M", time.localtime(item.get("created_at")
                                                     or time.time()))
        status = "Asked at %s." % asked
        if item.get("auth_state"):
            status += " AJAP is entering what you sent now."
        w.label(box, status, "Muted").grid(row=row, column=0, columnspan=3,
                                           sticky="w")
        row += 1
        if item.get("auth_error"):
            w.wrap(w.label(box, "The last try was rejected: "
                           + item["auth_error"], "Bad"), box).grid(
                row=row, column=0, columnspan=3, sticky="we")
            row += 1
        kind, iid = item["kind"], item["id"]
        if kind == "login":
            site = remoteauth.site_for(item, self.listing)
            saved = (self.app.store.get_credentials(site) or {}).get("email") \
                if site else ""
            email = tk.StringVar(value=saved or "")
            password = tk.StringVar()
            w.label(box, "Email or username").grid(row=row, column=0, sticky="w")
            ttk.Entry(box, textvariable=email).grid(row=row, column=1,
                                                    sticky="we", padx=(8, 0))
            w.label(box, "Password").grid(row=row + 1, column=0, sticky="w",
                                          pady=(4, 0))
            ttk.Entry(box, textvariable=password, show="•").grid(
                row=row + 1, column=1, sticky="we", padx=(8, 0), pady=(4, 0))
            ttk.Button(box, text="Sign in", style="Primary.TButton",
                       command=lambda: self.send_login(iid, email, password)
                       ).grid(row=row + 1, column=2, padx=(8, 0), pady=(4, 0))
            return box
        value = tk.StringVar()
        w.label(box, "Answer" if kind == "security_question" else "Code").grid(
            row=row, column=0, sticky="w")
        ttk.Entry(box, textvariable=value).grid(row=row, column=1, sticky="we",
                                                padx=(8, 0))
        ttk.Button(box, text="Send" if kind == "security_question"
                   else "Enter code", style="Primary.TButton",
                   command=lambda: self.send_code(iid, value)).grid(
            row=row, column=2, padx=(8, 0))
        if kind in remoteauth.CODE_KINDS:
            w.link(box, "Resend code", lambda: self.resend_code(iid)).grid(
                row=row + 1, column=1, sticky="w", pady=(4, 0))
        return box

    def send_code(self, item_id: int, var) -> str:
        problem = remoteauth.provide_code(self.app.store, self.selected,
                                          item_id, var.get())
        return self._auth_sent(problem, "AJAP is entering it in the tab now.")

    def send_login(self, item_id: int, email_var, password_var) -> str:
        problem = remoteauth.provide_login(self.app.store, self.app.cfg,
                                           self.listing, item_id,
                                           email_var.get(), password_var.get())
        password_var.set("")
        return self._auth_sent(problem, "AJAP is signing in in the tab now.")

    def resend_code(self, item_id: int) -> str:
        problem = remoteauth.request_resend(self.app.store, self.selected,
                                            item_id)
        return self._auth_sent(problem, "AJAP will press the site's Resend "
                                        "button.")

    def _auth_sent(self, problem: str, done: str) -> str:
        if problem:
            self._say(AUTH_REFUSALS.get(problem, problem), "Warn")
            return problem
        # The review service enters it while no run is going; a run does so
        # between applications.
        start = getattr(self.app.controller, "start_review_service", None)
        if start is not None and not self.app.running:
            start()
        self.app.log("Sent a sign-in step for %s." % self._job_name())
        self.refresh(force=True)
        self._say(done, "Good")
        return ""

    def _questions_card(self, questions):
        card = w.Card(self.body, "Questions AJAP could not answer",
                      "Your answers are remembered for future applications.")
        for i, item in enumerate(questions):
            w.wrap(w.label(card.body, item.get("question") or "", "Bold"),
                   card.body).grid(row=i * 2, column=0, sticky="we",
                                   pady=(8 if i else 0, 2))
            var = tk.StringVar(value=item.get("answer") or self.app.store
                               .qa_lookup(item.get("question") or "", 0.75)
                               or "")
            ttk.Entry(card.body, textvariable=var).grid(
                row=i * 2 + 1, column=0, sticky="we")
            self.question_vars[item["id"]] = var
            self._questions_shown[item["id"]] = var.get()
        return card

    def _notes_card(self, notes):
        card = w.Card(self.body, "Notes", "For your information — nothing "
                      "to answer.")
        for i, item in enumerate(notes):
            text = item.get("question") or ""
            if item.get("context"):
                text += " — " + item["context"]
            w.wrap(w.label(card.body, text, "Muted"), card.body).grid(
                row=i, column=0, sticky="we", pady=(4 if i else 0, 0))
        return card

    def _cover_card(self, application, editable: bool = True):
        card = w.Card(self.body, "Cover letter")
        letter = application.get("cover_letter") or ""
        self.cover = w.text(card.body, self.app.theme, height=9, wrap="word",
                            undo=True)
        self.cover.insert("1.0", letter)
        if not editable:
            self.cover.configure(state="disabled")
        self.cover.grid(row=0, column=0, sticky="we")
        self._cover_saved = letter
        if not letter:
            w.wrap(w.label(card.body, "No cover letter was written for this "
                           "one. Type one here if the form asks for it.",
                           "Muted"), card.body).grid(
                row=1, column=0, sticky="we", pady=(4, 0))
        return card

    def _answers_card(self, application, editable: bool = True):
        hint = ("Double-click an answer to change it. Click Remember to reuse "
                "an answer for future questions like it. Highlighted rows are "
                "worth checking." if editable else "Read-only.")
        card = w.Card(self.body, "Every answer AJAP entered", hint)
        self.answers = [dict(a) for a in application.get("answers") or []]
        self._answers_saved = [dict(a) for a in self.answers]
        self._answers_editable = editable
        height = max(3, min(len(self.answers), 14))
        self.answer_table = w.Table(card.body, ANSWER_COLUMNS, self.app.theme,
                                    selectmode="browse", height=height)
        self.answer_table.grid(row=0, column=0, sticky="we")
        if editable:
            self.answer_table.tree.bind("<Double-1>", self._edit_answer)
            self.answer_table.tree.bind("<ButtonRelease-1>",
                                        self._click_answer, add="+")
        self._fill_answers()
        if not self.answers:
            w.label(card.body, "No answers were recorded.", "Muted").grid(
                row=1, column=0, sticky="w", pady=(4, 0))
        else:
            w.wrap(w.label(card.body, LEGEND, "Muted"), card.body).grid(
                row=1, column=0, sticky="we", pady=(6, 0))
        return card

    def _fill_answers(self):
        rows = []
        for i, a in enumerate(self.answers):
            check = "Revised" if a.get("revised") else \
                "Check" if a.get("flagged") else ""
            if a.get("required") and not str(a.get("value") or "").strip():
                check = "Missing"
            remember = REMEMBER_MARKS[bool(a.get("remember"))] \
                if webreview.can_remember(a) else ""
            rows.append((str(i), (answer_label(a), a.get("value") or "",
                                  webreview.SOURCE_LABELS.get(
                                      a.get("source"), a.get("source") or ""),
                                  check, remember, a.get("note") or ""),
                         ("flag",) if check else ()))
        self.answer_table.replace(rows)

    def _click_answer(self, event):
        tree = self.answer_table.tree
        if tree.identify_column(event.x) != "#5":      # the Remember column
            return
        iid = tree.identify_row(event.y)
        if iid:
            self.toggle_remember(int(iid))

    def toggle_remember(self, index: int) -> bool:
        """Flip "Remember for future questions like this" on one answer."""
        answer = self.answers[index]
        if not webreview.can_remember(answer):
            return False
        answer["remember"] = not answer.get("remember")
        self._fill_answers()
        return True

    def _edit_answer(self, event):
        tree = self.answer_table.tree
        iid = tree.identify_row(event.y)
        if not iid or tree.identify_column(event.x) == "#5":
            return
        box = tree.bbox(iid, "value")
        if not box:
            return
        x, y, width, height = box
        var = tk.StringVar(value=self.answers[int(iid)].get("value") or "")
        editor = ttk.Entry(tree, textvariable=var)
        editor.place(x=x, y=y, width=width, height=height)
        editor.focus_set()
        editor.select_range(0, "end")

        def commit(_e=None):
            if not editor.winfo_exists():
                return
            value = var.get()
            answer = self.answers[int(iid)]
            if value != (answer.get("value") or ""):
                answer.update(value=value, source="user", flagged=False)
                self._fill_answers()
            editor.destroy()

        editor.bind("<Return>", commit)
        editor.bind("<FocusOut>", commit)
        editor.bind("<Escape>", lambda _e: editor.destroy())

    # ------------------------------------------------------------- editing

    def _cover_text(self) -> str:
        if self.cover is None or not self.cover.winfo_exists():
            return self._cover_saved
        return self.cover.get("1.0", "end").rstrip("\n")

    def dirty(self) -> bool:
        if not self.selected:
            return False
        return (self._cover_text() != self._cover_saved
                or self.answers != self._answers_saved
                or any(v.get() != self._questions_shown.get(k)
                       for k, v in self.question_vars.items()))

    def unsaved(self) -> str:
        return "an application in Review" if self.dirty() else ""

    def save_edits(self, quiet: bool = False):
        lid = self.selected
        if not lid or self.group not in EDITABLE_GROUPS:
            return
        store = self.app.store
        if self.answers != self._answers_saved:
            store.set_answers(lid, self.answers)
            self._answers_saved = [dict(a) for a in self.answers]
        # Only answers you ticked "Remember" on are reused on other forms.
        webreview.remember_answers(store, self.answers)
        letter = self._cover_text()
        if letter != self._cover_saved:
            store.save_application(lid, cover_letter=letter)
            self._cover_saved = letter
        for item_id, var in self.question_vars.items():
            if var.get().strip():
                store.resolve_review_item(item_id, var.get().strip())
        if not quiet:
            self._say("Saved.", "Good")

    def save(self):          # Cmd-S
        self.save_edits()

    def _say(self, text, kind="Muted"):
        w.say(self.message, text, kind + ".TLabel")

    # ------------------------------------------------------------- actions

    def _job_name(self) -> str:
        return (self.listing.get("company") or "this job") if self.selected \
            else ""

    def primary_action(self):
        if not self.selected:
            return
        if self._continues():
            self.continue_job()
        elif self.group == "later":
            self.pick_up()
        elif self.group in EDITABLE_GROUPS:
            self.approve()

    def _continues(self) -> bool:
        """Whether the primary action is Continue: a job that needs you, or
        one parked with questions before its form was finished."""
        return self.group == "at_mac" or (
            self.group == "review"
            and self.listing.get("status") == "needs_review")

    def at_mac(self):
        """You are at the Mac: the controller brings the tab to the front."""
        lid = self.selected
        self.app.store.save_application(lid, presence="at_mac")
        self.app.log("You are at the Mac for %s." % self._job_name())
        self.refresh(force=True)
        self._say("AJAP will bring its tab to the front. Handle it there, "
                  "then press Continue.", "Good")

    def later(self):
        """Not now: park it under Later and let AJAP carry on."""
        lid = self.selected
        self.save_edits(quiet=True)
        self.app.store.save_application(lid, presence="later")
        self.app.log("Saved %s for later." % self._job_name())
        self.refresh(force=True)
        self._say("Moved to Later. AJAP carries on with other jobs.", "Good")

    def pick_up(self):
        """Bring a job back from Later: resume it, or reopen it next."""
        lid = self.selected
        store = self.app.store
        store.save_application(lid, presence="")
        resume = getattr(self.app.controller, "resume_application", None)
        if self.app.running and resume is not None:
            resume(lid)
            note = "AJAP is picking it up."
        else:
            store.set_status(lid, "queued", reason="picked up by you")
            store.send_to_front(lid)
            note = "It is at the front of the queue."
        self.app.log("Picked up %s. %s" % (self._job_name(), note))
        self.selected = None
        self.refresh(force=True)
        self._say(note, "Good")

    def approve(self):
        lid = self.selected
        self.save_edits(quiet=True)
        controller = self.app.controller
        if controller is not None and hasattr(controller, "approve"):
            controller.approve(lid)
        else:
            self.app.store.save_application(lid, review_state="approved",
                                            approved_at=time.time())
        later = "" if self.app.running else \
            " It will be submitted when you press Start applying."
        self.app.log("Approved %s.%s" % (self._job_name(), later))
        self._say("Approved.%s" % later, "Good")
        self.refresh(force=True)

    def continue_job(self):
        lid = self.selected
        self.save_edits(quiet=True)
        # What a controller waiting on the open tab watches for.
        webreview.set_presence(self.app.store, self.application, "continue")
        controller = self.app.controller
        resume = getattr(controller, "resume_application", None)
        if self.app.running and resume is not None:
            resume(lid)
            note = "AJAP is picking it up from the open tab."
        else:
            self.app.store.set_status(lid, "queued", reason="continued by you")
            note = self.app.run_now(lid)
        self.app.log("Continuing %s. %s" % (self._job_name(), note))
        self.selected = None
        self.refresh(force=True)
        self._say("Continuing. " + note, "Good")

    def request_changes(self):
        lid = self.selected
        if not lid:
            return
        note = w.ask_text(self.winfo_toplevel(), "Request changes",
                          "What should AJAP change? It rewrites the cover "
                          "letter and flagged answers, then asks you again.",
                          multiline=True, theme=self.app.theme,
                          ok_text="Send")
        if not note:
            return
        self.save_edits(quiet=True)
        self.app.store.save_application(lid, review_state="changes_requested",
                                        review_note=note)
        self.app.log("Asked for changes to %s." % self._job_name())
        self.refresh(force=True)
        self._say("Changes requested.", "Good")

    def submitted_myself(self):
        lid = self.selected
        if not lid or not messagebox.askyesno(
                "Mark as submitted", "Record %s as submitted by you? It "
                "moves to Applied." % self._job_name(), parent=self):
            return
        self.save_edits(quiet=True)
        name = self._job_name()
        mark = getattr(self.app.controller, "mark_submitted_by_user", None)
        if mark is not None:
            self._finish_in_background(lambda: mark(lid), "Recorded %s as "
                                       "submitted by you." % name)
            return
        self.app.store.mark_submitted(lid, "submitted by you")
        self._record_ledger(submitted=True)
        self.app.log("Recorded %s as submitted by you." % name)
        self.selected = None
        self.refresh(force=True)

    def skip_job(self):
        lid = self.selected
        if not lid or not messagebox.askyesno(
                "Skip job", "Skip %s? AJAP will not apply to it." %
                self._job_name(), parent=self):
            return
        if self.app.current.get("listing_id") == lid:
            self.app.skip_current()
        name = self._job_name()
        dismiss = getattr(self.app.controller, "dismiss", None)
        if dismiss is not None:
            # It closes the job's browser tab through AppleScript, which can
            # take seconds (or wait on a macOS permission prompt).
            self._finish_in_background(lambda: dismiss(lid),
                                       "Skipped %s." % name)
            return
        self.app.store.set_status(lid, "skipped", reason="skipped by you")
        self._record_ledger(submitted=False)
        self.app.log("Skipped %s." % name)
        self.selected = None
        self.refresh(force=True)

    def _finish_in_background(self, work, done_text: str):
        """Run a controller call that may be slow off the Tk thread; the
        buttons stay disabled until it is done, then the list follows."""
        for button in self._buttons:
            button.configure(state="disabled")
        self._say("Working…")
        person = self.app.person_id

        def done(_result, error):
            if self.app.person_id == person:
                self.selected = None
            self.refresh(force=True)
            self.app.update_chrome()
            if error is not None:
                self.app.log("%s failed: %s" % (done_text.rstrip("."), error),
                             person)
                self._say("That did not work: %s" % error, "Bad")
            else:
                self.app.log(done_text, person)
                self._say(done_text, "Good")

        self.app.run_bg(work, done)

    def _record_ledger(self, submitted: bool):
        """Remember the decision beyond this database, so it is never
        offered again (see ajap.ledger)."""
        try:
            from ... import config, ledger
            ledger.Ledger(config.ledger_path_for(self.app.cfg)).record(
                self.listing, submitted=submitted)
        except Exception as e:
            self.app.log("Could not update the applied-jobs ledger: %s" % e)

    def open_tab(self):
        if self.selected and self.listing.get("url"):
            open_urls(self.app, [self.listing["url"]])

    def copy_link(self):
        token = (self.application or {}).get("review_token")
        if not token:
            token = (self.app.store.save_application(self.selected) or {}).get(
                "review_token")
        try:
            url = webreview.review_url(self.app.cfg, token)
        except Exception:
            self._say("The review web page is not available yet.", "Warn")
            return
        self.clipboard_clear()
        self.clipboard_append(url)
        self._say("Copied " + url, "Good")
