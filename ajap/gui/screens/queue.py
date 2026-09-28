"""Queue: the jobs AJAP will apply to, in the order it will apply.

Paged (a thousand rows in one Treeview is a stall on every refresh) and
searchable. Every edit works on the database directly and the table follows,
so what you see is what the worker will take next.

"Remove" marks a job skipped rather than deleting the row: a deleted row is
simply rediscovered by the next search and comes back.

There is one queue for everyone: with several people each edit (add, remove,
replace, reorder, priority) lands in every person's database through
ajap.queueops (see SharedQueue), while the table shows the selected person's
view of it — a job one of them already applied to is not in their queue.
"Skip for <name>" is the one edit that stays with the selected person.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from .. import widgets as w
from ..util import (JOB_TYPES, fmt_time, job_type_label, parse_links,
                    source_label)
from . import Screen

PAGE_SIZE = 100
ALL_KINDS = "All kinds"
COLUMNS = [("pos", "#", 46, False), ("company", "Company", 160, False),
           ("title", "Title", 260, True), ("type", "Kind", 86, False),
           ("location", "Location", 140, True), ("source", "Found on", 110,
                                                 False),
           ("added", "Added", 92, False)]


def queue_links(store, urls, order=None) -> dict:
    """Put pasted links at the front of the queue, in the order given.

    Returns {"added", "applied", "rejected"}. A link already known is promoted
    (and re-queued if it had been skipped); one already applied to is left.
    """
    added, applied, rejected = 0, 0, []
    for url in reversed(list(urls)):       # each goes to the head: reverse
        row = store.add_manual_listing(url, front=True)
        if row is None:
            rejected.append(url)
        elif row.get("status") == "applied":
            applied += 1
        else:
            if row.get("status") != "queued":
                store.set_status(row["id"], "queued", reason="added by you")
                store.send_to_front(row["id"])
            added += 1
    store.renumber_queue(order or "found")
    return {"added": added, "applied": applied, "rejected": rejected}


class SharedQueue:
    """The queue edits the screens make, applied to the shared queue.

    One person: their database, directly (as always). Several: every
    person's, through ajap.queueops, so the queue stays one queue.
    """

    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.order = app.cfg
        self.household = app.household if app.multi else None

    def _ops(self):
        from ... import queueops
        return queueops

    def add_links(self, urls) -> dict:
        """{"added", "applied", "rejected"}, as queue_links."""
        if self.household is None:
            return queue_links(self.store, urls, self.order)
        added = self._ops().add_links(self.household, urls, cfg=self.order)
        return {"added": added, "applied": 0, "rejected": []}

    def remove(self, listing_ids) -> None:
        if self.household is None:
            for listing_id in listing_ids:
                self.store.set_status(listing_id, "skipped",
                                      reason="removed from the queue by you")
            return
        self._ops().remove(self.household, listing_ids)

    def replace(self, old_id: str, url: str):
        """The listing now in the old one's place, or None."""
        if self.household is None:
            return self.store.replace_listing(old_id, url)
        return self._ops().replace(self.household, old_id, url)

    def send_to_front(self, listing_ids) -> None:
        """Each goes to the head in turn, so the first given ends up first."""
        for listing_id in reversed(list(listing_ids)):
            if self.household is None:
                self.store.send_to_front(listing_id)
            else:
                self._ops().send_to_front(self.household, listing_id)

    def send_to_back(self, listing_ids) -> None:
        if self.household is not None:
            self._ops().send_to_back(self.household, listing_ids,
                                     cfg=self.order)
            return
        store = self.store
        store.renumber_queue(self.order)
        tail = store.tail_priority()
        for i, listing_id in enumerate(listing_ids):
            store.set_priority(listing_id, tail - 1 - i)

    def move(self, listing_id: str, delta: int) -> bool:
        if self.household is None:
            return self.store.move_in_queue(listing_id, delta,
                                            order=self.order)
        return self._ops().move(self.household, listing_id, delta,
                                cfg=self.order)

    def dedupe(self) -> int:
        if self.household is None:
            return len(self.store.dedupe_listings())
        return self._ops().dedupe(self.household)


def shared_queue(app) -> SharedQueue:
    return SharedQueue(app)


def queue_rows(store, search: str, job_type: str, offset: int,
               limit: int = PAGE_SIZE, order=None) -> tuple:
    """(rows, total) for one page of the filtered queue, in the order the
    worker will take them (`order`: the AppConfig, see Store.queue_page)."""
    order = order or "found"
    if hasattr(store, "queue_page") and hasattr(store, "count_queued"):
        return (store.queue_page(search, job_type, limit, offset, order=order),
                store.count_queued(search, job_type))
    rows = store.queued_in_order(order=order)
    if job_type:
        rows = [r for r in rows if (r.get("job_type") or "") == job_type]
    if search:
        needle = search.lower()
        rows = [r for r in rows if needle in " ".join(
            str(r.get(k) or "") for k in ("company", "title", "location")
        ).lower()]
    return rows[offset:offset + limit], len(rows)


class QueueScreen(Screen):
    name = "queue"
    title = "Queue"

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.page = 0
        self.total = 0
        self.rows = {}
        self.rowconfigure(3, weight=1)
        actions = self.header("Top of the list goes first. Select jobs to "
                              "reorder, replace or remove them.")
        ttk.Button(actions, text="Find more jobs",
                   command=lambda: app.show("find")).pack(side="right")
        ttk.Button(actions, text="Add links…", command=self.add_links).pack(
            side="right", padx=(0, 8))
        ttk.Button(actions, text="Remove duplicates",
                   command=self.dedupe).pack(side="right", padx=(0, 8))

        self._build_filters().grid(row=1, column=0, sticky="we")
        self._build_actions().grid(row=2, column=0, sticky="we", pady=(8, 8))
        self.table = w.Table(self, COLUMNS, app.theme)
        self.table.grid(row=3, column=0, sticky="nsew")
        tree = self.table.tree
        tree.bind("<<TreeviewSelect>>", lambda _e: self._show_detail())
        tree.bind("<Double-1>", lambda _e: self.open_posting())
        for key in ("<Delete>", "<BackSpace>"):
            tree.bind(key, lambda _e: self.remove())

        bottom = w.frame(self)
        bottom.grid(row=4, column=0, sticky="we", pady=(10, 0))
        bottom.columnconfigure(0, weight=1)
        self._build_detail(bottom).grid(row=0, column=0, sticky="nsew",
                                        padx=(0, 12))
        self._build_pace(bottom).grid(row=0, column=1, sticky="nsew")

    # ---------------------------------------------------------------- build

    def _build_filters(self):
        bar = w.frame(self)
        bar.columnconfigure(1, weight=1)
        w.label(bar, "Search").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.search_var = tk.StringVar()
        search = ttk.Entry(bar, textvariable=self.search_var, width=12,
                           style="Search.TEntry")
        search.grid(row=0, column=1, sticky="we")
        search.bind("<Return>", lambda _e: self._filter_changed())
        search.bind("<KeyRelease>", lambda _e: self._debounce())
        self.kind_var = tk.StringVar(value=ALL_KINDS)
        kind = ttk.Combobox(bar, textvariable=self.kind_var, width=12,
                            state="readonly",
                            values=[ALL_KINDS] + [t[1] for t in JOB_TYPES])
        kind.grid(row=0, column=2, padx=(8, 0))
        kind.bind("<<ComboboxSelected>>", lambda _e: self._filter_changed())
        self.count_label = w.label(bar, "", "Muted")
        self.count_label.grid(row=0, column=3, padx=(14, 8))
        self.prev_btn = ttk.Button(bar, text="‹ Previous",
                                   command=lambda: self.go(self.page - 1))
        self.prev_btn.grid(row=0, column=4)
        self.next_btn = ttk.Button(bar, text="Next ›",
                                   command=lambda: self.go(self.page + 1))
        self.next_btn.grid(row=0, column=5, padx=(6, 0))
        self._debounce_id = None
        return bar

    def _build_actions(self):
        bar = w.frame(self)
        buttons = [("\u2191 Up", lambda: self.move(-1)),
                   ("\u2193 Down", lambda: self.move(1)), None,
                   ("Replace link…", self.replace), ("Remove", self.remove)]
        col = 0
        for spec in buttons:
            if spec is None:
                ttk.Separator(bar, orient="vertical").grid(
                    row=0, column=col, sticky="ns", padx=8, pady=3)
            else:
                ttk.Button(bar, text=spec[0], command=spec[1]).grid(
                    row=0, column=col, padx=(0, 4))
            col += 1
            if spec is not None and spec[0].endswith("Down"):
                self.priority_btn = ttk.Menubutton(bar, text="Priority")
                menu = tk.Menu(self.priority_btn, tearoff=False)
                menu.add_command(label="High — do these next",
                                 command=lambda: self.set_priority("high"))
                menu.add_command(label="Low — do these last",
                                 command=lambda: self.set_priority("low"))
                self.priority_btn["menu"] = menu
                self.priority_btn.grid(row=0, column=col, padx=(0, 4))
                col += 1
        # Only with several people: the one edit that is not shared.
        self.skip_person_btn = ttk.Button(bar, text="Skip for me",
                                          command=self.skip_for_person)
        self.skip_person_btn.grid(row=0, column=col, padx=(4, 0))
        self.skip_person_btn.grid_remove()
        # What the last button did, right beside the buttons: a line up in
        # the search bar went unnoticed, and the buttons seemed to do nothing.
        bar.columnconfigure(col + 1, weight=1)
        self.message = w.wrap(w.label(bar, "", "Muted"), bar, pad=560)
        self.message.grid(row=0, column=col + 1, sticky="we", padx=(12, 0))
        return bar

    def _build_detail(self, parent):
        card = w.Card(parent, padding=(14, 10))
        self.detail_title = w.wrap(w.label(card.body, "", "Bold"), card.body)
        self.detail_title.grid(row=0, column=0, sticky="we")
        self.detail_text = w.wrap(w.label(card.body, "", "Muted"), card.body)
        self.detail_text.grid(row=1, column=0, sticky="we")
        links = w.frame(card.body)
        links.grid(row=2, column=0, sticky="w", pady=(6, 0))
        w.link(links, "Run this one now", self.run_now).pack(side="left")
        w.link(links, "Open posting", self.open_posting).pack(
            side="left", padx=(14, 0))
        return card

    def _build_pace(self, parent):
        card = w.Card(parent, "Pace", padding=(14, 10))
        body = card.body
        self.hour_var = tk.StringVar(value=str(self.app.cfg.max_per_hour))
        self.day_var = tk.StringVar(value=str(self.app.cfg.max_per_day))
        for row, (text, var) in enumerate((("At most, per hour", self.hour_var),
                                           ("At most, per day", self.day_var))):
            w.label(body, text).grid(row=row, column=0, sticky="w", pady=2)
            spin = ttk.Spinbox(body, from_=0, to=500, width=6,
                               textvariable=var, command=self.save_pace)
            spin.grid(row=row, column=1, sticky="w", padx=(10, 0), pady=2)
            for seq in ("<Return>", "<FocusOut>"):
                spin.bind(seq, lambda _e: self.save_pace())
        w.label(body, "0 = no limit", "Muted").grid(row=2, column=0,
                                                    columnspan=2, sticky="w")
        return card

    # --------------------------------------------------------------- data

    def _kind(self) -> str:
        by_label = {text: value for value, text in JOB_TYPES}
        return by_label.get(self.kind_var.get(), "")

    def _debounce(self):
        if self._debounce_id is not None:
            self.after_cancel(self._debounce_id)
        self._debounce_id = self.after(300, self._filter_changed)

    def _filter_changed(self):
        self._debounce_id = None
        self.page = 0
        self.refresh()

    def go(self, page: int):
        pages = max(1, -(-self.total // PAGE_SIZE))
        self.page = min(max(0, page), pages - 1)
        self.refresh()

    def refresh(self):
        search = self.search_var.get().strip()
        rows, self.total = queue_rows(self.app.store, search, self._kind(),
                                      self.page * PAGE_SIZE,
                                      order=self.app.cfg)
        if not rows and self.page:
            self.page = max(0, -(-self.total // PAGE_SIZE) - 1)
            rows, self.total = queue_rows(self.app.store, search, self._kind(),
                                          self.page * PAGE_SIZE,
                                          order=self.app.cfg)
        self.rows = {r["id"]: r for r in rows}
        start = self.page * PAGE_SIZE
        self.table.replace([
            (r["id"], (start + i + 1, r.get("company") or "",
                       r.get("title") or "", job_type_label(r.get("job_type")),
                       r.get("location") or "", source_label(r.get("source")),
                       fmt_time(r.get("discovered_at"), with_time=False)), ())
            for i, r in enumerate(rows)])
        pages = max(1, -(-self.total // PAGE_SIZE))
        self.count_label.configure(text="%d job%s · page %d of %d" % (
            self.total, "" if self.total == 1 else "s", self.page + 1, pages))
        self.prev_btn.configure(state="normal" if self.page else "disabled")
        self.next_btn.configure(state="normal" if self.page + 1 < pages
                                else "disabled")
        self.hour_var.set(str(self.app.cfg.max_per_hour))
        self.day_var.set(str(self.app.cfg.max_per_day))
        if self.app.multi:
            self.skip_person_btn.configure(
                text="Skip for %s" % self.app.run.name)
            self.skip_person_btn.grid()
        else:
            self.skip_person_btn.grid_remove()
        self._show_detail()

    def on_person_changed(self):
        self.page = 0
        self.table.tree.selection_set(())
        self._say("")

    def on_event(self, event):
        if event.get("person_id") not in (None, self.app.person_id):
            return
        if self.app.active == self.name and event.get("type") in (
                "applying", "submitted", "needs_review", "awaiting_approval"):
            self.refresh()

    def _show_detail(self):
        ids = self.table.selected()
        if not ids:
            if not self.total:
                search = self.search_var.get().strip()
                self.detail_title.configure(
                    text="No queued jobs match that search" if search
                    or self._kind() else "The queue is empty")
                self.detail_text.configure(
                    text="Clear the search to see the whole queue."
                    if search or self._kind() else
                    "Press Find jobs now on Find jobs, or add links "
                    "yourself with Add links….")
                return
            self.detail_title.configure(text="Nothing selected")
            self.detail_text.configure(
                text="Select a job to see where it came from. Double-click "
                     "opens the posting.")
            return
        if len(ids) > 1:
            self.detail_title.configure(text="%d jobs selected" % len(ids))
            self.detail_text.configure(text="Remove, prioritise or open them "
                                            "together.")
            return
        r = self.rows.get(ids[0]) or self.app.store.get_listing(ids[0]) or {}
        self.detail_title.configure(text=" — ".join(
            p for p in (r.get("company"), r.get("title")) if p))
        facts = [job_type_label(r.get("job_type")), r.get("season") or "",
                 r.get("location") or "", "found on " + source_label(
                     r.get("source")), r.get("sponsorship") or ""]
        self.detail_text.configure(text=" · ".join(f for f in facts
                                                   if f and f != "—")
                                   + "\n" + (r.get("url") or ""))

    def _say(self, text: str, kind: str = "Muted"):
        w.say(self.message, text, kind + ".TLabel")

    def _one(self):
        ids = self.table.selected()
        if len(ids) != 1:
            self._say("Select one job first.", "Warn")
            return None
        return ids[0]

    def _reselect(self, ids):
        keep = [i for i in ids if self.table.tree.exists(i)]
        if keep:
            self.table.tree.selection_set(keep)
            self.table.tree.see(keep[0])

    # ------------------------------------------------------------ actions

    def move(self, delta: int):
        listing_id = self._one()
        if listing_id is None:
            return
        if not shared_queue(self.app).move(listing_id, delta):
            self._say("Already at the %s." % ("top" if delta < 0
                                              else "bottom"))
            return
        self.refresh()
        if not self.table.tree.exists(listing_id):     # crossed a page edge
            self.go(self.page + (1 if delta > 0 else -1))
        self._reselect([listing_id])

    def set_priority(self, level: str):
        ids = self.table.selected()
        if not ids:
            self._say("Select jobs first.", "Warn")
            return
        ops = shared_queue(self.app)
        if level == "high":
            ops.send_to_front(ids)
            self.page = 0
        else:
            ops.send_to_back(ids)
        self.refresh()
        if level != "high":
            self.go(10 ** 6)                      # the last page
        self._reselect(ids)
        self._say("Moved %d job%s to the %s." % (
            len(ids), "" if len(ids) == 1 else "s",
            "top" if level == "high" else "bottom"), "Good")

    def remove(self):
        ids = self.table.selected()
        if not ids:
            self._say("Select jobs first.", "Warn")
            return
        everyone = " for everyone" if self.app.multi else ""
        if len(ids) > 1 and not messagebox.askyesno(
                "Remove jobs", "Remove %d jobs from the queue%s? The next "
                "search will not add them back." % (len(ids), everyone),
                parent=self):
            return
        shared_queue(self.app).remove(ids)
        self.refresh()
        self.app.update_chrome()
        self._say("Removed %d job%s%s." % (len(ids), "" if len(ids) == 1
                                           else "s", everyone), "Good")

    def skip_for_person(self):
        """Take jobs out of the selected person's queue only (a job one of
        you cannot or will not apply to)."""
        ids = self.table.selected()
        if not ids:
            self._say("Select jobs first.", "Warn")
            return
        name = self.app.run.name
        for listing_id in ids:
            self.app.store.set_status(listing_id, "skipped",
                                      reason="skipped for %s by you" % name)
        self.refresh()
        self.app.update_chrome()
        self._say("Skipped %d job%s for %s only." % (
            len(ids), "" if len(ids) == 1 else "s", name), "Good")

    def replace(self):
        listing_id = self._one()
        if listing_id is None:
            return
        old = self.rows.get(listing_id) or {}
        url = w.ask_text(self.winfo_toplevel(), "Replace link",
                         "The new link for %s. It takes this job's place in "
                         "the queue." % (old.get("company") or "this job"),
                         initial=old.get("url") or "", theme=self.app.theme,
                         ok_text="Replace")
        if not url:
            return
        new = shared_queue(self.app).replace(listing_id, url)
        if new is None:
            self._say("Not replaced: the link is not valid or was already "
                      "applied to.", "Warn")
            return
        self.refresh()
        self._reselect([new["id"]])
        self._say("Link replaced.", "Good")

    def run_now(self):
        listing_id = self._one()
        if listing_id is None:
            return
        self._say(self.app.run_now(listing_id), "Good")
        self.page = 0
        self.refresh()

    def open_posting(self):
        ids = self.table.selected()[:5]     # never the whole page by mistake
        if not ids:
            self._say("Select a job first.", "Warn")
            return
        urls = [(self.rows.get(i) or {}).get("url") for i in ids]
        urls = [u for u in urls if u]
        if not urls:
            self._say("That job has no link.", "Warn")
            return
        open_urls(self.app, urls)
        self._say("Opening %d posting%s in %s." % (
            len(urls), "" if len(urls) == 1 else "s", self.app.cfg.browser_app))

    def dedupe(self):
        removed = shared_queue(self.app).dedupe()
        self.refresh()
        self._say("Removed %d duplicate%s." % (
            removed, "" if removed == 1 else "s")
            if removed else "No duplicates found.", "Good")

    def add_links(self):
        text = w.ask_text(self.winfo_toplevel(), "Add links",
                          "Paste job links, one per line. They go to the "
                          "front of the queue.", multiline=True,
                          theme=self.app.theme, ok_text="Add to queue")
        if not text:
            return
        urls, rejected = parse_links(text)
        result = shared_queue(self.app).add_links(urls)
        self.page = 0
        self.refresh()
        self.app.update_chrome()
        note = "Added %d." % result["added"]
        if result["applied"]:
            note += " %d already applied to." % result["applied"]
        if rejected or result["rejected"]:
            note += " Ignored %d that were not links." % (
                len(rejected) + len(result["rejected"]))
        self._say(note, "Good" if result["added"] else "Warn")

    def save_pace(self):
        try:
            hour = int(self.hour_var.get())
            day = int(self.day_var.get())
            if hour < 0 or day < 0:
                raise ValueError
        except ValueError:
            self._say("Pace limits must be whole numbers (0 = no limit).",
                      "Warn")
            return
        cfg = self.app.cfg
        if (hour, day) != (cfg.max_per_hour, cfg.max_per_day):
            cfg.max_per_hour, cfg.max_per_day = hour, day
            self.app.save_config()
            self._say("Pace saved: %s per hour, %s per day." % (
                hour or "no limit", day or "no limit"), "Good")


def open_urls(app, urls):
    """Open postings in the configured browser, off the Tk thread."""
    if not urls:
        return

    def work():
        from ... import browser
        for url in urls:
            browser.open_url(url, settle_secs=0, app=app.cfg.browser_app,
                             cfg=app.cfg)

    app.run_bg(work, lambda _r, error: error and app.log(
        "Could not open the browser: %s" % error))
