"""Adding, setting up and removing the people AJAP applies for.

Adding someone is four steps, in this order, because each needs the one
before: a name (Household.add makes their folder, bridge port and browser
name), their own browser (a renamed Chromium copy — people.make_browser_app,
slow, so on a worker with a progress bar), putting that browser on their own
macOS desktop (only the person at the Mac can do that, so it is explained,
with who owns which browser), and finally the setup wizard for their profile,
resume, answers, Gmail and review password.

`BrowserSetup` is the same window reached later from Settings → People, for
anyone whose browser still needs making or placing.
"""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import messagebox, ttk

from .. import people
from . import theme as theme_mod
from . import widgets as w

PROMPTS_NOTE = (
    "The first time AJAP opens it, macOS asks twice, once only: allow AJAP to "
    "control the new browser (Automation — press OK), and let it use the "
    "keychain item \"Chromium Safe Storage\" (type your Mac password, then "
    "Always Allow). That keychain item is how the browser keeps its logins.")
DESKTOP_STEPS = (
    "Open Mission Control (F3 or swipe up with three fingers) and press + "
    "at the top right until there is one desktop per person.",
    "Open each browser once (the buttons below), on the desktop it should "
    "live on.",
    "Right-click that browser's icon in the Dock → Options → Assign To → "
    "\"Desktop on Display N\" (the desktop you are on). From then on its "
    "windows always open there.")


def add_person(app) -> object | None:
    """Ask for a name, add the person, then walk through their browser and
    desktop. Returns the new Person, or None if cancelled."""
    name = w.ask_text(app.root, "Add a person",
                      "Their name. AJAP keeps everything about them — "
                      "profile, resume, answers, accounts, applications, "
                      "email — separate from everyone else's.",
                      theme=app.theme, ok_text="Add")
    if not name:
        return None
    try:
        person = app.load_household().add(name)
    except (OSError, ValueError) as e:
        messagebox.showerror("Could not add them", str(e), parent=app.root)
        return None
    app.reload_people()
    app.log("Added %s. Next: their own browser, then their setup." % name)
    BrowserSetup(app, person.id)
    return person


def remove_person(app, person_id: str) -> bool:
    """Ask, then take someone out. Person 1 cannot be removed."""
    run = app.runs.get(person_id)
    if run is None or run.person.is_primary:
        return False
    answer = confirm_remove(app, run.name)
    if answer is None:
        return False
    if app.running_for(person_id):
        app.stop([person_id])
    app.load_household().remove(person_id, delete_data=answer)
    app.reload_people()
    app.log("Removed %s%s." % (run.name, " and their data" if answer
                               else " (their data is kept)"))
    return True


def confirm_remove(app, name: str):
    """None when cancelled, else whether to delete their data too."""
    result = {"value": None}
    win = tk.Toplevel(app.root)
    win.title("Remove %s" % name)
    win.transient(app.root)
    win.resizable(False, False)
    win.configure(background=app.theme.c["bg"])
    body = ttk.Frame(win, padding=16)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="Stop applying for %s and take them out of AJAP?"
              % name, wraplength=380, justify="left").grid(
        row=0, column=0, sticky="w")
    delete = tk.BooleanVar(value=False)
    ttk.Checkbutton(body, text="Also delete their data (profile, resume, "
                               "answers, accounts, applications)",
                    variable=delete).grid(row=1, column=0, sticky="w",
                                          pady=(10, 0))
    ttk.Label(body, text="Unticked, their folder stays where it is.",
              style="Muted.TLabel").grid(row=2, column=0, sticky="w")

    def done(value):
        result["value"] = value
        win.destroy()

    buttons = ttk.Frame(body)
    buttons.grid(row=3, column=0, sticky="e", pady=(14, 0))
    ttk.Button(buttons, text="Cancel", command=lambda: done(None)).pack(
        side="left")
    ttk.Button(buttons, text="Remove", style="Danger.TButton",
               command=lambda: done(bool(delete.get()))).pack(
        side="left", padx=(8, 0))
    win.bind("<Escape>", lambda _e: done(None))
    win.protocol("WM_DELETE_WINDOW", lambda: done(None))
    win.wait_visibility()
    win.grab_set()
    app.root.wait_window(win)
    return result["value"]


def browser_ready(person) -> bool:
    """Whether this person's browser app exists (Chromium itself counts)."""
    if person.browser_app == people.DEFAULT_BROWSER:
        return os.path.isdir(people.CHROMIUM_APP)
    return os.path.isdir(people.browser_copy_path(person.browser_app))


class BrowserSetup(tk.Toplevel):
    """One person's browser: make the copy, then pin it to their desktop,
    then (for someone new) their setup wizard."""

    def __init__(self, app, person_id: str):
        super().__init__(app.root)
        self.app, self.person_id = app, person_id
        person = app.runs[person_id].person
        self.title("%s's browser" % person.name)
        self.transient(app.root)
        self.configure(background=app.theme.c["bg"])
        self.minsize(520, 0)
        self.busy = False
        body = ttk.Frame(self, padding=18)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        self.body = body

        ttk.Label(body, text="Set up %s's browser" % person.name,
                  style="H2.TLabel").grid(row=0, column=0, sticky="w")
        self._para("Each person applies from their own browser, so their "
                   "logins stay theirs and each browser can live on its own "
                   "desktop. %s's is \"%s\", a copy of Chromium AJAP makes "
                   "in the Applications folder of your home folder."
                   % (person.name, person.browser_app), 1)

        # --- step 1: make the copy
        ttk.Label(body, text="1.  Create the browser",
                  style="Bold.TLabel").grid(row=2, column=0, sticky="w",
                                            pady=(14, 4))
        make = ttk.Frame(body)
        make.grid(row=3, column=0, sticky="we")
        make.columnconfigure(1, weight=1)
        self.make_btn = ttk.Button(make, text="Create their browser",
                                   style="Primary.TButton",
                                   command=self.make_browser)
        self.make_btn.grid(row=0, column=0, sticky="w")
        self.progress = ttk.Progressbar(make, mode="indeterminate", length=160)
        self.progress.grid(row=0, column=1, sticky="w", padx=(12, 0))
        self.progress.grid_remove()
        self.status = w.wrap(ttk.Label(make, text="", style="Muted.TLabel"),
                             make)
        self.status.grid(row=1, column=0, columnspan=2, sticky="we",
                         pady=(6, 0))
        self._para(PROMPTS_NOTE, 4, "Muted.TLabel")

        # --- step 2: desktops
        ttk.Label(body, text="2.  Give each browser its own desktop",
                  style="Bold.TLabel").grid(row=5, column=0, sticky="w",
                                            pady=(14, 4))
        for i, text in enumerate(DESKTOP_STEPS):
            self._para("%s  %s" % ("abc"[i] + ".", text), 6 + i)
        who = ttk.Frame(body)
        who.grid(row=9, column=0, sticky="we", pady=(8, 0))
        for i, run in enumerate(app.runs.values()):
            ttk.Label(who, text="●", style=theme_mod.person_style(i)).grid(
                row=i, column=0, sticky="w")
            ttk.Label(who, text="%s — %s" % (run.name, run.person.browser_app)
                      ).grid(row=i, column=1, sticky="w", padx=(6, 12))
            ttk.Button(who, text="Open it",
                       command=lambda pid=run.id: self.open_browser(pid)).grid(
                row=i, column=2, sticky="w", pady=1)

        # --- step 3: their details
        ttk.Label(body, text="3.  %s's details" % person.name,
                  style="Bold.TLabel").grid(row=10, column=0, sticky="w",
                                            pady=(14, 4))
        self._para("Profile, resume, default answers, Gmail and a review-page "
                   "password — the setup wizard asks for each in turn.", 11)
        buttons = ttk.Frame(body)
        buttons.grid(row=12, column=0, sticky="e", pady=(16, 0))
        ttk.Button(buttons, text="Later", command=self.destroy).pack(
            side="left")
        ttk.Button(buttons, text="Set up %s now" % person.name,
                   style="Primary.TButton",
                   command=self.run_setup).pack(side="left", padx=(8, 0))
        self.bind("<Escape>", lambda _e: self.destroy())
        self._show_state()

    def _para(self, text: str, row: int, style: str = "TLabel"):
        w.wrap(ttk.Label(self.body, text=text, style=style,
                         justify="left"), self.body).grid(
            row=row, column=0, sticky="we", pady=(2, 0))

    @property
    def person(self):
        return self.app.runs[self.person_id].person

    def _show_state(self):
        if browser_ready(self.person):
            self.status.configure(text="✓ %s is ready." % self.person
                                  .browser_app, style="Good.TLabel")
            self.make_btn.configure(text="Make it again")
        else:
            self.status.configure(text="Not made yet.", style="Muted.TLabel")

    def make_browser(self):
        if self.busy:
            return
        person = self.person
        replace = browser_ready(person) and not person.is_primary
        if person.browser_app == people.DEFAULT_BROWSER:
            self.status.configure(text="%s uses Chromium itself — nothing to "
                                  "make." % person.name, style="Good.TLabel")
            return
        self.busy = True
        self.make_btn.configure(state="disabled")
        self.progress.grid()
        self.progress.start(12)
        self.status.configure(text="Copying Chromium and signing the copy… "
                                   "about a minute.", style="Muted.TLabel")
        name, slug = person.browser_app, person.id

        def work():
            return people.make_browser_app(name, slug=slug, replace=replace)

        self.app.run_bg(work, self._made)

    def _made(self, path, error):
        self.busy = False
        if not self.winfo_exists():
            return
        self.progress.stop()
        self.progress.grid_remove()
        self.make_btn.configure(state="normal")
        if error is not None:
            self.status.configure(text="Could not make it: %s" % error,
                                  style="Bad.TLabel")
            return
        self.status.configure(text="✓ Made %s. Now give it its own desktop "
                                   "(step 2)." % os.path.basename(path or ""),
                              style="Good.TLabel")
        self.make_btn.configure(text="Make it again")
        self.app.log("Made %s's browser." % self.person.name, self.person_id)
        self.app.run_checks()

    def open_browser(self, person_id: str):
        run = self.app.runs[person_id]
        cfg = run.cfg

        def work():
            from .. import browser
            if not browser.open_url("about:blank", settle_secs=0, cfg=cfg):
                raise RuntimeError("%s did not open — is it made yet?"
                                   % cfg.browser_app)

        def done(_result, error):
            if error is not None and self.winfo_exists():
                self.status.configure(text=str(error), style="Bad.TLabel")

        self.app.run_bg(work, done)

    def run_setup(self):
        pid = self.person_id
        self.destroy()
        self.app.run_setup(pid)
