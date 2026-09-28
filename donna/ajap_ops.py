"""Every AJAP endpoint, by text: thin, person-scoped wrappers over AJAP's own
functions — the ones its window and review page call — for Donna's tools
(_ajap_tools.py) and the batch review cycle (ajap_host.py).

    queue        queueops (one person's queue), Store.toggle_skip
    discovery    sources.Poller.poll_household
    settings     AppConfig / people.json, sources.reclassify_existing
    profile      Store.profile_set_many (what the Profile screen saves)
    answers      Store.qa_*  (Q&A memory)
    documents    knowledge.add / remove / documents
    applications webreview.apply_action (the review page's buttons: save,
                 approve, request changes, skip), Controller.dismiss /
                 run_now / mark_submitted_by_user, packet.write,
                 Store.archive_listing / delete_application / set_outcome
    history      Store.applied_history

Jobs are named the way people text: by their job number ("2 and 5"), by
company ("the Halberd one"), or by listing id. A job that waits on them has
one number (ajap.jobnums), the same in Donna's batch list and in every AJAP
text about it (its questions are 2a, 2b...), so "skip 2" means the same job
whichever message they are looking at. Only right after a history or queue
list (LIST_POSITION_SECS) does a bare number mean a position in that list
instead; each list Donna sends is remembered per person (kb "ajap_list").

Every function returns a short plain-text line (or a numbered list) for the
brain to pass on; nothing here texts anyone except `send_packets`, which
sends a person their own review packets.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import closing

log = logging.getLogger("donna.ajap_ops")

LIST_KEY = "ajap_list"
LIST_MAX = 25
#: How long a bare number means a position in a history / queue list just
#: texted (after that, and for the pending list always, it is a job number).
LIST_POSITION_SECS = 30 * 60
WAITING = ("awaiting_approval", "needs_review", "prepared")
EDITABLE = ("pending", "changes_requested", "failed")

# Settings Donna may change by text. Shared ones go to config.json (they are
# everyone's, as in the app's Settings); PERSON ones to that person's entry
# in people.json.
SHARED_SETTINGS = {
    "submit_mode": "manual (every application waits for approval) or auto "
                   "(confident ones are submitted)",
    "approval_warmup_count": "first N applications always wait for approval",
    "portal_warmup_count": "first N on each portal site (Workday, iCIMS...) "
                           "always wait for approval",
    "review_batch_size": "texts the pending list after every N applications "
                         "(0 = off)",
    "max_per_hour": "pace limit (0 = none)",
    "max_per_day": "pace limit (0 = none)",
    "auto_poll": "scheduled job discovery on/off",
    "poll_interval_secs": "seconds between discovery runs",
    "queue_order": "newest | found | ...",
    "us_first": "US jobs first in the queue",
    "skip_workday": "skip Workday postings",
    "job_types": "internship, new_grad, coop",
    "terms": "which seasons/terms",
    "wanted_roles": "roles AJAP should look for (free text)",
    "undergrad_only": "skip grad-only roles",
    "include_keywords": "only titles with these words (empty = all)",
    "exclude_keywords": "skip titles with these words",
    "exclude_roles": "skip these role kinds",
    "exclude_companies": "never apply here",
    "skip_citizens_only": "skip US-citizens-only postings",
    "skip_no_sponsorship": "skip postings that won't sponsor",
    "max_held_tabs": "filled tabs kept open while waiting",
    "hold_tab_for_review": "keep the filled tab open for approval",
    "cover_letter_engine": "claude_code | claude_api | off",
    "checkbox_mode": "consent | ...",
    "recap_retention_days": "days to keep what was sent",
    "review_packet": "text a PDF packet when a job waits",
}
PERSON_SETTINGS = {
    "chrome_profile": "their Chrome profile folder (e.g. 'Profile 1')",
    "browser_app": "the browser AJAP opens",
    "account_email": "email used for new portal accounts",
    "inbox_enabled": "read the verification codes sites email from the "
                     "account email's inbox (needs imap_password)",
    "imap_user": "inbox address (blank = account_email)",
    "imap_password": "app password for that inbox (Gmail: an app password)",
    "imessage_assistant": "AJAP's own Messages assistant: all | addressed | "
                          "off",
}
FILTER_SETTINGS = {"job_types", "terms", "wanted_roles", "undergrad_only",
                   "include_keywords", "exclude_keywords", "exclude_roles",
                   "exclude_companies", "skip_citizens_only",
                   "skip_no_sponsorship", "skip_workday"}
# Words people add when naming a field ("the salary answer").
_FIELD_FILLER = {"the", "answer", "field", "question", "my", "to", "for",
                 "on", "a", "an", "box", "one"}
_SECRET_KEY = re.compile(r"pass(word)?|ssn|social|secret|token", re.I)


def _label(row: dict) -> str:
    company = (row.get("company") or "Unknown company").strip()
    title = (row.get("title") or "").strip()
    return f"{company} — {title}" if title else company


def _tagged(store, row: dict, assign: bool = True) -> str:
    """"#2 Halberd — SWE": the job's number (ajap.jobnums) and label."""
    from ajap import jobnums
    tag = jobnums.tag(store, row.get("id") or "", assign=assign)
    return f"{tag} {_label(row)}" if tag else _label(row)


def _cut(text, n: int = 90) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def _day(ts) -> str:
    try:
        return time.strftime("%b %-d", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return "?"


class Ops:
    """One household's AJAP, for Donna. `host` is ajap_host.AjapHost (its
    household and controllers); `hub` is daemon.Donna (kb, send_file)."""

    def __init__(self, host, hub):
        self.host = host
        self.hub = hub

    # ------------------------------------------------------------ plumbing
    def person(self, pid: str):
        return self.host.household.require(pid)

    def store(self, pid: str):
        return closing(self.person(pid).store())

    def cfg(self, pid: str):
        return self.host.cfg(pid)

    def _one(self, pid: str):
        """A household of just this person: queue edits by text are theirs
        (queueops with one person is exactly the Store method)."""
        from ajap import people
        return people.Household([self.person(pid)],
                                path=self.host.household.path, explicit=True,
                                shared=self.host.household.shared_config())

    def _ctl(self, pid: str, make: bool = True):
        crew = getattr(self.host, "_crew", None)
        existing = crew._existing(pid) if crew is not None else None
        if existing is not None or not make:
            return existing
        return self.host.controller(pid)

    def remember(self, pid: str, kind: str, ids: list) -> None:
        k = self.hub.kb(pid)
        k.set(LIST_KEY, {"kind": kind, "ids": list(ids), "at": time.time()})

    def last_list(self, pid: str) -> dict:
        return dict(self.hub.kb(pid).get(LIST_KEY) or {})

    def resolve(self, pid: str, refs, store=None) -> tuple:
        """([listing ids], [what could not be matched]) for "2", "#5",
        "Halberd", a listing id — in the order given. A number is a job
        number (ajap.jobnums), except right after a history / queue list."""
        from ajap import jobnums
        refs = refs if isinstance(refs, (list, tuple)) else [refs]
        last = self.last_list(pid)
        shown = last.get("ids") or []
        positional = (last.get("kind") in ("history", "queue") and
                      time.time() - float(last.get("at") or 0)
                      < LIST_POSITION_SECS)
        found, missing = [], []
        own = store is None
        st = self.person(pid).store() if own else store
        try:
            for ref in refs:
                text = str(ref or "").strip()
                if not text:
                    continue
                nums = re.fullmatch(r"(?:job\s*)?#?(\d{1,3})", text, re.I)
                if nums and positional:
                    n = int(nums.group(1))
                    lid = shown[n - 1] if 1 <= n <= len(shown) else ""
                elif nums:
                    lid = jobnums.listing_for(st, int(nums.group(1))) or ""
                elif st.get_listing(text):
                    lid = text
                else:
                    lid = self._by_name(st, text, shown)
                if lid and lid not in found:
                    found.append(lid)
                elif not lid:
                    missing.append(text)
        finally:
            if own:
                st.close()
        return found, missing

    @staticmethod
    def _by_name(store, text: str, shown: list) -> str:
        """A company/title match: the last list first, then what waits on
        them, then everything recent."""
        low = text.lower()

        def hit(row):
            return row and (low in (row.get("company") or "").lower()
                            or low in (row.get("title") or "").lower())
        for lid in shown:
            if hit(store.get_listing(lid)):
                return lid
        for sql in ("SELECT * FROM listings WHERE status IN "
                    "('awaiting_approval','needs_review','prepared') "
                    "ORDER BY discovered_at DESC",
                    "SELECT * FROM listings WHERE status='applied' "
                    "ORDER BY applied_at DESC LIMIT 300",
                    "SELECT * FROM listings WHERE status NOT IN "
                    "('filtered','deleted') ORDER BY discovered_at DESC "
                    "LIMIT 2000"):
            for row in store.conn.execute(sql):
                if hit(dict(row)):
                    return row["id"]
        return ""

    # ------------------------------------------------------------ waiting
    def pending_ids(self, store) -> list:
        """What waits on the person, oldest first (not archived)."""
        rows = store.conn.execute(
            "SELECT l.id FROM listings l LEFT JOIN applications a ON "
            "a.listing_id = l.id WHERE l.archived_at IS NULL AND ("
            "l.status = 'needs_review' OR (l.status IN "
            "('awaiting_approval','prepared') AND COALESCE(a.review_state,"
            "'pending') IN ('pending','changes_requested','failed','none'))) "
            "ORDER BY COALESCE(a.updated_at, l.discovered_at)")
        return [r[0] for r in rows]

    def why(self, cfg, store, listing: dict) -> str:
        """One line: why this one needs them."""
        lid = listing["id"]
        app = store.application(lid) or {}
        items = [i for i in store.review_items(lid, unresolved_only=True)
                 if i.get("kind") != "note"]
        flagged = [a for a in app.get("answers") or [] if a.get("flagged")]
        if listing.get("status") == "needs_review":
            if items:
                q = items[0].get("question") or ""
                more = f" (+{len(items) - 1} more)" if len(items) > 1 else ""
                return f"stuck on: {_cut(q, 60)}{more}"
            return _cut(listing.get("status_reason") or "needs you", 70)
        if app.get("review_state") == "changes_requested":
            return "being revised to your note"
        if app.get("review_state") == "failed":
            return "submit didn't go through — check it"
        bits = []
        if flagged:
            names = ", ".join(_cut(a.get("label"), 30) for a in flagged[:2])
            bits.append(f"check {len(flagged)} answer"
                        f"{'s' if len(flagged) > 1 else ''} ({names}"
                        + (", …" if len(flagged) > 2 else "") + ")")
        if items:
            bits.append(f"{len(items)} question{'s' if len(items) > 1 else ''}"
                        " for you")
        if not bits:
            try:
                from ajap import packet
                warm = packet.hold(cfg, store, listing)
                if warm.required:
                    bits.append("one of your first applications"
                                + (f" on {warm.site}" if getattr(warm, "site", "")
                                   else "") + " — needs your OK")
            except Exception:
                pass
        return "; ".join(bits) or "filled in, waiting for your OK"

    def pending(self, pid: str, remember: bool = True) -> str:
        """The list of what waits on them, each line headed by the job's
        number ("#2 Halberd — SWE — why"), the number every other text about
        it uses too. While a batch list is out its jobs stay on it (handled
        ones say so)."""
        from ajap import jobnums
        batch = {}
        state = getattr(self.host, "_state", None)
        if callable(state):
            batch = state(pid).get("batch") or {}
        with self.store(pid) as store:
            waiting = self.pending_ids(store)
            if batch.get("state") == "reviewing" and batch.get("ids"):
                ids = list(batch["ids"])
                ids += [l for l in waiting if l not in ids]
            else:
                ids = waiting
            if remember:
                self.remember(pid, "pending", ids[:LIST_MAX])
            if not waiting:
                return "Nothing is waiting on them."
            cfg = self.cfg(pid)
            shown = []
            for lid in ids[:LIST_MAX]:
                row = store.get_listing(lid) or {"id": lid}
                num = jobnums.number(store, lid, assign=lid in waiting)
                if num is None and lid not in waiting:
                    continue            # handled long ago: its number is gone
                why = (self.why(cfg, store, row) if lid in waiting
                       else "done — " + self._done(store, row))
                shown.append((num or 0, f"{_tagged(store, row)} — {why}"))
            lines = [line for _n, line in sorted(shown,
                                                 key=lambda x: x[0])]
        more = (f"\n(+{len(ids) - LIST_MAX} more)" if len(ids) > LIST_MAX
                else "")
        return "\n".join(lines) + more

    @staticmethod
    def _done(store, row: dict) -> str:
        if row.get("archived_at"):
            return "archived"
        app = store.application(row["id"]) or {}
        if app.get("review_state") in ("approved", "submitting"):
            return "approved, submitting"
        return {"applied": "submitted", "deleted": "deleted",
                "skipped": "skipped", "queued": "back in the queue"}.get(
            row.get("status"), row.get("status") or "?")

    # ------------------------------------------------------------ packets
    def send_packets(self, pid: str, refs) -> str:
        """Each job's review packet PDF (a submitted one's record, marked
        SUBMITTED), sent to them."""
        from ajap import packet
        cfg = self.cfg(pid)
        sent, problems = [], []
        with self.store(pid) as store:
            ids, missing = self.resolve(pid, refs, store)
            for lid in ids:
                listing = store.get_listing(lid)
                name = _tagged(store, listing, assign=False)
                if not store.application(lid) and \
                        listing.get("status") in WAITING:
                    store.save_application(lid)      # as the review page does
                if not store.application(lid):
                    problems.append(f"{name}: nothing filled yet, so no "
                                    "packet")
                    continue
                path = packet.write(cfg, store, lid)
                if not path:
                    problems.append(f"{name}: no packet")
                    continue
                ok, detail = self.hub.send_file(pid, path)
                (sent if ok else problems).append(
                    name if ok else f"{name}: not sent ({detail})")
        out = []
        if sent:
            out.append("Sent the PDF for: " + "; ".join(sent) + ".")
        out += problems
        if missing:
            out.append("Couldn't find: " + ", ".join(missing) + ".")
        return " ".join(out) or "Nothing to send."

    # ------------------------------------------------------------ actions
    def _apply(self, cfg, store, lid: str, action: str, edits: dict = None,
               note: str = "") -> str:
        from ajap import webreview
        app = store.application(lid) or store.save_application(lid)
        # The form as it stands (every answer, every Remember box), so an
        # action or one edit by text changes nothing else by the way.
        fields = webreview.untouched_form(app)
        fields["action"] = [action]
        for key, value in (edits or {}).items():
            fields[key] = [value]
        if note:
            fields["note"] = [note]
        return webreview.apply_action(cfg, store, app, fields)

    @staticmethod
    def _find_answer(app: dict, store, lid: str, field: str):
        """("a<i>" or "q<item id>", the label) for a field named loosely."""
        low = " ".join(str(field or "").lower().split())
        if not low:
            return None, ""
        best, score = None, 0.0
        import difflib
        words = set(re.findall(r"[a-z0-9]+", low)) - _FIELD_FILLER

        def match(label: str) -> float:
            label = " ".join(str(label or "").lower().split())
            if not label:
                return 0.0
            if low == label:
                return 1.0
            if low in label:
                return 0.9
            have = set(re.findall(r"[a-z0-9]+", label))
            if words and words <= have:
                return 0.85
            return difflib.SequenceMatcher(None, low, label).ratio()
        for i, a in enumerate(app.get("answers") or []):
            s = match(a.get("label"))
            if s > score:
                best, score = (f"a{i}", a.get("label")), s
        for item in store.review_items(lid, unresolved_only=True):
            s = match(item.get("question"))
            if s > score and item.get("kind") not in ("note", "blocker"):
                best, score = (f"q{item['id']}", item.get("question")), s
        return (best if score >= 0.55 else (None, ""))

    def edit(self, pid: str, ref, field: str, value: str) -> str:
        """Change one answer (or answer one open question) on a filled
        application — exactly what editing it on the review page does."""
        cfg = self.cfg(pid)
        with self.store(pid) as store:
            ids, _ = self.resolve(pid, [ref], store)
            if not ids:
                return f"Couldn't find the job {ref!r}."
            lid = ids[0]
            listing = store.get_listing(lid)
            app = store.application(lid) or {}
            if field.strip().lower() in ("cover letter", "cover_letter",
                                         "letter"):
                key, label = "cover_letter", "cover letter"
            else:
                key, label = self._find_answer(app, store, lid, field)
            if not key:
                labels = "; ".join(_cut(a.get("label"), 40)
                                   for a in (app.get("answers") or [])[:30])
                return (f"No field like {field!r} on {_label(listing)}. "
                        f"Its fields: {labels}")
            if key.startswith("q"):
                return self._answer_question(pid, store, listing,
                                             int(key[1:]), value)
            flash = self._apply(cfg, store, lid, "save", {key: value})
        if flash != "saved":
            return f"{_label(listing)}: not changed ({flash})."
        return (f"{_label(listing)}: {label!r} is now {_cut(value, 80)!r}"
                + ("" if key == "cover_letter" else
                   " (saved — refills and later forms asking this use it)")
                + ".")

    def _answer_question(self, pid, store, listing, item_id: int,
                         value: str) -> str:
        """An open question on a parked job, answered as the review page
        and a Q-code reply do (saved to memory, into the recap); once none
        is left the job carries on from its held tab."""
        from ajap import webreview
        lid = listing["id"]
        item = store.review_item(item_id)
        entry = webreview.answer_question(store, lid, item, value)
        if entry is not None:
            app = store.application(lid) or store.save_application(lid)
            store.save_application(lid, answers=webreview.merge_answer(
                list(app.get("answers") or []), entry))
        line = (f"{_label(listing)}: answered {_cut(item.get('question'), 60)!r}"
                f" with {_cut(value, 80)!r} (remembered for next time).")
        left = [i for i in store.review_items(lid, unresolved_only=True)
                if i.get("kind") not in ("note",)]
        if not left and listing.get("status") == "needs_review":
            ctl = self._ctl(pid, make=False)
            if ctl is not None and ctl.is_running:
                ctl.resume_application(lid)
                line += " Nothing else open — carrying on with it."
            else:
                line += (" Nothing else open — it carries on when the run "
                         "starts.")
        return line

    def act(self, pid: str, action: str, refs, note: str = "",
            outcome: str = "") -> str:
        """approve | request_changes | skip | delete | archive | unarchive |
        refill | mark_submitted | outcome — for each job named."""
        cfg = self.cfg(pid)
        lines = []
        with self.store(pid) as store:
            ids, missing = self.resolve(pid, refs, store)
            for lid in ids:
                listing = store.get_listing(lid) or {"id": lid}
                try:
                    line = self._act_one(pid, cfg, store, action, listing,
                                         note, outcome)
                except Exception as e:
                    log.warning("%s %s failed: %s", action, lid, e)
                    line = f"failed ({type(e).__name__}: {_cut(e, 80)})"
                lines.append(f"{_tagged(store, listing, assign=False)}: "
                             f"{line}")
        if missing:
            lines.append("Couldn't find: " + ", ".join(missing) + ".")
        tail = self.host.batch_check(pid) if hasattr(self.host,
                                                     "batch_check") else ""
        return "\n".join(lines + ([tail] if tail else [])) or "Nothing done."

    def _act_one(self, pid, cfg, store, action, listing, note, outcome) -> str:
        lid = listing["id"]
        ctl = self._ctl(pid)
        if action == "approve":
            flash = self._apply(cfg, store, lid, "approve")
            if flash == "approved" and ctl is not None:
                ctl.start_review_service()     # submitted between runs too
            return {"approved": "approved — submitting it now",
                    "locked": "can't be approved now (it isn't waiting for "
                              "approval)"}.get(flash, flash)
        if action == "request_changes":
            flash = self._apply(cfg, store, lid, "changes", note=note)
            if flash == "changes" and ctl is not None:
                ctl.start_review_service()
            if flash == "redo":
                # Stuck before its form was done: filled again from the
                # start, with the note as the walk's hint.
                self._close_tab(pid, listing)
                if ctl is not None and ctl.is_running:
                    ctl.run_now(lid)
                    return ("it was stuck, so it's being redone from the start "
                            "right now with your note as a hint — you'll get "
                            "the new packet")
                return ("it was stuck, so it's queued first to be redone with "
                        "your note as a hint when the run starts — you'll get "
                        "the new packet")
            return {"changes": "sent back to be revised to your note — "
                               "you'll get the new packet",
                    "need_note": "say what to change",
                    "locked": "already submitted, so it can't be changed"
                    }.get(flash, flash)
        if action == "skip":
            if listing.get("status") == "applied":
                return "already submitted — archive it instead"
            if ctl is not None:
                ctl.dismiss(lid)            # closes its tabs too
            else:
                store.set_status(lid, "skipped", reason="skipped by you")
                self._close_tab(pid, listing)
            return "skipped (won't be applied to)"
        if action == "delete":
            if listing.get("status") == "applied":
                return "already submitted — can't delete a sent one; archive it"
            self._close_tab(pid, listing)
            store.delete_application(lid)
            return "deleted (and it won't come back in the queue)"
        if action == "archive":
            # Stuck or waiting, it has a tab somewhere; given up on, it goes.
            self._close_tab(pid, listing)
            got = store.archive_listing(lid)
            return ("archived — kept in history, out of your lists"
                    if got else "not found")
        if action == "unarchive":
            got = store.unarchive_listing(lid)
            return f"back as {got}" if got else "wasn't archived"
        if action == "refill":
            if listing.get("status") == "applied":
                return "already submitted"
            store.set_status(lid, "queued", reason="re-fill asked by you")
            store.send_to_front(lid)
            if ctl is not None and ctl.is_running:
                ctl.run_now(lid)
                return "re-filling it next"
            return "queued at the front — it's re-filled when the run starts"
        if action == "mark_submitted":
            if ctl is not None:
                ctl.mark_submitted_by_user(lid)
            else:
                store.mark_submitted(lid, note="submitted by you")
            return "marked as submitted by you"
        if action == "outcome":
            from ajap.db import OUTCOMES
            value = str(outcome or "").strip().lower()
            if value in ("none", "clear"):
                value = ""
            if value not in OUTCOMES:
                return ("outcome must be one of: "
                        + ", ".join(o for o in OUTCOMES if o))
            store.set_outcome(lid, value)
            return f"outcome set to {value or '(none)'}"
        return f"unknown action {action!r}"

    def _close_tab(self, pid: str, listing: dict):
        """Close a job's tabs in the background browser — through its
        controller when there is one, else straight through the person's
        bridge (the extension closes them; AppleScript as a fallback)."""
        ctl = self._ctl(pid, make=False)
        try:
            if ctl is not None:
                ctl._close_tab(listing)
                return
            from ajap.controller import close_job_tabs
            crew = getattr(self.host, "_crew", None)
            bridge = (getattr(crew, "_bridges", None) or {}).get(pid)
            close_job_tabs(bridge, listing,
                           app=getattr(self.cfg(pid), "browser_app", None))
        except Exception as e:
            log.info("closing %s's tab failed: %s", listing.get("id"), e)

    def show(self, pid: str, ref) -> str:
        """One application in text: status, why, the fields worth checking."""
        cfg = self.cfg(pid)
        with self.store(pid) as store:
            ids, _ = self.resolve(pid, [ref], store)
            if not ids:
                return f"Couldn't find the job {ref!r}."
            listing = store.get_listing(ids[0])
            app = store.application(ids[0]) or {}
            lines = [f"{_tagged(store, listing)} — {listing.get('status')}"
                     + (f" (archived)" if listing.get("archived_at") else ""),
                     f"Why: {self.why(cfg, store, listing)}",
                     f"Link: {listing.get('url') or '-'}"]
            answers = app.get("answers") or []
            check = [a for a in answers if a.get("flagged")] or answers[:8]
            for a in check[:12]:
                lines.append(f"- {_cut(a.get('label'), 50)}: "
                             f"{_cut(a.get('value'), 80)}"
                             + (" [check]" if a.get("flagged") else ""))
            for item in store.review_items(ids[0], unresolved_only=True):
                if item.get("kind") != "note":
                    lines.append(f"- question: {_cut(item['question'], 80)}")
        return "\n".join(lines)

    # ------------------------------------------------------------ history
    def history(self, pid: str, search: str = "", archived=None,
                limit: int = 15) -> str:
        with self.store(pid) as store:
            rows = store.applied_history(search, limit=min(int(limit or 15),
                                                           LIST_MAX),
                                         archived=archived)
            self.remember(pid, "history", [r["id"] for r in rows])
            total = store.count_of_status("applied")
        if not rows:
            return "Nothing submitted yet." if not search else \
                f"Nothing submitted matches {search!r}."
        lines = [f"{i}. {_day(r.get('applied_at'))} — {_label(r)}"
                 + f" — {r.get('outcome') or 'no word yet'}"
                 + (" (archived)" if r.get("archived_at") else "")
                 for i, r in enumerate(rows, 1)]
        head = f"{total} submitted in all; newest first:"
        return head + "\n" + "\n".join(lines)

    # ------------------------------------------------------------ queue
    def queue(self, pid: str, search: str = "", limit: int = 10) -> str:
        cfg = self.cfg(pid)
        with self.store(pid) as store:
            if search:
                rows = [dict(r) for r in store.queue_page(search=search,
                                                          limit=LIST_MAX)]
            else:
                rows = store.queued_in_order(min(int(limit or 10), LIST_MAX),
                                             order=cfg)
            total = store.counts().get("queued", 0)
            self.remember(pid, "queue", [r["id"] for r in rows])
        if not rows:
            return f"Queue: {total} queued; nothing matches." if search else \
                "The queue is empty."
        return (f"Queue: {total:,} queued. " + ("Matching:" if search else
                                                "Next up:") + "\n"
                + "\n".join(f"{i}. {_label(r)}" + (f" ({r['location']})"
                                                   if r.get("location") else "")
                            for i, r in enumerate(rows, 1)))

    def queue_edit(self, pid: str, action: str, refs=(), url: str = "") -> str:
        from ajap import queueops
        one = self._one(pid)
        cfg = self.cfg(pid)
        if action == "add":
            urls = [u for u in re.split(r"\s+", url or "") if u.startswith(
                "http")]
            if not urls:
                return "Give me the posting link(s)."
            n = queueops.add_links(one, urls, cfg=cfg)
            return f"Added {n} to the front of the queue." if n else \
                "Nothing added (already there or already applied)."
        with self.store(pid) as store:
            ids, missing = self.resolve(pid, refs, store)
            names = {lid: _label(store.get_listing(lid) or {"id": lid})
                     for lid in ids}
            if action == "unskip":
                done = [names[l] for l in ids
                        if (store.get_listing(l) or {}).get("status")
                        == "skipped" and store.toggle_skip(l) == "queued"]
                out = ("Back in the queue: " + "; ".join(done)) if done else \
                    "None of those were skipped."
                return out + (f" Couldn't find: {', '.join(missing)}."
                              if missing else "")
        if not ids:
            return "Couldn't find: " + ", ".join(missing or ["that"]) + "."
        if action in ("skip", "remove"):
            queueops.remove(one, ids)
            verb = "Removed from the queue"
        elif action == "to_front":
            for lid in reversed(ids):
                queueops.send_to_front(one, lid)
            verb = "Moved to the front"
        elif action == "to_back":
            queueops.send_to_back(one, ids, cfg=cfg)
            verb = "Moved to the back"
        elif action in ("up", "down"):
            for lid in ids:
                queueops.move(one, lid, -1 if action == "up" else 1, cfg=cfg)
            verb = f"Moved {action}"
        elif action == "run_now":
            for lid in reversed(ids):
                queueops.send_to_front(one, lid)
            ctl = self._ctl(pid, make=False)
            if ctl is not None and ctl.is_running:
                for lid in ids:
                    ctl.run_now(lid)
                verb = "Running next"
            else:
                verb = "At the front (runs first when started)"
        else:
            return f"Unknown queue action {action!r}."
        return (f"{verb}: " + "; ".join(names[l] for l in ids) + "."
                + (f" Couldn't find: {', '.join(missing)}." if missing else ""))

    # ------------------------------------------------------------ discovery
    def find_jobs(self, pid: str, on_done=None) -> str:
        """A discovery cycle now, for this person, in the background."""
        running = getattr(self, "_finding", None)
        if running is not None and running.is_alive():
            return "A job search is already running."
        household = self._one(pid)
        shared = self.host.household.shared_config()

        def work():
            from ajap.sources import Poller
            try:
                got = Poller(cfg=shared, household=household) \
                    .poll_household(household).get(pid) or {}
                line = (f"Job search done: {got.get('new_queued', 0)} new "
                        f"queued, {got.get('new_filtered', 0)} filtered out"
                        + (f", {len(got.get('errors') or [])} source errors"
                           if got.get("errors") else "") + ".")
            except Exception as e:
                log.warning("job search failed: %s", e)
                line = f"Job search failed: {_cut(e, 120)}"
            if on_done:
                on_done(line)
        self._finding = threading.Thread(target=work, daemon=True,
                                         name=f"donna-find-{pid}")
        self._finding.start()
        return "Searching the job boards now (takes a few minutes)."

    # ------------------------------------------------------------ settings
    def settings(self, pid: str) -> str:
        cfg = self.cfg(pid)
        lines = []
        for key, what in {**SHARED_SETTINGS, **PERSON_SETTINGS}.items():
            value = getattr(cfg, key, None)
            if _SECRET_KEY.search(key):
                value = "(set)" if value else "(not set)"
            if isinstance(value, list):
                value = ", ".join(map(str, value)) or "(none)"
            lines.append(f"{key} = {value}   ({what})")
        return "\n".join(lines)

    @staticmethod
    def _coerce(current, value: str):
        text = str(value).strip()
        if isinstance(current, bool):
            low = text.lower()
            if low in ("on", "true", "yes", "1", "enable", "enabled"):
                return True
            if low in ("off", "false", "no", "0", "disable", "disabled"):
                return False
            raise ValueError(f"{text!r} isn't on/off")
        if isinstance(current, int):
            return int(float(text))
        if isinstance(current, float):
            return float(text)
        if isinstance(current, list):
            items = [x.strip() for x in re.split(r"[,\n;]", text) if x.strip()]
            if text.startswith(("+", "-")) and all(
                    x[0] in "+-" for x in items):
                out = list(current)
                for x in items:
                    word = x[1:].strip()
                    if x[0] == "+" and word not in out:
                        out.append(word)
                    elif x[0] == "-":
                        out = [o for o in out if o.lower() != word.lower()]
                return out
            return items
        return text

    def set_setting(self, pid: str, key: str, value) -> str:
        key = str(key or "").strip()
        from ajap import config, people
        if key in PERSON_SETTINGS:
            household = people.Household.load()
            person = household.require(pid)
            old = getattr(person, key)
            new = self._coerce(old, value)
            setattr(person, key, new)
            household.save()
        elif key in SHARED_SETTINGS:
            shared = config.AppConfig.load()
            old = getattr(shared, key)
            new = self._coerce(old, value)
            if key == "submit_mode" and new not in ("manual", "auto"):
                return "submit_mode is manual or auto."
            setattr(shared, key, new)
            shared.write()
        else:
            return (f"{key!r} isn't a setting I can change. I can change: "
                    + ", ".join(list(SHARED_SETTINGS) + list(PERSON_SETTINGS)))
        self.host.reload_config()
        reset = getattr(self.hub, "_ajap_cfgs", None)
        if isinstance(reset, dict):
            reset.clear()
        out = f"{key}: {old!r} -> {new!r}."
        if _SECRET_KEY.search(key):
            out = f"{key}: saved."
        if key in ("inbox_enabled", "imap_password", "imap_user"):
            out += " " + self._inbox_check(pid)
        if key in SHARED_SETTINGS:
            out += " (Shared: applies to everyone.)"
        if key in FILTER_SETTINGS:
            out += " " + self.reapply_filters()
        return out

    def _inbox_check(self, pid: str) -> str:
        """Whether AJAP can open this person's inbox with what is set."""
        from ajap import inbox
        cfg = self.cfg(pid)
        if not getattr(cfg, "inbox_enabled", False):
            return "(Inbox reading is off: set inbox_enabled on.)"
        box = inbox.from_config(cfg)
        if box is None:
            return "(Inbox reading is on but has no app password yet.)"
        why = box.check()
        return (f"(Couldn't open the inbox: {why})" if why
                else f"(Inbox {box.user} opens fine.)")

    def reapply_filters(self) -> str:
        from ajap.sources import reclassify_existing
        parts = []
        for pid in self.host.people():
            try:
                with self.store(pid) as store:
                    got = reclassify_existing(store, self.cfg(pid)) or {}
                parts.append(f"{self.person(pid).name}: " + ", ".join(
                    f"{v} {k.replace('_', ' ')}" for k, v in got.items()))
            except Exception as e:
                parts.append(f"{pid}: filters not re-applied ({e})")
        return "Filters re-applied — " + "; ".join(parts) + "."

    # ------------------------------------------------------------ profile
    def profile(self, pid: str, key: str = "") -> str:
        with self.store(pid) as store:
            prof = store.profile_all() or {}
        if key:
            hits = {k: v for k, v in prof.items() if key.lower() in k.lower()}
            prof = hits or {}
        if not prof:
            return f"No profile field like {key!r}." if key else \
                "Their profile is empty."
        return "\n".join(f"{k} = " + ("(hidden)" if _SECRET_KEY.search(k)
                                      else _cut(v, 120))
                         for k, v in sorted(prof.items()))

    def set_profile(self, pid: str, values: dict) -> str:
        values = {str(k).strip(): str(v) for k, v in (values or {}).items()
                  if str(k).strip()}
        if not values:
            return "Nothing to change."
        with self.store(pid) as store:
            store.profile_set_many(values)
        return "Profile updated: " + ", ".join(
            f"{k} = {_cut(v, 60)!r}" for k, v in values.items()) + "."

    # ------------------------------------------------------------ answers
    def answers(self, pid: str, search: str = "") -> str:
        with self.store(pid) as store:
            rows = store.qa_all()
        if search:
            rows = [r for r in rows if search.lower() in
                    (r["question"] + " " + r["answer"]).lower()]
        if not rows:
            return "No saved answers" + (f" matching {search!r}." if search
                                         else " yet.")
        return f"{len(rows)} saved answer(s):\n" + "\n".join(
            f"{i}. {_cut(r['question'], 70)} -> {_cut(r['answer'], 90)}"
            for i, r in enumerate(rows[:LIST_MAX], 1))

    def set_answer(self, pid: str, question: str, answer: str) -> str:
        if not str(question or "").strip():
            return "Which question?"
        with self.store(pid) as store:
            store.qa_save(question.strip(), str(answer or "").strip())
        return f"Saved: {_cut(question, 60)!r} -> {_cut(answer, 80)!r}."

    def delete_answer(self, pid: str, question: str) -> str:
        with self.store(pid) as store:
            rows = store.qa_all()
            low = str(question or "").lower().strip()
            hit = next((r for r in rows if r["question"].lower() == low), None) \
                or next((r for r in rows if low and low in
                         r["question"].lower()), None)
            if hit is None:
                return f"No saved answer like {question!r}."
            store.qa_delete(hit["question"])
        return f"Forgot the saved answer to {_cut(hit['question'], 70)!r}."

    # ------------------------------------------------------------ documents
    def docs(self, pid: str) -> str:
        from ajap import knowledge
        with self.store(pid) as store:
            rows = knowledge.documents(store)
        if not rows:
            return "No extra-context documents."
        return "\n".join(f"{i}. {r.get('label') or r.get('path')}"
                         for i, r in enumerate(rows, 1))

    def add_doc(self, pid: str, path: str) -> str:
        from ajap import knowledge
        import os
        path = os.path.expanduser(str(path or "").strip())
        if not os.path.isfile(path):
            return f"No file at {path!r}."
        with self.store(pid) as store:
            doc = knowledge.add(self.cfg(pid), store, path)
        return f"Added {doc.get('label') or os.path.basename(path)} as " \
               "context for their answers."

    def remove_doc(self, pid: str, ident) -> str:
        from ajap import knowledge
        with self.store(pid) as store:
            rows = knowledge.documents(store)
            text = str(ident or "").strip()
            if re.fullmatch(r"\d+", text) and 1 <= int(text) <= len(rows):
                ident = rows[int(text) - 1].get("path")
            else:
                hit = next((r for r in rows if text.lower() in
                            str(r.get("label") or r.get("path")).lower()),
                           None)
                ident = hit.get("path") if hit else text
            got = knowledge.remove(self.cfg(pid), store, ident)
        return "Removed." if got else f"No document like {text!r}."
