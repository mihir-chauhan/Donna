"""The screens behind the sidebar, and the base class they share.

A screen is a frame the App shows one at a time. It gets `refresh()` when it
is shown, `tick()` every couple of seconds while it stays in front (cheap
updates only), `on_event()` for every controller event, and reports edits
that are not saved yet through `unsaved()` so closing the window can ask.

Screens read `app.store` and `app.cfg` when they draw, never at build time:
both belong to the selected person, and `on_person_changed()` is the cue to
forget what was shown for the previous one.
"""
from __future__ import annotations

from tkinter import ttk

from .. import widgets as w


class Screen(ttk.Frame):
    name = ""
    title = ""
    #: Shows one person's data; with several people the title names them.
    per_person = True

    def __init__(self, parent, app):
        super().__init__(parent, style="TFrame", padding=(24, 16, 24, 14))
        self.app = app
        self.columnconfigure(0, weight=1)

    def header(self, subtitle: str = "", row: int = 0):
        """Title row. Returns the frame on its right for screen actions."""
        bar = w.frame(self)
        bar.grid(row=row, column=0, sticky="we", pady=(0, 12))
        bar.columnconfigure(0, weight=1)
        self.title_label = w.label(bar, self.title, "H1")
        self.title_label.grid(row=0, column=0, sticky="w")
        self.retitle()
        if subtitle:
            w.wrap(w.label(bar, subtitle, "Muted"), bar, pad=320).grid(
                row=1, column=0, sticky="we", pady=(2, 0))
        actions = w.frame(bar)
        actions.grid(row=0, column=1, rowspan=2, sticky="e")
        return actions

    def retitle(self):
        """'Profile' — or 'Profile · Alex' when several people share AJAP."""
        label = getattr(self, "title_label", None)
        if label is None:
            return
        app = self.app
        whose = app.run.name if self.per_person and app.multi else ""
        label.configure(text="%s · %s" % (self.title, whose) if whose
                        else self.title)

    # -- hooks the App calls

    def refresh(self):
        pass

    def on_show(self):
        self.refresh()

    def tick(self):
        pass

    def on_event(self, event: dict):
        pass

    def on_person_changed(self):
        """Another person was selected: drop anything shown or edited for
        the previous one. The App re-shows the screen in front afterwards."""

    def on_people_changed(self):
        """Someone was added or removed (per-person layouts rebuild here)."""

    def unsaved(self) -> str:
        """What is edited and not saved ('' when nothing), for the close prompt."""
        return ""


def all_screens():
    """[(name, label, class)] in sidebar order. Imported lazily (needs Tk)."""
    from .answers import AnswersScreen
    from .applied import AppliedScreen
    from .find import FindScreen
    from .home import HomeScreen
    from .profile import ProfileScreen
    from .queue import QueueScreen
    from .review import ReviewScreen
    from .settings import SettingsScreen
    return [(cls.name, cls.title, cls) for cls in (
        HomeScreen, FindScreen, QueueScreen, ReviewScreen, AppliedScreen,
        ProfileScreen, AnswersScreen, SettingsScreen)]
