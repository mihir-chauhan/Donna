"""Reusable widgets: scrolling panels, cards, tables, forms, dialogs.

Every screen is assembled from these so the window looks like one app. The
surface helpers (`surface_prefix`) pick the style variant whose background
matches the panel a widget sits on — a label on a card must not paint a
page-coloured rectangle behind its text.
"""
from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass, field
from tkinter import ttk

# ---------------------------------------------------------------- surfaces


def surface_prefix(widget) -> str:
    """'Card.', 'Side.' or '' for the panel `widget` is drawn on."""
    while widget is not None:
        prefix = getattr(widget, "surface", None)
        if prefix is not None:
            return prefix
        widget = getattr(widget, "master", None)
    return ""


def label(parent, text="", kind="", **kw):
    """A label styled for its surface. kind: '', Muted, H1, H2, Bold, Good..."""
    style = surface_prefix(parent) + (kind + "." if kind else "") + "TLabel"
    return ttk.Label(parent, text=text, style=style, **kw)


def check(parent, text, variable, **kw):
    return ttk.Checkbutton(parent, text=text, variable=variable,
                           style=surface_prefix(parent) + "TCheckbutton", **kw)


def radio(parent, text, variable, value, **kw):
    return ttk.Radiobutton(parent, text=text, variable=variable, value=value,
                           style=surface_prefix(parent) + "TRadiobutton", **kw)


def link(parent, text, command, **kw):
    return ttk.Button(parent, text=text, command=command,
                      style=surface_prefix(parent) + "Link.TButton",
                      cursor="pointinghand", **kw)


def frame(parent, **kw):
    """A plain frame that keeps its parent's surface colour."""
    return ttk.Frame(parent, style=surface_prefix(parent) + "TFrame", **kw)


class Card(ttk.Frame):
    """A raised panel with an optional heading row."""

    surface = "Card."

    def __init__(self, parent, title: str = "", subtitle: str = "",
                 padding=(16, 12), **kw):
        super().__init__(parent, style="Panel.TFrame", padding=padding, **kw)
        self.columnconfigure(0, weight=1)
        self.header = None
        self.title_label = None
        if title:
            self.header = frame(self)
            self.header.grid(row=0, column=0, sticky="we", pady=(0, 8))
            self.header.columnconfigure(0, weight=1)
            self.title_label = label(self.header, title, "H2")
            self.title_label.grid(row=0, column=0, sticky="w")
            if subtitle:
                wrap(label(self.header, subtitle, "Muted"), self.header).grid(
                    row=1, column=0, sticky="we", pady=(2, 0))
        self.body = frame(self)
        self.body.grid(row=1, column=0, sticky="nsew")
        self.body.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)


def text(parent, theme, **kw) -> tk.Text:
    """A tk.Text coloured like the entry fields.

    Narrow by default: a Text asks for 80 characters, and in a grid that
    demand is taken out of every other column when the window is small.
    Give it sticky="we" and it still fills the space it is given.
    """
    opts = theme.text_options()
    opts.setdefault("width", 30)
    opts.update(kw)
    return tk.Text(parent, **opts)


# --------------------------------------------------------- wrapping labels

#: Where a self-sizing label starts before its container reports a width.
START_WRAP = 260


def wrap(widget, source=None, pad=8):
    """Keep a label's wraplength equal to the width it is actually given.

    A fixed wraplength is a guess about the window size, wrong in both
    directions. Starting narrow matters: a wrapped label requests its
    wraplength, so starting wide would make the whole screen demand that width
    before the first resize.
    """
    source = source or widget.master
    widget.configure(wraplength=START_WRAP)
    applied = []                     # wraplengths this handler has set

    def resize(event):
        if not widget.winfo_exists():
            return
        width = max(120, event.width - pad)
        try:
            current = int(str(widget.cget("wraplength")) or 0)
        except (TypeError, ValueError):
            current = 0
        # A label wrapped to a container whose width depends on that label
        # can flip the container between two widths forever (A, B, A, ...),
        # freezing the window. When a change would undo the previous one,
        # keep the narrower width instead, which is stable: narrower text
        # never widens its container.
        if len(applied) >= 2 and width == applied[-2] != applied[-1]:
            width = min(width, applied[-1])
        if abs(current - width) > 8:
            widget.configure(wraplength=width)
            applied.append(width)
            del applied[:-3]

    binding = source.bind("<Configure>", resize, add="+")

    def forget(_event):
        # Labels rebuilt inside a long-lived container must not leave their
        # handler behind on it.
        try:
            source.unbind("<Configure>", binding)
        except tk.TclError:
            pass

    widget.bind("<Destroy>", forget, add="+")
    return widget


# ------------------------------------------------------------ scroll frame

#: Tk 8.7 and 9 report every mouse wheel in units of 120 per notch (TIP 474),
#: and trackpads send a separate <TouchpadScroll> event with pixel deltas.
MODERN_WHEEL = tk.TkVersion >= 8.7


def wheel_steps(delta, num=None, modern: bool = MODERN_WHEEL) -> int:
    """Lines to scroll for one <MouseWheel> (or X11 button 4/5) event.

    Tk 8.6 on macOS sent small signed deltas (1-10 per notch) and Windows
    multiples of 120; Tk 8.7+ sends 120 per notch everywhere and Tk's own
    widgets scroll delta/40 lines. Reading a Tk 9 delta the 8.6 way turned a
    fractional notch (40) into forty lines.
    """
    if num in (4, 5):                         # X11 sends buttons, not deltas
        return -3 if num == 4 else 3
    try:
        delta = int(delta or 0)
    except (TypeError, ValueError):
        return 0
    if not delta:
        return 0
    if modern:
        steps = -delta / 40.0
    elif abs(delta) >= 120:                   # Tk 8.6 on Windows
        return -(delta // 120) * 3
    else:                                     # Tk 8.6 on macOS
        return -delta
    whole = int(steps)
    return whole if whole else (1 if steps > 0 else -1)


def touchpad_deltas(delta) -> tuple:
    """(dx, dy) pixels from a <TouchpadScroll> %D, which packs both into one
    integer (tk::PreciseScrollDeltas)."""
    try:
        delta = int(delta or 0)
    except (TypeError, ValueError):
        return 0, 0
    low = delta & 0xFFFF
    return delta >> 16, (low if low < 0x8000 else low - 0x10000)


class ScrollFrame(ttk.Frame):
    """A vertically scrollable panel whose body still fills the width.

    The inner frame is resized to the canvas width on every configure (else it
    keeps its natural width and leaves dead space), and the scrollbar is hidden
    whenever everything fits so its presence means "there is more below" —
    without giving up its column, so the body's width never depends on it.
    """

    def __init__(self, parent, theme, surface_key="bg", **kw):
        super().__init__(parent, style=surface_prefix(parent) + "TFrame", **kw)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0,
                                width=1, height=1,
                                background=theme.c[surface_key])
        self.bar = ttk.Scrollbar(self, orient="vertical",
                                 command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.bar.grid(row=0, column=1, sticky="ns")
        # The scrollbar's column keeps its width when the bar is hidden.
        # Otherwise showing it narrows the body, wrapped labels grow taller,
        # hiding it widens the body again, and the two chase each other in an
        # endless <Configure> loop that freezes the window.
        self.columnconfigure(1, minsize=self.bar.winfo_reqwidth())
        self._bar_shown = True
        self.body = ttk.Frame(self.canvas,
                              style=surface_prefix(parent) + "TFrame")
        self._window = self.canvas.create_window((0, 0), window=self.body,
                                                 anchor="nw")
        self.body.bind("<Configure>", self._on_body)
        self.canvas.bind("<Configure>", self._on_canvas)

    def _on_body(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self._sync_bar()

    def _on_canvas(self, event):
        self.canvas.itemconfigure(self._window, width=event.width)
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self._sync_bar()

    def overflowing(self) -> bool:
        return self.body.winfo_reqheight() > self.canvas.winfo_height() + 1

    def _sync_bar(self):
        want = self.overflowing()
        if want and not self._bar_shown:
            self.bar.grid()
            self._bar_shown = True
        elif not want and self._bar_shown:
            self.bar.grid_remove()
            self._bar_shown = False
            self.canvas.yview_moveto(0)

    def wheel(self, event) -> bool:
        """Scroll by one wheel event. False when there was nothing to do."""
        if not self.overflowing():
            return False
        num = getattr(event, "num", None)
        if not isinstance(num, int):
            num = None
        steps = wheel_steps(getattr(event, "delta", 0), num)
        if not steps:
            return False
        self.canvas.yview_scroll(steps, "units")
        return True

    def touchpad(self, event) -> bool:
        """Scroll by one <TouchpadScroll> event (Tk 9 trackpads), by pixels.
        Without this a trackpad could not scroll any page in the window."""
        if not self.overflowing():
            return False
        _dx, dy = touchpad_deltas(getattr(event, "delta", 0))
        if not dy:
            return True                       # a sideways swipe: still ours
        height = float(self.body.winfo_reqheight() or 1)
        first = self.canvas.yview()[0]
        self.canvas.yview_moveto(max(0.0, first - dy / height))
        return True


#: Widgets that scroll themselves and must keep the wheel.
SELF_SCROLLING = (ttk.Treeview, tk.Text, tk.Listbox)


def wheel_target(widget):
    """The ScrollFrame a wheel event over `widget` belongs to, if any."""
    while widget is not None:
        if isinstance(widget, SELF_SCROLLING):
            return None
        if isinstance(widget, ScrollFrame):
            return widget
        widget = getattr(widget, "master", None)
    return None


# ------------------------------------------------------------------ table

class Table(ttk.Frame):
    """A Treeview with a vertical scrollbar and declared columns.

    columns: [(key, heading, width, stretch)] — stretch columns absorb the
    slack so the table fits the window instead of overflowing it. With
    show="tree headings" the tree column ("#0") is shown too, for grouped rows.
    """

    def __init__(self, parent, columns, theme, selectmode="extended",
                 height=10, show="headings"):
        super().__init__(parent, style=surface_prefix(parent) + "TFrame")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        keys = [c[0] for c in columns]
        self.tree = ttk.Treeview(self, columns=keys, show=show,
                                 selectmode=selectmode, height=height)
        for key, heading, width, stretch in columns:
            self.tree.heading(key, text=heading, anchor="w")
            self.tree.column(key, width=width, minwidth=min(width, 50),
                             stretch=stretch, anchor="w")
        bar = ttk.Scrollbar(self, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        self.tree.tag_configure("flag", background=theme.c["flag"])
        self.tree.tag_configure("muted", foreground=theme.c["muted"])

    def replace(self, rows):
        """rows: [(iid, values, tags)]. Keeps the selection where it can."""
        selected = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        for iid, values, tags in rows:
            self.tree.insert("", "end", iid=iid, values=values, tags=tags)
        keep = [i for i in selected if self.tree.exists(i)]
        if keep:
            self.tree.selection_set(keep)

    def selected(self) -> list:
        return list(self.tree.selection())


# ----------------------------------------------------------------- banner

class BannerArea(ttk.Frame):
    """Stacked, dismissable notices across the top of the content area."""

    def __init__(self, parent):
        super().__init__(parent, style="TFrame")
        self.columnconfigure(0, weight=1)
        self._banners = {}

    def show(self, key: str, message: str, action=None, action_text=""):
        """Show (or replace) the banner called `key`."""
        self.hide(key)
        row = ttk.Frame(self, style="Banner.TFrame", padding=(12, 8))
        row.columnconfigure(0, weight=1)
        wrap(ttk.Label(row, text=message, style="Banner.TLabel"), row,
             pad=260).grid(row=0, column=0, sticky="we")
        col = 1
        if action is not None:
            ttk.Button(row, text=action_text, command=action).grid(
                row=0, column=col, padx=(8, 0))
            col += 1
        ttk.Button(row, text="Dismiss",
                   command=lambda: self.hide(key)).grid(row=0, column=col,
                                                        padx=(8, 0))
        row.grid(row=len(self._banners), column=0, sticky="we", pady=(0, 6))
        self._banners[key] = row

    def hide(self, key: str):
        row = self._banners.pop(key, None)
        if row is not None:
            row.destroy()

    def keys(self) -> list:
        return list(self._banners)


# ------------------------------------------------------------ collapsible

class Collapsible(ttk.Frame):
    """A section whose body can be hidden behind its heading."""

    def __init__(self, parent, title: str, open_: bool = False):
        super().__init__(parent, style=surface_prefix(parent) + "TFrame")
        self.columnconfigure(0, weight=1)
        self._title = title
        self._open = open_
        self.toggle_btn = link(self, "", self.toggle)
        self.toggle_btn.grid(row=0, column=0, sticky="w")
        self.body = frame(self)
        self.body.columnconfigure(0, weight=1)
        self._sync()

    def toggle(self):
        self._open = not self._open
        self._sync()

    @property
    def is_open(self) -> bool:
        return self._open

    def _sync(self):
        self.toggle_btn.configure(
            text=("▾ " if self._open else "▸ ") + self._title)
        if self._open:
            self.body.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
            self.rowconfigure(1, weight=1)
        else:
            self.body.grid_remove()
            self.rowconfigure(1, weight=0)


# ------------------------------------------------------------------ dialog

def ask_text(root, title: str, prompt: str, initial: str = "",
             multiline: bool = False, theme=None, ok_text="OK"):
    """A small modal asking for text. Returns the text, or None if cancelled.

    Closing the window cancels — it never submits what was typed, which is the
    mistake the old question overlay made.
    """
    result = {"value": None}
    win = tk.Toplevel(root)
    win.title(title)
    win.transient(root)
    win.resizable(True, multiline)
    if theme is not None:
        win.configure(background=theme.c["bg"])
    body = ttk.Frame(win, padding=16)
    body.pack(fill="both", expand=True)
    body.columnconfigure(0, weight=1)
    ttk.Label(body, text=prompt, wraplength=420, justify="left").grid(
        row=0, column=0, sticky="w", pady=(0, 8))
    if multiline:
        box = text(body, theme, height=6, width=56, wrap="word") if theme \
            else tk.Text(body, height=6, width=56, wrap="word")
        box.insert("1.0", initial)
        box.grid(row=1, column=0, sticky="nsew")
        body.rowconfigure(1, weight=1)

        def read():
            return box.get("1.0", "end").strip()
    else:
        var = tk.StringVar(value=initial)
        box = ttk.Entry(body, textvariable=var, width=56)
        box.grid(row=1, column=0, sticky="we")

        def read():
            return var.get().strip()
    box.focus_set()

    def ok(_event=None):
        result["value"] = read()
        win.destroy()

    def cancel(_event=None):
        win.destroy()

    buttons = ttk.Frame(body)
    buttons.grid(row=2, column=0, sticky="e", pady=(12, 0))
    ttk.Button(buttons, text="Cancel", command=cancel).pack(side="left")
    ttk.Button(buttons, text=ok_text, style="Primary.TButton",
               command=ok).pack(side="left", padx=(8, 0))
    if not multiline:
        box.bind("<Return>", ok)
    win.bind("<Escape>", cancel)
    win.protocol("WM_DELETE_WINDOW", cancel)
    win.wait_visibility()
    win.grab_set()
    root.wait_window(win)
    return result["value"]


# ------------------------------------------------------------- config form

@dataclass
class Field:
    """One AppConfig setting as the user sees it.

    kind: bool | str | int | float | list (comma separated) | lines (one per
    line) | secret (masked) | choice (choices = {value: label}) | raw (drawn
    by the screen; see ConfigForm.register).
    """
    attr: str
    label: str
    kind: str = "str"
    help: str = ""
    choices: dict = field(default_factory=dict)


class ConfigForm:
    """Binds a set of Fields to widgets, with validate / save / revert.

    Edits live in the widgets until Save, so a half-typed number never reaches
    a running worker; Save writes them into the app's one AppConfig object (the
    controller holds the same object) and to disk.

    Settings can also change elsewhere (the setup wizard, another screen)
    while the form is built. `sync()` — which every screen holding a form
    calls when it is shown — brings those in, keeping any field edited here
    and not saved yet; `dirty()` means exactly such an edit.
    """

    def __init__(self, app, on_change=None):
        self.app = app
        self.on_change = on_change or (lambda: None)
        self.fields = {}          # attr -> (Field, getter, setter)
        self.shown = {}           # attr -> value as last loaded from config

    # ---- building

    def add(self, parent, spec: Field, row: int) -> int:
        """Lay out one setting from `row` down. Returns the next free row.

        Labels sit above their fields rather than beside them: a label column
        competes with the field for width, and in a two-column screen at the
        smallest window size that squeezed the labels into clipped text.
        """
        value = getattr(self.app.cfg, spec.attr)
        parent.columnconfigure(0, weight=1)
        top = (10, 0) if row else (0, 0)
        if spec.kind == "bool":
            var = tk.BooleanVar(value=bool(value))
            check(parent, spec.label, var).grid(
                row=row, column=0, columnspan=3, sticky="w", pady=top)
            getter, setter = var.get, var.set
            var.trace_add("write", lambda *_: self.on_change())
            row += 1
        else:
            label(parent, spec.label).grid(row=row, column=0, columnspan=3,
                                           sticky="w", pady=top)
            row += 1
            if spec.kind == "lines":
                widget = text(parent, self.app.theme, height=4, width=30,
                              wrap="word")

                def getter(box=widget):
                    return box.get("1.0", "end")

                def setter(v, box=widget):
                    box.delete("1.0", "end")
                    box.insert("1.0", "\n".join(v or []))
                    box.edit_modified(False)

                def modified(_e, box=widget):
                    if box.edit_modified():
                        self.on_change()
                        box.edit_modified(False)
                widget.bind("<<Modified>>", modified)
            else:
                var = tk.StringVar()
                if spec.kind == "choice":
                    widget = ttk.Combobox(parent, textvariable=var, width=24,
                                          values=list(spec.choices.values()),
                                          state="readonly")
                    by_label = {v: k for k, v in spec.choices.items()}

                    def getter(var=var, by_label=by_label):
                        return by_label.get(var.get(), var.get())

                    def setter(v, var=var, spec=spec):
                        var.set(spec.choices.get(v, v))
                else:
                    widget = ttk.Entry(parent, textvariable=var, width=24,
                                       show="\u2022" if spec.kind == "secret"
                                       else "")
                    getter = var.get

                    def setter(v, var=var, kind=spec.kind):
                        var.set(", ".join(v or []) if kind == "list"
                                else "" if v is None else str(v))
                var.trace_add("write", lambda *_: self.on_change())
            setter(value)
            widget.grid(row=row, column=0, columnspan=3, sticky="we",
                        pady=(3, 0))
            row += 1
        if spec.help:
            indent = 26 if spec.kind == "bool" else 0
            wrap(label(parent, spec.help, "Muted"), parent,
                 pad=indent + 8).grid(row=row, column=0, columnspan=3,
                                      sticky="we", padx=(indent, 0),
                                      pady=(2, 0))
            row += 1
        self.fields[spec.attr] = (spec, getter, setter)
        self._mark_shown(spec.attr)
        return row

    def register(self, attr: str, getter, setter, kind: str = "raw"):
        """Bind a setting drawn by the screen itself (checkbox groups, lists).

        `getter()` returns the value to save as-is; `setter(value)` shows it.
        """
        self.fields[attr] = (Field(attr, attr, kind), getter, setter)
        setter(getattr(self.app.cfg, attr))
        self._mark_shown(attr)

    # ---- reading

    def values(self, attrs=None) -> tuple:
        """({attr: value}, [error, ...]) — every field (or just `attrs`) read
        before reporting."""
        out, errors = {}, []
        for attr, (spec, getter, _setter) in self.fields.items():
            if attrs is not None and attr not in attrs:
                continue
            raw = getter()
            if spec.kind == "bool":
                out[attr] = bool(raw)
            elif spec.kind in ("int", "float"):
                cast = int if spec.kind == "int" else float
                try:
                    out[attr] = cast(str(raw).strip())
                except ValueError:
                    errors.append("%s: %r is not a number" % (spec.label, raw))
            elif spec.kind == "list":
                out[attr] = [x.strip() for x in str(raw).split(",")
                             if x.strip()]
            elif spec.kind == "lines":
                out[attr] = [x.strip() for x in str(raw).splitlines()
                             if x.strip()]
            elif spec.kind == "raw":
                out[attr] = raw
            else:
                out[attr] = str(raw).strip()
        return out, errors

    _UNREAD = object()

    def _read(self, attr):
        """One field's value as values() gives it, or _UNREAD if invalid."""
        return self.values([attr])[0].get(attr, self._UNREAD)

    def _mark_shown(self, attr):
        self.shown[attr] = self._read(attr)

    def edited(self) -> set:
        """Fields changed here since they were last loaded (or unreadable)."""
        out = set()
        for attr in self.fields:
            value = self._read(attr)
            if value is self._UNREAD or value != self.shown.get(
                    attr, self._UNREAD):
                out.add(attr)
        return out

    def dirty(self) -> bool:
        return bool(self.edited())

    def sync(self) -> bool:
        """Show settings saved elsewhere since the form was loaded, keeping
        fields edited here. True when anything shown changed."""
        edited = self.edited()
        # One widget can show two settings (a schedule is auto_poll and its
        # interval): leave it alone if either was edited.
        busy = {id(self.fields[attr][2]) for attr in edited}
        changed = False
        quiet, self.on_change = self.on_change, (lambda: None)
        try:
            for attr, (_spec, _getter, setter) in self.fields.items():
                if attr in edited or id(setter) in busy:
                    continue
                before = self.shown.get(attr)
                setter(getattr(self.app.cfg, attr))
                self._mark_shown(attr)
                changed = changed or self.shown[attr] != before
        finally:
            self.on_change = quiet
        return changed

    def save(self) -> list:
        """Apply to the shared config and write it. Returns errors (none = ok).

        Fields not edited here are first brought up to date, so saving never
        puts back an older value of a setting changed elsewhere meanwhile.
        """
        values, errors = self.values()
        if errors:
            return errors
        self.sync()
        values, errors = self.values()
        for attr, value in values.items():
            setattr(self.app.cfg, attr, value)
        self.app.save_config()
        for attr in self.fields:
            self._mark_shown(attr)
        return []

    def revert(self):
        for attr, (_spec, _getter, setter) in self.fields.items():
            setter(getattr(self.app.cfg, attr))
            self._mark_shown(attr)


def say(label, text: str, style: str):
    """Show a status line on `label`. Saying the same thing again blinks it,
    so a second press of a button visibly answered again instead of looking
    like a button that ignores clicks."""
    try:
        same = str(label.cget("text")) == text and text
    except tk.TclError:
        return
    if not same:
        label.configure(text=text, style=style)
        return
    label.configure(text="", style=style)

    def back():
        try:
            label.configure(text=text)
        except tk.TclError:
            pass
    label.after(120, back)


class SaveBar(ttk.Frame):
    """Save / Revert pinned under a form, with a status line beside them."""

    def __init__(self, parent, on_save, on_revert, save_text="Save"):
        super().__init__(parent, style=surface_prefix(parent) + "TFrame",
                         padding=(0, 10, 0, 0))
        self.columnconfigure(2, weight=1)
        ttk.Button(self, text=save_text, style="Primary.TButton",
                   command=on_save).grid(row=0, column=0)
        ttk.Button(self, text="Revert", command=on_revert).grid(
            row=0, column=1, padx=(8, 0))
        self.status = label(self, "", "Muted")
        self.status.grid(row=0, column=2, sticky="w", padx=(12, 0))

    def say(self, text: str, kind: str = "Muted"):
        say(self.status, text, surface_prefix(self) + kind + ".TLabel")


def initial_split(panes, fraction: float):
    """Put a two-pane Panedwindow's sash at `fraction` of its first real width.

    Left alone, the sash starts wherever the first pane's requested width puts
    it — a wide table then leaves the detail pane too narrow for its buttons.
    Only the first layout is set; after that the sash is yours to drag.
    """
    def place(_event=None):
        width = panes.winfo_width()
        if width > 100:
            panes.sashpos(0, int(width * fraction))
            panes.unbind("<Configure>", binding)

    binding = panes.bind("<Configure>", place, add="+")
