"""Profile: the facts every application is filled from, and your documents.

Fields are grouped the way forms ask for them, with human labels; the keys
underneath are what ajap.fieldmap matches form fields against, so the
standard ones can be emptied but not removed. Fields you add yourself can be.

"Default answers" are the screening questions nearly every form asks (start
date, relocation, "how did you hear about us"...). Shared with the setup
wizard, which asks for the same keys.
"""
from __future__ import annotations

import os
import shutil
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ... import config
from .. import widgets as w
from ..util import humanize
from . import Screen

YES_NO = ("Yes", "No")
#: (profile key, label, suggested answers — the field also takes any text).
DEFAULT_ANSWERS = [
    ("start_date", "Earliest start date", ()),
    ("willing_to_relocate", "Willing to relocate?", YES_NO),
    ("work_arrangement", "Work arrangement", (
        "Onsite, hybrid or remote", "Onsite", "Hybrid", "Remote")),
    ("how_did_you_hear", "How did you hear about the job?", (
        "LinkedIn", "Job board", "Company website", "Referral",
        "Career fair", "Handshake")),
    ("over_18", "18 or older?", YES_NO),
    ("previously_employed", "Worked at the company before?", YES_NO),
    ("relatives_at_company", "Relatives at the company?", YES_NO),
    ("referred", "Referred by an employee?", YES_NO),
    ("non_compete", "Bound by a non-compete?", YES_NO),
]
ANSWER_CHOICES = {key: choices for key, _l, choices in DEFAULT_ANSWERS
                  if choices}
SCREENING_NOTE = ("The last four are usually No. AJAP still flags them for "
                  "you to check when your resume mentions the company.")

PROFILE_GROUPS = [
    ("Contact", [
        ("first_name", "First name"), ("last_name", "Last name"),
        ("preferred_name", "Preferred name"), ("full_name", "Full name"),
        ("pronouns", "Pronouns"),
        ("email", "Email"), ("phone", "Phone"),
        ("phone_country_code", "Phone country code"),
        ("address", "Street address"), ("city", "City"),
        ("state", "State / province"), ("zip", "ZIP / postal code"),
        ("country", "Country")]),
    ("Links", [("linkedin", "LinkedIn"), ("github", "GitHub"),
               ("website", "Website / portfolio")]),
    ("Education", [
        ("school", "School"), ("degree", "Degree"), ("major", "Major"),
        ("gpa", "GPA"), ("grad_date", "Graduation date"),
        ("school_options_priority", "School as named in dropdowns")]),
    ("Work authorization", [
        ("work_authorization", "Authorized to work in the US?"),
        ("needs_sponsorship", "Will you need visa sponsorship?")]),
    ("Preferences", [
        ("location_preference", "Preferred locations"),
        ("compensation_expectations", "Pay expectations"),
        ("strength_areas", "Strengths / focus areas")]),
    ("Default answers", [(key, text) for key, text, _c in DEFAULT_ANSWERS]),
    ("Voluntary self-identification (optional)", [
        ("gender", "Gender"), ("race", "Race / ethnicity"),
        ("hispanic_or_latino", "Hispanic or Latino?"),
        ("veteran_status", "Veteran status"),
        ("disability_status", "Disability status")]),
]
GROUP_NOTES = {"Default answers": "Used for the screening questions most "
                                   "forms ask. " + SCREENING_NOTE}
STANDARD_KEYS = {key for _g, fields in PROFILE_GROUPS for key, _l in fields}
DOC_KINDS = [("resume", "Resume"), ("transcript", "Transcript"),
             ("letter", "Cover-letter template"), ("other", "Other document")]
DOC_LABELS = dict(DOC_KINDS)


def sync_sponsorship(app, needs_sponsorship: str) -> None:
    """Skip citizens-only / clearance jobs exactly when you need sponsorship,
    and re-sort the jobs already found to match.

    With several people the profile answer alone decides, per person (the
    filters read it); the shared skip_citizens_only switch would force the
    skip on everyone, so it is left alone and only this person's queue is
    re-sorted.
    """
    if app.multi:
        app.reapply_filters([app.person_id])
        return
    skip = str(needs_sponsorship or "").strip().lower().startswith("y")
    if app.cfg.skip_citizens_only != skip:
        app.cfg.skip_citizens_only = skip
        app.save_config()
    app.reapply_filters()


def after_import(app, sponsorship_before: str) -> None:
    """What loading profile.json changes besides the profile itself: the
    sponsorship answer drives the citizens-only filter (as a Profile save
    does), and a resume it names changes readiness."""
    now = app.store.profile_all().get("needs_sponsorship") or ""
    if now != (sponsorship_before or ""):
        sync_sponsorship(app, now)
    app.run_checks(slow=False)


def store_document(store, kind: str, path: str) -> str:
    """Copy a document into AJAP's folder and record it. Returns the copy.

    A new resume replaces the old one (one resume is uploaded everywhere);
    other kinds accumulate. Raises OSError when the file cannot be copied.
    The folder is the store's person's docs/ (Store.data_dir), so each
    person's documents stay theirs.
    """
    config.ensure_dirs()
    data_dir = getattr(store, "data_dir", "") or ""
    docs = os.path.join(data_dir, "docs") if data_dir else config.DOCS_DIR
    os.makedirs(docs, exist_ok=True)
    dest = os.path.join(docs, os.path.basename(path))
    if os.path.abspath(path) != os.path.abspath(dest):
        shutil.copy2(path, dest)
    if kind == "resume":
        for doc in store.docs():
            if doc["kind"] == "resume":
                store.remove_doc(doc["path"])
    store.add_doc(kind, os.path.basename(path), dest)
    return dest


class ProfileScreen(Screen):
    name = "profile"
    title = "Profile"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.rowconfigure(1, weight=1)
        self.vars = {}
        self.saved = {}
        actions = self.header("Every application is filled from this. "
                              "Changes apply to the next application.")
        ttk.Button(actions, text="Import from profile.json…",
                   command=self.import_file).pack(side="right")

        scroll = w.ScrollFrame(self, app.theme)
        scroll.grid(row=1, column=0, sticky="nsew")
        body = scroll.body
        body.columnconfigure(0, weight=3, uniform="cols")
        body.columnconfigure(1, weight=2, uniform="cols")
        self.fields_col = w.frame(body)
        self.fields_col.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        self.fields_col.columnconfigure(0, weight=1)
        right = w.frame(body)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        self._build_documents(right).grid(row=0, column=0, sticky="we")
        self._build_context(right).grid(row=1, column=0, sticky="we",
                                        pady=(12, 0))
        self._build_fields()

        self.savebar = w.SaveBar(self, self.save, self.revert)
        self.savebar.grid(row=2, column=0, sticky="we")

    # ---------------------------------------------------------------- fields

    def _build_fields(self):
        """(Re)build every group from the database, keeping unsaved edits."""
        pending = self.edits() if self.vars else {}
        for child in self.fields_col.winfo_children():
            child.destroy()
        self.saved = self.app.store.profile_all()
        self.vars = {}
        groups = list(PROFILE_GROUPS)
        custom = sorted(k for k in self.saved if k not in STANDARD_KEYS)
        groups.append(("Other fields", [(k, humanize(k)) for k in custom]))
        # One label column width for every card, so the fields line up down
        # the page; the fields take the rest (the card's body gives column 0
        # all the slack by default, which left the fields half the width).
        font = self.app.theme.fonts.get("body")
        label_width = max((font.measure(text) for _t, fields in groups
                           for _k, text in fields), default=120) + 16 \
            if font is not None else 180
        for i, (title, fields) in enumerate(groups):
            card = w.Card(self.fields_col, title, GROUP_NOTES.get(title, ""))
            card.grid(row=i, column=0, sticky="we", pady=(0 if i == 0 else 12,
                                                         0))
            body = card.body
            body.columnconfigure(0, weight=0, minsize=min(label_width, 260))
            body.columnconfigure(1, weight=1)
            for row, (key, text) in enumerate(fields):
                w.label(body, text).grid(row=row, column=0, sticky="w",
                                         padx=(0, 12), pady=2)
                var = tk.StringVar(value=pending.get(key,
                                                     self.saved.get(key, "")))
                var.trace_add("write", lambda *_: self._changed())
                if key in ANSWER_CHOICES:
                    entry = ttk.Combobox(body, textvariable=var, width=12,
                                         values=ANSWER_CHOICES[key])
                else:
                    entry = ttk.Entry(body, textvariable=var, width=12)
                entry.grid(row=row, column=1, sticky="we", pady=2)
                entry.bind("<Return>", lambda _e: self.save())
                if key not in STANDARD_KEYS:
                    w.link(body, "Remove",
                           lambda k=key: self.remove_field(k)).grid(
                        row=row, column=2, padx=(8, 0))
                self.vars[key] = var
            if title == "Other fields":
                self._build_add_row(body, len(fields))

    def _build_add_row(self, body, row):
        add = w.frame(body)
        add.grid(row=row, column=0, columnspan=3, sticky="we", pady=(8, 0))
        add.columnconfigure(1, weight=1)
        add.columnconfigure(3, weight=2)
        self.new_key, self.new_value = tk.StringVar(), tk.StringVar()
        w.label(add, "Name").grid(row=0, column=0, sticky="w")
        ttk.Entry(add, textvariable=self.new_key, width=14).grid(
            row=0, column=1, sticky="we", padx=(6, 10))
        w.label(add, "Value").grid(row=0, column=2, sticky="w")
        ttk.Entry(add, textvariable=self.new_value).grid(
            row=0, column=3, sticky="we", padx=(6, 8))
        ttk.Button(add, text="Add field", command=self.add_field).grid(
            row=0, column=4)

    def edits(self) -> dict:
        """{key: value} for fields that differ from the database."""
        return {k: v.get().strip() for k, v in self.vars.items()
                if v.get().strip() != (self.saved.get(k) or "")}

    def unsaved(self) -> str:
        return "your profile" if self.edits() else ""

    def _changed(self):
        if not hasattr(self, "savebar"):
            return
        n = len(self.edits())
        self.savebar.say("%d unsaved change%s" % (n, "" if n == 1 else "s")
                         if n else "", "Warn")

    def save(self):
        edits = self.edits()
        if not edits:
            self.savebar.say("Nothing to save.")
            return
        self.app.store.profile_set_many(edits)
        self.saved = self.app.store.profile_all()
        self.savebar.say("Saved %d field%s." % (
            len(edits), "" if len(edits) == 1 else "s"), "Good")
        if "needs_sponsorship" in edits:
            sync_sponsorship(self.app, edits["needs_sponsorship"])
        self.app.run_checks(slow=False)

    def revert(self):
        self.saved = self.app.store.profile_all()
        for key, var in self.vars.items():
            var.set(self.saved.get(key, ""))
        self.savebar.say("Reverted to what is saved.")

    def add_field(self):
        key = self.new_key.get().strip().lower().replace(" ", "_")
        if not key:
            self.savebar.say("Give the new field a name.", "Warn")
            return
        if key in self.vars:
            self.savebar.say("%s is already a field." % humanize(key), "Warn")
            return
        self.app.store.profile_set(key, self.new_value.get().strip())
        self._build_fields()
        self.savebar.say("Added %s." % humanize(key), "Good")

    def remove_field(self, key: str):
        if not messagebox.askyesno(
                "Remove field", "Remove %s? Forms that ask for it will be left "
                "for you." % humanize(key), parent=self):
            return
        self.app.store.profile_delete(key)
        self.vars.pop(key, None)
        self._build_fields()
        self.savebar.say("Removed %s." % humanize(key))

    def import_file(self):
        from ... import profile_file
        asset_dir = getattr(self.app.cfg, "asset_dir", "") or None
        path = profile_file.default_path(asset_dir)
        if not messagebox.askyesno(
                "Import profile", "Load %s into your profile?\n\nEvery field "
                "in the file overwrites the one here. Fields that are only "
                "here are kept." % path, parent=self):
            return
        before = self.app.store.profile_all().get("needs_sponsorship") or ""
        try:
            result = profile_file.apply_to_store(self.app.store,
                                                 asset_dir=asset_dir)
        except (OSError, ValueError) as e:
            self.savebar.say("Could not import: %s" % e, "Bad")
            return
        after_import(self.app, before)
        self.vars = {}
        self._build_fields()
        self.refresh_documents()
        note = "Imported %d fields." % result["count"]
        if result["warnings"]:
            note += " Missing: " + ", ".join(result["warnings"][:4])
        self.savebar.say(note, "Warn" if result["warnings"] else "Good")

    # ------------------------------------------------------------- documents

    def _build_documents(self, parent):
        card = w.Card(parent, "Documents",
                      "Your resume is uploaded to every application and is "
                      "what Claude answers questions from.")
        body = card.body
        self.docs = w.Table(body, [("kind", "Type", 110, False),
                                   ("name", "Name", 120, True)],
                            self.app.theme, height=4)
        self.docs.grid(row=0, column=0, sticky="we")
        buttons = w.frame(body)
        buttons.grid(row=1, column=0, sticky="w", pady=(8, 0))
        upload = ttk.Menubutton(buttons, text="Upload…")
        menu = tk.Menu(upload, tearoff=False)
        for kind, text in DOC_KINDS:
            menu.add_command(label=text, command=lambda k=kind: self.upload(k))
        upload["menu"] = menu
        upload.pack(side="left")
        ttk.Button(buttons, text="Remove", command=self.remove_doc).pack(
            side="left", padx=(8, 0))

        w.label(body, "Resume source (LaTeX, optional)", "Bold").grid(
            row=2, column=0, sticky="w", pady=(14, 0))
        w.wrap(w.label(body, "Keeps headings and dates intact, so the local "
                       "AI answers from a better copy of your resume.",
                       "Muted"), body).grid(row=3, column=0, sticky="we")
        self.tex_label = w.wrap(w.label(body, ""), body)
        self.tex_label.grid(row=4, column=0, sticky="we", pady=(4, 0))
        row = w.frame(body)
        row.grid(row=5, column=0, sticky="w", pady=(4, 0))
        ttk.Button(row, text="Choose…", command=self.choose_tex).pack(
            side="left")
        ttk.Button(row, text="Clear", command=lambda: self.set_tex("")).pack(
            side="left", padx=(8, 0))
        self.refresh_documents()
        return card

    def refresh_documents(self):
        self.docs.replace([(d["path"], (DOC_LABELS.get(d["kind"], d["kind"]),
                                        d["label"]), ())
                           for d in self.app.store.docs()])
        path = self.app.cfg.resume_source_path
        self.tex_label.configure(text=os.path.basename(path) if path
                                 else "None chosen")

    def upload(self, kind: str, path: str = None):
        path = path or filedialog.askopenfilename(
            parent=self, title="Choose your %s" % DOC_LABELS[kind].lower())
        if not path:
            return
        store = self.app.store
        existing = [d for d in store.docs() if d["kind"] == kind]
        if kind == "resume" and existing and not messagebox.askyesno(
                "Replace resume", "Replace %s with %s?" % (
                    existing[0]["label"], os.path.basename(path)),
                parent=self):
            return
        try:
            store_document(store, kind, path)
        except OSError as e:
            self.savebar.say("Upload failed: %s" % e, "Bad")
            return
        self.refresh_documents()
        self.savebar.say("Uploaded %s." % os.path.basename(path), "Good")
        self.app.run_checks(slow=False)

    def remove_doc(self):
        paths = self.docs.selected()
        if not paths:
            self.savebar.say("Select a document to remove.", "Warn")
            return
        for path in paths:
            self.app.store.remove_doc(path)
        self.refresh_documents()
        self.app.run_checks(slow=False)

    def choose_tex(self):
        path = filedialog.askopenfilename(
            parent=self, title="Choose your resume's .tex file",
            filetypes=[("LaTeX", "*.tex"), ("All files", "*")])
        if path:
            self.set_tex(path)

    def set_tex(self, path: str):
        self.app.cfg.resume_source_path = path
        self.app.save_config()
        self.refresh_documents()

    # --------------------------------------------------------- extra context

    def _build_context(self, parent):
        card = w.Card(parent, "Extra context",
                      "Paragraphs you have written before — saved answers "
                      "from other applications. Claude reuses and adapts "
                      "them (answers stay flagged for review). Never "
                      "uploaded to a form. PDF, .txt, .md or .docx.")
        body = card.body
        self.context = w.Table(body, [("name", "Name", 120, True),
                                      ("pages", "Pages", 50, False),
                                      ("words", "Words", 60, False)],
                               self.app.theme, height=3)
        self.context.grid(row=0, column=0, sticky="we")
        self.context_note = w.wrap(w.label(body, "", "Muted"), body)
        self.context_note.grid(row=1, column=0, sticky="we", pady=(4, 0))
        buttons = w.frame(body)
        buttons.grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Button(buttons, text="Add…", command=self.add_context).pack(
            side="left")
        ttk.Button(buttons, text="Remove",
                   command=self.remove_context).pack(side="left", padx=(8, 0))
        self.refresh_context()
        return card

    def refresh_context(self):
        from ... import knowledge
        try:
            docs = knowledge.documents(self.app.store)
        except Exception as e:          # never break the screen over it
            self.context.replace([])
            self.context_note.configure(text="Could not read: %s" % e)
            return
        self.context.replace([
            (str(d["id"]), ((("⚠ " if d["warning"] else "") + d["label"]),
                            d["pages"] or "–", d["words"]),
             ("flag",) if d["warning"] else ())
            for d in docs])
        warnings = ["%s: %s" % (d["label"], d["warning"])
                    for d in docs if d["warning"]]
        words = sum(int(d["words"] or 0) for d in docs)
        text = ("%d document%s, about %s words." % (
            len(docs), "" if len(docs) == 1 else "s", format(words, ","))
            if docs else "None yet.")
        if warnings:
            text += "  " + "  ".join(warnings)
        self.context_note.configure(text=text)

    def add_context(self, path: str = None):
        """Add saved writing. A file picked here is read (a long PDF takes
        seconds) off the Tk thread; a path passed in is added at once."""
        from ... import knowledge
        chosen = path or filedialog.askopenfilename(
            parent=self, title="Choose saved writing (PDF, text or Word)",
            filetypes=[("Documents", "*.pdf *.txt *.md *.docx"),
                       ("All files", "*")])
        if not chosen:
            return None
        if path is None and self.app.services:
            cfg, factory = self.app.cfg, self.app.store_factory
            person = self.app.person_id

            def work():
                store = factory()
                try:
                    return knowledge.add(cfg, store, chosen)
                finally:
                    store.close()

            def done(doc, error):
                if self.app.person_id != person:
                    return
                if error is not None:
                    self.savebar.say("Could not add: %s" % error, "Bad")
                    return
                self._context_added(doc)

            self.savebar.say("Reading %s…" % os.path.basename(chosen))
            self.app.run_bg(work, done)
            return None
        try:
            doc = knowledge.add(self.app.cfg, self.app.store, chosen)
        except (OSError, ValueError) as e:
            self.savebar.say("Could not add: %s" % e, "Bad")
            return None
        return self._context_added(doc)

    def _context_added(self, doc):
        self.refresh_context()
        if doc["warning"]:
            self.savebar.say("Added %s, but %s" % (doc["label"],
                                                   doc["warning"]), "Warn")
        else:
            self.savebar.say("Added %s (%s%d words)." % (
                doc["label"], "%d pages, " % doc["pages"] if doc["pages"]
                else "", doc["words"]), "Good")
        self.app.run_checks(slow=False)
        return doc

    def remove_context(self):
        from ... import knowledge
        ids = self.context.selected()
        if not ids:
            self.savebar.say("Select a context document to remove.", "Warn")
            return
        for doc_id in ids:
            knowledge.remove(self.app.cfg, self.app.store, doc_id)
        self.refresh_context()
        self.savebar.say("Removed.")
        self.app.run_checks(slow=False)

    def refresh(self):
        self.reload_fields()
        self.refresh_documents()
        self.refresh_context()

    def reload_fields(self):
        """Show what is saved now — the setup wizard and imports write the
        profile too — keeping any field edited here and not saved yet."""
        fresh = self.app.store.profile_all()
        custom = {k for k in fresh if k not in STANDARD_KEYS}
        if custom != {k for k in self.vars if k not in STANDARD_KEYS}:
            self._build_fields()        # fields came or went: redraw
            return
        pending = self.edits()
        self.saved = fresh
        for key, var in self.vars.items():
            if key not in pending and var.get() != (fresh.get(key) or ""):
                var.set(fresh.get(key) or "")

    def on_person_changed(self):
        self.vars = {}              # drop the previous person's edits
        self._build_fields()
        self.refresh_context()      # their saved writing, not the last one's
        self.savebar.say("")
