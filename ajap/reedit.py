"""Writing your review edits into a held application, on whichever page they are.

A held tab waits on the form's last page. An edit to a field there is one
fill; an edit to a field on page one is a round trip: Back to the page that
holds it, find the field again, fill it, check it stuck, then Next forward to
the last page — never pressing Submit on the way — and check that the edits
survived before the controller presses Submit.

Two facts shape how that is done:

  * **Fields are found by label.** A field's index is only good for one render
    of one page; showing the page again renumbers it. The index recorded in the
    recap only breaks a tie between fields that share a label.
  * **Pages are recognised by what is on them.** The fill numbered pages as it
    walked; coming back, a page is identified by the labels of the answers
    recorded on it. That works for one-URL wizards and multi-URL forms alike.

Anything unexpected — a page that is not recognised, a value that did not
stick, a Next that went nowhere, a review step showing something else — ends
the trip with a precise reason, and the controller does not submit.
"""
from __future__ import annotations


import re
import time

from . import flow
from .deterministic import needs_writing

# How long a page gets to change after a Back or Next, beyond page_load_secs.
CHANGE_WAIT_SECS = 12.0
_POLL = 0.5


def label_key(label) -> str:
    """A label as it compares between renders: no required markers, case,
    punctuation or spacing."""
    text = re.sub(r"\(required\)|\*", " ", str(label or ""), flags=re.I)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def value_stuck(expected: str, shown: str, kind: str = "") -> bool:
    """Whether the page shows the value that was written.

    Forms reformat what they are given: a phone number gains punctuation, a
    location picker shows "Springfield, Illinois, United States" for "Springfield". So: equal once normalized, the same digits, or one containing
    the other.
    """
    if kind == "file":
        return bool((shown or "").strip())
    want, got = label_key(expected), label_key(shown)
    if want == got:
        return True
    if not want or not got:
        return False
    digits = re.sub(r"\D", "", expected or ""), re.sub(r"\D", "", shown or "")
    if len(digits[0]) >= 7 and digits[0] == digits[1]:
        return True
    return want in got or got in want


class Edit:
    """One answer to write: where it was recorded, and the value to put there."""

    def __init__(self, answer: dict, value: str, page: int):
        where = answer.get("field") or {}
        self.answer = answer
        self.label = answer.get("label") or ""
        self.value = value
        self.page = page
        self.index = where.get("index")
        self.kind = where.get("kind") or ""
        self.url = where.get("url") or ""

    def __repr__(self):
        return f"Edit({self.label!r}, page {self.page})"


def pending_edits(answers: list, letter: str = "") -> list:
    """The answers approval must write: edited in review, revised on request,
    or a cover letter whose text changed since it went in."""
    pages = [(a.get("field") or {}).get("page") or 0 for a in answers]
    last = max(pages) if pages else 0
    edits = []
    for answer in answers:
        if answer.get("source") == "cover_letter":
            if not letter or letter == answer.get("value"):
                continue
            value = letter
        elif needs_writing(answer):
            value = answer.get("value") or ""
        else:
            continue
        # Recorded before answers carried a page: it was on the page held open.
        page = (answer.get("field") or {}).get("page") or last
        edits.append(Edit(answer, value, page))
    return edits


class ReEditor:
    """One trip through a held form. `run()` returns "" when every edit is in
    and the tab is back on its final page, or why not.

    bridge:   the command channel to the held tab (armed for this job).
    answers:  the recorded recap, with your edits in it.
    wait:     wait(secs) — sleeps, returning early on Stop.
    halted:   halted() -> bool — Stop was pressed.
    reattach: reattach(index, text) -> bool — puts a cover letter file in.
    """

    def __init__(self, bridge, answers: list, letter: str = "", wait=None,
                 halted=None, reattach=None, page_load_secs: float = 3.0,
                 max_pages: int = 8):
        self.bridge = bridge
        self.edits = pending_edits(answers, letter)
        self.wait = wait or (lambda secs: None)
        self.halted = halted or (lambda: False)
        self.reattach = reattach
        self.page_load_secs = float(page_load_secs)
        self.max_pages = int(max_pages)
        self.pages = {}                      # page -> labels recorded on it
        for answer in answers:
            where = answer.get("field") or {}
            if where.get("page") and answer.get("label") \
                    and where.get("index") is not None:
                self.pages.setdefault(where["page"], set()).add(
                    label_key(answer["label"]))
        self.log: list = []                  # what the trip did, for the event log

    # ------------------------------------------------------------------ run

    def run(self) -> str:
        if not self.edits:
            return ""
        form = self._read()
        if form is None:
            return "the held tab did not answer"
        start_print = _fingerprint(form)
        here = self.identify(form)
        target = min(e.page for e in self.edits)

        problem, form, here = self._back_to(target, form, here)
        if problem:
            return problem

        written = set()
        for _ in range(self.max_pages + 1):
            if self.halted():
                return "stopped before your edits were in"
            if here is not None:
                problem = self._write_page(here)
                if problem:
                    return problem
                written.add(here)
            state = self._state()
            if state is None:
                return "the tab stopped answering on the way to the final page"
            decision = flow.decide(state)
            if decision.intent == flow.STOP and decision.final:
                break
            if decision.intent != flow.CLICK or not flow.is_safe_to_click(decision.label):
                return ("could not walk back to the final page: "
                        f"{decision.reason or 'no way forward'}")
            clicked = self.bridge.run_command(
                "click_control", {"label": decision.label}, timeout=30.0) or {}
            if not clicked.get("clicked"):
                return (f"could not press {decision.label!r} on the way back to "
                        "the final page")
            self.log.append(f"pressed {decision.label!r}")
            form = self._read_changed(_fingerprint(form))
            if form is None:
                return f"the page did not change after pressing {decision.label!r}"
            ahead = self.identify(form)
            if ahead is not None and here is not None and ahead <= here:
                return (f"pressing {decision.label!r} went to page {ahead}, not "
                        f"past page {here}")
            here = ahead
        else:
            return "never got back to the final page"

        missing = [e for e in self.edits if e.page not in written]
        if missing:
            return (f"never reached the page with {missing[0].label!r} "
                    f"(page {missing[0].page})")
        final = self._read()
        if final is None or _fingerprint(final)[1] != start_print[1]:
            return ("the form's last page is not the page it was held on — "
                    "check the tab")
        return self.check_review()

    # --------------------------------------------------------------- back

    def _back_to(self, target: int, form: dict, here):
        """Step back until the page recorded as `target` is showing.
        Returns (problem, form, page)."""
        for _ in range(self.max_pages + 1):
            if here == target:
                return "", form, here
            if here is not None and here < target:
                return (f"went back past page {target} (now on page {here})",
                        form, here)
            if self.halted():
                return "stopped before your edits were in", form, here
            problem = self._go_back(form, target)
            if problem:
                return problem, form, here
            changed = self._read_changed(_fingerprint(form))
            if changed is None:
                return "the page did not change after going back", form, here
            form, here = changed, self.identify(changed)
        return f"could not get back to page {target}", form, here

    def _go_back(self, form: dict, target: int) -> str:
        state = self._state() or {}
        label = flow.back_control(state)
        tried = ""
        if label and flow.is_safe_to_go_back(label):
            done = self.bridge.run_command("go_back", {"label": label},
                                           timeout=30.0) or {}
            if done.get("clicked"):
                self.log.append(f"pressed {label!r}")
                return ""
            tried = done.get("error") or f"{label!r} did not respond"
        # A form whose pages are separate URLs can be stepped back through with
        # the browser's history; on a one-URL form that would leave the form.
        page_urls = {e.url for e in self.edits if e.page == target and e.url}
        here_url = (form.get("url") or state.get("url") or "")
        if page_urls and here_url and here_url not in page_urls:
            done = self.bridge.run_command("go_back", {"history": True},
                                           timeout=30.0) or {}
            if done.get("clicked"):
                self.log.append("went back in the browser history")
                return ""
            tried = done.get("error") or tried
        return ("could not go back to the earlier page of the form"
                + (f" ({tried})" if tried else " (no Back button)"))

    # -------------------------------------------------------------- writing

    def _write_page(self, page: int) -> str:
        """Write, then re-read and check, every edit that lives on `page`."""
        edits = [e for e in self.edits if e.page == page]
        if not edits:
            return ""
        form = self._read()
        if form is None:
            return f"page {page} stopped answering"
        for edit in edits:
            field = self.find(edit, form.get("fields") or [])
            if field is None:
                return f"could not find {edit.label!r} on page {page} of the form"
            if edit.kind == "file":
                if self.reattach is None or not self.reattach(field["idx"], edit.value):
                    return "could not attach the cover letter"
            else:
                done = self.bridge.run_command(
                    "fill_field", {"index": field["idx"], "value": edit.value},
                    timeout=45.0) or {}
                if not done.get("applied"):
                    detail = done.get("detail") or "the page refused it"
                    return f"could not apply your change to {edit.label!r}: {detail}"
            self.log.append(f"wrote {edit.label!r} on page {page}")
        check = self._read()
        if check is None:
            return f"page {page} stopped answering"
        for edit in edits:
            field = self.find(edit, check.get("fields") or [])
            shown = (field or {}).get("value") or ""
            if field is None or not value_stuck(edit.value, shown, edit.kind):
                return (f"your change to {edit.label!r} did not stick (the page "
                        f"shows {shown!r})")
            edit.answer["value"] = edit.value
            edit.answer.pop("revised", None)
        return ""

    @staticmethod
    def find(edit: Edit, fields: list):
        """The field an edit belongs to: the one with its label, or — when
        several share it — the one at its recorded index."""
        same = [f for f in fields if label_key(f.get("label")) == label_key(edit.label)]
        if len(same) == 1:
            return same[0]
        return next((f for f in same if f.get("idx") == edit.index), None)

    # ------------------------------------------------------------- checking

    def identify(self, form: dict):
        """Which recorded page this is: the one sharing the most labels with
        it, or None (no overlap, or a tie)."""
        here = {label_key(f.get("label")) for f in form.get("fields") or []
                if f.get("label")}
        scores = {page: len(here & labels) for page, labels in self.pages.items()}
        best = max(scores.values(), default=0)
        if not best:
            return None
        winners = [page for page, score in scores.items() if score == best]
        return winners[0] if len(winners) == 1 else None

    def check_review(self) -> str:
        """On a final "Review" step that lists the answers, every edit must be
        listed with its new value. Edits the page does not list pass: they
        were checked on their own page — as were those on this page, whose
        label is followed by the next question rather than by a value."""
        text = (self.bridge.run_command("page_text", {}, timeout=20.0) or {}).get("text") or ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        keys = [label_key(line) for line in lines]
        on_page = {label_key(f.get("label"))
                   for f in (self._read() or {}).get("fields") or []}
        for edit in self.edits:
            if edit.kind == "file" or label_key(edit.label) in on_page:
                continue
            key = label_key(edit.label)
            for pos, line_key in enumerate(keys[:-1]):
                if line_key == key and not value_stuck(edit.value, lines[pos + 1]):
                    return (f"the review step shows {lines[pos + 1]!r} for "
                            f"{edit.label!r}, not your edit {edit.value!r}")
        return ""

    # ------------------------------------------------------------- plumbing

    def _state(self):
        return self._ask("page_state")

    def _read(self):
        return self._ask("read_form")

    def _ask(self, name: str):
        for _ in range(3):
            answer = self.bridge.run_command(name, {}, timeout=10.0)
            if answer and not answer.get("error"):
                return answer
            if self.halted():
                return None
            self.wait(_POLL)
        return None

    def _read_changed(self, before: tuple):
        """read_form once the page is no longer `before`, or None."""
        self.wait(self.page_load_secs)
        # A wall-clock deadline: each read_form can itself block for seconds
        # on a silent tab, so counting only the poll sleeps would stretch this.
        deadline = time.monotonic() + CHANGE_WAIT_SECS
        while time.monotonic() < deadline and not self.halted():
            form = self.bridge.run_command(
                "read_form", {},
                timeout=max(1.0, min(10.0, deadline - time.monotonic())))
            if form and not form.get("error") and _fingerprint(form) != before:
                return form
            self.wait(_POLL)
        return None


def _fingerprint(form: dict) -> tuple:
    """(url, labels) — a one-URL wizard changes only its labels."""
    return (form.get("url") or "",
            tuple(label_key(f.get("label")) for f in form.get("fields") or []))
