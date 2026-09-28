"""Colours, fonts and ttk styles, for light and dark mode.

The GUI runs on ttk's `clam` theme with its own palette rather than on `aqua`.
Aqua draws native buttons that cannot be coloured, so a primary action looks
like every other button; and any colour hard-coded beside it (a grey hint, a
green "saved") is wrong in one of the two appearances. One palette per
appearance, applied to every style, keeps the window coherent in both.

Dark mode is read from Tk itself on macOS — `systemWindowBackgroundColor`
resolves to the current appearance's colour in Tk 9 — with `defaults read`
as the fallback, and light everywhere else.

Named styles (use these rather than ad-hoc colours):
  surfaces   "" (page), "Card." (inside a Panel.TFrame card), "Side."
             (sidebar) — prefix the label / check / radio / frame styles
  labels     TLabel, Muted.TLabel, H1.TLabel, H2.TLabel, Good.TLabel,
             Warn.TLabel, Bad.TLabel, Info.TLabel (status: always pair the
             colour with words, never colour alone)
  buttons    TButton, Primary.TButton, Big.Primary.TButton, Danger.TButton,
             Link.TButton / Card.Link.TButton, Nav.TButton, NavActive.TButton
"""
from __future__ import annotations

import subprocess
import sys
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk

LIGHT = {
    "bg": "#f4f5f7", "surface": "#ffffff", "surface_alt": "#eceef2",
    "border": "#d6d9df", "text": "#1c1f24", "muted": "#626a75",
    "accent": "#2563eb", "accent_hover": "#1d4ed8", "accent_fg": "#ffffff",
    "danger": "#c62828", "danger_hover": "#a61f1f", "danger_fg": "#ffffff",
    "good": "#1a7f37", "warn": "#9a6200", "bad": "#c62828", "info": "#2563eb",
    "side": "#e9ebef", "side_active": "#d9e2f3", "select": "#cfe0ff",
    "field": "#ffffff", "flag": "#fff4d6", "stripe": "#f7f8fa",
    "disabled": "#a4aab3", "disabled_bg": "#eef0f3", "thumb": "#c3c8d0",
}

DARK = {
    "bg": "#1d1e21", "surface": "#27292d", "surface_alt": "#33353a",
    "border": "#3e4147", "text": "#e7e9ec", "muted": "#9aa1ab",
    "accent": "#3b82f6", "accent_hover": "#5b96f7", "accent_fg": "#ffffff",
    "danger": "#d9443f", "danger_hover": "#e2605b", "danger_fg": "#ffffff",
    "good": "#4cc26a", "warn": "#e0a93a", "bad": "#f06a64", "info": "#6ea8ff",
    "side": "#17181a", "side_active": "#2c3444", "select": "#2d4e7e",
    "field": "#202226", "flag": "#3b3322", "stripe": "#24262a",
    "disabled": "#62676f", "disabled_bg": "#2a2c30", "thumb": "#4a4e55",
}

SURFACES = {"": "bg", "Card.": "surface", "Side.": "side"}

#: One colour per person (the dot beside their name), in household order;
#: readable on light and dark backgrounds alike.
PERSON_COLORS = ("#2563eb", "#d9480f", "#2f9e44", "#ae3ec9", "#0c8599",
                 "#e8590c")


def person_style(index: int, prefix: str = "") -> str:
    """The label style for person number `index`'s dot on `prefix`'s surface."""
    return "%sPerson%d.TLabel" % (prefix, index % len(PERSON_COLORS))


def is_dark(root=None) -> bool:
    """Whether the OS is in dark mode right now."""
    if sys.platform != "darwin":
        return False
    if root is not None:
        try:
            r, g, b = root.winfo_rgb("systemWindowBackgroundColor")
            return (0.299 * r + 0.587 * g + 0.114 * b) / 65535 < 0.5
        except tk.TclError:
            pass
    try:
        out = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                             capture_output=True, text=True, timeout=2)
        return out.stdout.strip().lower() == "dark"
    except (OSError, subprocess.SubprocessError):
        return False


class Theme:
    """The palette and fonts in use. `apply` installs the ttk styles."""

    def __init__(self, dark: bool = False):
        self.dark = dark
        self.c = dict(DARK if dark else LIGHT)
        self.fonts = {}

    def _make_fonts(self, root):
        base = tkfont.nametofont("TkDefaultFont", root=root).actual()
        family, size = base["family"], abs(int(base["size"])) or 10
        spec = {"body": (size, "normal"), "small": (size - 1, "normal"),
                "bold": (size, "bold"), "h2": (size + 3, "bold"),
                "h1": (size + 8, "bold"), "big": (size + 3, "bold"),
                "tile": (size + 12, "bold")}
        for name, (pts, weight) in spec.items():
            self.fonts[name] = tkfont.Font(root=root, family=family, size=pts,
                                           weight=weight)
        mono = tkfont.nametofont("TkFixedFont", root=root).actual()
        self.fonts["mono"] = tkfont.Font(root=root, family=mono["family"],
                                         size=size)

    def apply(self, root) -> "Theme":
        self._make_fonts(root)
        c, f = self.c, self.fonts
        style = ttk.Style(root)
        style.theme_use("clam")
        root.configure(background=c["bg"])

        style.configure(".", background=c["bg"], foreground=c["text"],
                        fieldbackground=c["field"], bordercolor=c["border"],
                        lightcolor=c["surface"], darkcolor=c["border"],
                        troughcolor=c["surface_alt"],
                        selectbackground=c["select"],
                        selectforeground=c["text"], insertcolor=c["text"],
                        focuscolor=c["accent"], font=f["body"],
                        arrowcolor=c["muted"])
        style.map(".", foreground=[("disabled", c["disabled"])])

        # ---- surfaces: frames, labels, check/radio per background
        for prefix, key in SURFACES.items():
            bg = c[key]
            style.configure(prefix + "TFrame", background=bg)
            style.configure(prefix + "TLabel", background=bg,
                            foreground=c["text"])
            for name, fg, font in (("Muted", c["muted"], f["small"]),
                                   ("H1", c["text"], f["h1"]),
                                   ("H2", c["text"], f["h2"]),
                                   ("Bold", c["text"], f["bold"]),
                                   ("Tile", c["text"], f["tile"]),
                                   ("Good", c["good"], f["bold"]),
                                   ("Warn", c["warn"], f["bold"]),
                                   ("Bad", c["bad"], f["bold"]),
                                   ("Info", c["info"], f["body"])):
                style.configure("%s%s.TLabel" % (prefix, name),
                                background=bg, foreground=fg, font=font)
            for i, colour in enumerate(PERSON_COLORS):
                style.configure(person_style(i, prefix), background=bg,
                                foreground=colour, font=f["bold"])
            for widget in ("TCheckbutton", "TRadiobutton"):
                style.configure(prefix + widget, background=bg,
                                foreground=c["text"],
                                indicatorbackground=c["field"],
                                indicatorforeground=c["accent_fg"],
                                upperbordercolor=c["border"],
                                lowerbordercolor=c["border"])
                style.map(prefix + widget,
                          background=[("active", bg)],
                          indicatorbackground=[("selected", c["accent"]),
                                               ("pressed", c["surface_alt"])])
            style.configure(prefix + "Link.TButton", background=bg,
                            foreground=c["accent"], borderwidth=0, width=0,
                            relief="flat", padding=(2, 1), anchor="w",
                            lightcolor=bg, darkcolor=bg, bordercolor=bg)
            style.map(prefix + "Link.TButton",
                      background=[("disabled", bg), ("active", bg)],
                      foreground=[("disabled", c["disabled"]),
                                  ("active", c["accent_hover"])])
        style.configure("Panel.TFrame", background=c["surface"],
                        borderwidth=1, relief="solid",
                        bordercolor=c["border"], lightcolor=c["border"],
                        darkcolor=c["border"])
        style.configure("Banner.TFrame", background=c["flag"])
        style.configure("Banner.TLabel", background=c["flag"],
                        foreground=c["text"], font=f["body"])

        # ---- buttons
        style.configure("TButton", background=c["surface_alt"],
                        foreground=c["text"], bordercolor=c["border"],
                        lightcolor=c["surface_alt"], darkcolor=c["surface_alt"],
                        padding=(10, 4), relief="flat", focusthickness=0,
                        width=-8)       # clam's default minimum is 11 chars
        # Disabled buttons must look disabled. With the enabled fill and only
        # slightly dimmer text they read as buttons that ignore clicks.
        style.map("TButton",
                  background=[("disabled", c["disabled_bg"]),
                              ("pressed", c["border"]),
                              ("active", c["border"])],
                  foreground=[("disabled", c["disabled"])],
                  lightcolor=[("disabled", c["disabled_bg"]),
                              ("active", c["border"])],
                  darkcolor=[("disabled", c["disabled_bg"]),
                             ("active", c["border"])],
                  bordercolor=[("disabled", c["disabled_bg"])])
        for name, bg, hover, fg in (
                ("Primary", c["accent"], c["accent_hover"], c["accent_fg"]),
                ("Danger", c["danger"], c["danger_hover"], c["danger_fg"])):
            style.configure(name + ".TButton", background=bg, foreground=fg,
                            bordercolor=bg, lightcolor=bg, darkcolor=bg,
                            font=f["bold"])
            style.map(name + ".TButton",
                      background=[("disabled", c["disabled_bg"]),
                                  ("pressed", hover), ("active", hover)],
                      foreground=[("disabled", c["disabled"])],
                      lightcolor=[("disabled", c["disabled_bg"]),
                                  ("active", hover)],
                      darkcolor=[("disabled", c["disabled_bg"]),
                                 ("active", hover)],
                      bordercolor=[("disabled", c["disabled_bg"]),
                                   ("active", hover)])
        style.configure("Big.Primary.TButton", font=f["big"], padding=(22, 10))
        style.configure("Big.TButton", font=f["big"], padding=(18, 10))

        # ---- sidebar navigation
        style.configure("Nav.TButton", background=c["side"],
                        foreground=c["text"], anchor="w", padding=(14, 7),
                        borderwidth=0, relief="flat", lightcolor=c["side"],
                        darkcolor=c["side"], bordercolor=c["side"],
                        font=f["body"])
        style.map("Nav.TButton",
                  background=[("active", c["surface_alt"])],
                  lightcolor=[("active", c["surface_alt"])],
                  darkcolor=[("active", c["surface_alt"])])
        style.configure("NavActive.TButton", background=c["side_active"],
                        foreground=c["text"], anchor="w", padding=(14, 7),
                        borderwidth=0, relief="flat",
                        lightcolor=c["side_active"],
                        darkcolor=c["side_active"],
                        bordercolor=c["side_active"], font=f["bold"])
        style.map("NavActive.TButton",
                  background=[("active", c["side_active"])])

        # ---- inputs
        for widget in ("TEntry", "TCombobox", "TSpinbox"):
            style.configure(widget, fieldbackground=c["field"],
                            foreground=c["text"], bordercolor=c["border"],
                            lightcolor=c["field"], darkcolor=c["field"],
                            background=c["surface_alt"], padding=(6, 3),
                            arrowcolor=c["muted"], insertcolor=c["text"])
            style.map(widget,
                      bordercolor=[("focus", c["accent"])],
                      lightcolor=[("focus", c["accent"])],
                      fieldbackground=[("readonly", c["field"]),
                                       ("disabled", c["surface_alt"])],
                      foreground=[("disabled", c["disabled"])])
        style.configure("Search.TEntry", padding=(8, 4))
        root.option_add("*TCombobox*Listbox.background", c["field"])
        root.option_add("*TCombobox*Listbox.foreground", c["text"])
        root.option_add("*TCombobox*Listbox.selectBackground", c["select"])
        root.option_add("*TCombobox*Listbox.selectForeground", c["text"])
        root.option_add("*TCombobox*Listbox.font", f["body"])

        # ---- tables
        rowheight = f["body"].metrics("linespace") + 10
        style.configure("Treeview", background=c["field"],
                        fieldbackground=c["field"], foreground=c["text"],
                        bordercolor=c["border"], lightcolor=c["border"],
                        darkcolor=c["border"], rowheight=rowheight,
                        font=f["body"])
        style.map("Treeview", background=[("selected", c["select"])],
                  foreground=[("selected", c["text"])])
        style.configure("Treeview.Heading", background=c["surface_alt"],
                        foreground=c["muted"], relief="flat",
                        bordercolor=c["border"], lightcolor=c["surface_alt"],
                        darkcolor=c["surface_alt"], font=f["small"],
                        padding=(6, 4))
        style.map("Treeview.Heading",
                  background=[("active", c["border"])])

        # ---- the rest
        # Slim scrollbars without arrow buttons, like the rest of macOS: the
        # clam default (a bevelled thumb between two arrow boxes) looked like
        # a 1990s window inside a modern one.
        for orient, sticky in (("Vertical", "ns"), ("Horizontal", "we")):
            style.layout("%s.TScrollbar" % orient, [
                ("%s.Scrollbar.trough" % orient, {"sticky": sticky, "children": [
                    ("%s.Scrollbar.thumb" % orient,
                     {"expand": "1", "sticky": "nswe"})]})])
        style.configure("TScrollbar", background=c["thumb"],
                        troughcolor=c["bg"], bordercolor=c["bg"],
                        lightcolor=c["thumb"], darkcolor=c["thumb"],
                        arrowcolor=c["muted"], gripcount=0, arrowsize=10)
        style.map("TScrollbar", background=[("active", c["muted"]),
                                            ("pressed", c["muted"])],
                  lightcolor=[("active", c["muted"])],
                  darkcolor=[("active", c["muted"])])
        style.configure("TSeparator", background=c["border"])
        style.configure("Horizontal.TProgressbar", background=c["accent"],
                        troughcolor=c["surface_alt"], bordercolor=c["border"],
                        lightcolor=c["accent"], darkcolor=c["accent"],
                        thickness=6)
        style.configure("TNotebook", background=c["bg"], borderwidth=0,
                        tabmargins=(0, 4, 0, 0))
        style.configure("TNotebook.Tab", background=c["surface_alt"],
                        foreground=c["muted"], padding=(14, 5),
                        bordercolor=c["border"], lightcolor=c["surface_alt"])
        style.map("TNotebook.Tab",
                  background=[("selected", c["surface"])],
                  foreground=[("selected", c["text"])],
                  lightcolor=[("selected", c["surface"])])
        style.configure("TPanedwindow", background=c["bg"])
        style.configure("Sash", sashthickness=6, gripcount=0,
                        background=c["bg"], lightcolor=c["bg"],
                        bordercolor=c["bg"])
        style.configure("TMenubutton", background=c["surface_alt"],
                        foreground=c["text"], padding=(10, 4),
                        bordercolor=c["border"], lightcolor=c["surface_alt"],
                        darkcolor=c["surface_alt"], arrowcolor=c["muted"])
        style.map("TMenubutton", background=[("active", c["border"])])
        return self

    # ------------------------------------------------------------ plain tk

    def text_options(self) -> dict:
        """Colours and font for a plain tk.Text so it matches the fields."""
        c = self.c
        return dict(background=c["field"], foreground=c["text"],
                    insertbackground=c["text"],
                    selectbackground=c["select"], selectforeground=c["text"],
                    highlightthickness=1, highlightbackground=c["border"],
                    highlightcolor=c["accent"], relief="flat", borderwidth=0,
                    padx=8, pady=6, font=self.fonts.get("body"))


def install(root) -> Theme:
    """Detect the appearance, apply the matching theme, return it."""
    return Theme(dark=is_dark(root)).apply(root)
