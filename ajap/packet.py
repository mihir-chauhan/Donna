"""The review packet: one PDF with everything in an application, for a phone.

Whenever an application waits on its person — `awaiting_approval` (filled,
waiting for an OK) or `needs_review` (stopped mid-form for them) — a packet is
written and texted to that person as an iMessage attachment, beside the short
recap text. It holds:

  * who / which job / posting link / date / status / submit mode, and whether
    this one needs the person's approval because it is one of their first
    `approval_warmup_count` applications;
  * a checklist of everything that needs them (flagged answers, AI-written
    text, closest-match dropdown picks, empty required fields, form errors,
    open questions, sign-in steps), each also tagged REVIEW where it appears;
  * every field AJAP filled, in form order, grouped by page, with the value
    and where it came from (profile / saved answer / AI-written / closest
    match / your reply ...);
  * the documents uploaded, the full cover letter (and how it went in);
  * the job's number and reply forms ("approve 2", "2a <answer>",
    "2 <code>") and the review-page link.

The PDF is drawn here, in pure Python (the same minimal writer as
coverletter.render_pdf: Helvetica, WinAnsi), so nothing opens a window or
needs a browser. The page is narrow (420 x 720 pt) with 12 pt text, so it
reads without zooming on a phone.

Sending is ungated: the packet only ever goes to the person the application
belongs to (their own Messages handle), never to anyone else. One packet is
texted per change — the content's fingerprint is remembered per application
(meta table) and an unchanged packet is not sent again; a changed one (a
revision, a re-edit, a new state) is.

The first-N rule (`warmup`) lives here too, because the controller, the recap
and the packet all need to say the same thing: a person's first N
applications (default 5) always wait for their explicit approval, even with
submit_mode "auto".
"""
from __future__ import annotations

import datetime
import glob
import hashlib
import json
import logging
import os
import re
import time

from . import config
from .coverletter import _full_name, _pdf_string, _width, _winansi, _wrap

log = logging.getLogger("ajap.packet")

DEFAULT_WARMUP = 5
# Never printed in a packet, whatever a form called it.
_SECRET_RE = re.compile(r"pass(word|code|phrase)|\bpin\b|security answer",
                        re.I)
META_SENT = "packet_sent:"          # + listing id -> fingerprint last texted

SOURCE_LABELS = {"profile": "Profile", "qa": "Saved answer",
                 "model": "AI-written", "closest": "Closest match",
                 "cover_letter": "Cover letter", "account": "Account",
                 "page": "Already on the page",
                 "user": "Your reply / edit"}
STATUS_LABELS = {"awaiting_approval": "Filled - waiting for your approval",
                 "needs_review": "Paused - needs you before it can go on",
                 "prepared": "Filled - deciding whether to submit",
                 "applied": "Submitted", "skipped": "Skipped",
                 "failed": "Failed", "queued": "Queued",
                 "applying": "Being filled now"}


# ------------------------------------------------------------ first N rule

class Warmup:
    """Whether this person is still in their first-N approvals."""

    def __init__(self, total: int, approved: int):
        self.total = max(0, int(total))
        self.approved = max(0, int(approved))

    @property
    def required(self) -> bool:
        return self.approved < self.total

    @property
    def nth(self) -> int:
        """Which of the first N the next approval is (1-based)."""
        return min(self.approved + 1, self.total)

    def line(self) -> str:
        if not self.required:
            return ""
        return (f"Approval required: {self.nth} of first {self.total} "
                f"({self.approved} approved so far)")


def warmup_total(cfg) -> int:
    try:
        return max(0, int(getattr(cfg, "approval_warmup_count",
                                  DEFAULT_WARMUP)))
    except (TypeError, ValueError):
        return DEFAULT_WARMUP


def approved_count(store) -> int:
    """Applications this person approved that were then submitted. The store
    is the person's own database, so this is per person."""
    return store.conn.execute(
        "SELECT COUNT(*) FROM applications WHERE review_state='submitted' "
        "AND approved_at IS NOT NULL").fetchone()[0]


def warmup(cfg, store) -> Warmup:
    return Warmup(warmup_total(cfg), approved_count(store))


# store.meta key (+ listing id): the ATS the application was actually filled
# on, which for a board posting (LinkedIn -> Workday) is not in its URL.
ATS_KEY = "ats:"


class PortalWarmup(Warmup):
    """The first N on one kind of portal (Workday, iCIMS, Taleo...)."""

    def __init__(self, total: int, approved: int, site: str):
        super().__init__(total, approved)
        self.site = site

    def line(self) -> str:
        if not self.required:
            return ""
        return (f"Approval required: {self.nth} of first {self.total} on "
                f"{self.site} ({self.approved} approved so far)")


def site_kind(store, listing: dict, url: str = "") -> str:
    """The ATS this application is on: where it was filled (recorded by the
    controller), else what its links say."""
    from . import ats
    try:
        known = store.meta_get(ATS_KEY + str(listing.get("id") or ""), "")
    except Exception:
        known = ""
    return known or ats.vendor(url, listing.get("url"), listing.get("board_url"))


def portal_warmup(cfg, store, listing: dict, url: str = ""):
    """The first-N rule for portal-style sites, or None when this
    application is not on one (or the rule is off). Each kind of portal has
    its own count: five Workday approvals say nothing about Taleo."""
    from . import ats
    try:
        total = max(0, int(getattr(cfg, "portal_warmup_count", DEFAULT_WARMUP)))
    except (TypeError, ValueError):
        total = DEFAULT_WARMUP
    kind = site_kind(store, listing, url)
    if not total or not ats.is_portal(kind):
        return None
    rows = store.conn.execute(
        "SELECT a.listing_id AS id, l.url AS url, l.board_url AS board_url "
        "FROM applications a JOIN listings l ON l.id = a.listing_id "
        "WHERE a.review_state='submitted' AND a.approved_at IS NOT NULL").fetchall()
    approved = sum(1 for r in rows if site_kind(store, dict(r)) == kind)
    return PortalWarmup(total, approved, ats.label(kind))


def hold(cfg, store, listing: dict, url: str = "") -> Warmup:
    """The first-N rule that applies to this application: the person's own
    first N, else the first N on its kind of portal."""
    general = warmup(cfg, store)
    if general.required:
        return general
    portal = portal_warmup(cfg, store, listing or {}, url)
    return portal if portal is not None and portal.required else general


# ------------------------------------------------------------ the content

def _review_reason(answer: dict) -> str:
    """Why an answer needs the person, or "" when it does not."""
    source = answer.get("source") or ""
    value = str(answer.get("value") or "").strip()
    if answer.get("required") and not value:
        return "Required but empty"
    if not answer.get("flagged"):
        return ""
    if source == "model":
        return ("AI-written, revised to your note - check it"
                if answer.get("revised") else "AI-written - check it")
    if source == "closest":
        return "Closest dropdown match - check it is right"
    if source == "cover_letter":
        return "Cover letter written for this job - read it"
    return "Flagged - check it"


def _page_of(answer: dict):
    field = answer.get("field")
    page = field.get("page") if isinstance(field, dict) else None
    try:
        return int(page) if page is not None else None
    except (TypeError, ValueError):
        return None


def _is_file(answer: dict) -> bool:
    field = answer.get("field")
    return (isinstance(field, dict) and field.get("kind") == "file") \
        or answer.get("type") == "file"


def _codes(cfg, store, listing_id: str, status: str, app: dict) -> dict:
    """The reply codes that apply: approve, per question, per sign-in step.
    Only when replies by Messages are on for this person."""
    out = {"approve": "", "questions": {}, "auth": {}}
    try:
        from . import replies
        if not replies.enabled(cfg):
            return out
        rows = store.conn.execute(
            "SELECT * FROM msg_items WHERE listing_id=?", (listing_id,)
        ).fetchall()
        for row in rows:
            row = dict(row)
            if row["kind"] == "Q" and row["state"] in ("sent", "pending"):
                out["questions"][row["ref"]] = row
            elif row["kind"] == "C" and row["state"] == "sent":
                out["auth"][str(row["ref"])] = replies.code(row, store)
        if status == "awaiting_approval" and \
                (app.get("review_state") or "") in replies.EDITABLE:
            out["approve"] = replies.code(
                replies.item_code(store, "A", listing_id), store)
    except Exception as e:           # codes are help, never a failed packet
        log.info("no reply codes in the packet: %s", type(e).__name__)
    return out


def build(cfg, store, listing_id: str) -> dict | None:
    """Everything the packet shows, as plain data (None without a record)."""
    listing = store.get_listing(listing_id)
    if not listing:
        return None
    # A job that got stuck before filling anything has no application row
    # yet; its packet (why it stopped, the steps, the last picture) is the
    # one that matters most.
    app = store.application(listing_id) or {}
    from . import remoteauth, replies
    status = listing.get("status") or ""
    answers = list(app.get("answers") or [])
    items = store.review_items(listing_id, unresolved_only=True)
    codes = _codes(cfg, store, listing_id, status, app)
    from . import jobnums
    job = None if status == "applied" else jobnums.number(store, listing_id)
    profile = {}
    try:
        profile = store.profile_all()
    except Exception:
        pass
    person = (getattr(cfg, "person_name", "") or _full_name(profile)
              or getattr(cfg, "person_id", "") or "you")

    needs = []          # the checklist at the top
    pages = []          # [(page number or None, [field dicts])]
    documents = []
    letter_how = []
    by_page = {}
    order = []
    for answer in answers:
        label = str(answer.get("label") or "(unlabelled field)")
        value = str(answer.get("value") or "")
        if _SECRET_RE.search(label) or answer.get("type") == "password":
            value = "(hidden)" if value else ""
        source = str(answer.get("source") or "")
        reason = _review_reason(answer)
        is_file = _is_file(answer)
        is_letter = source == "cover_letter"
        entry = {"label": label, "value": value,
                 "source": SOURCE_LABELS.get(source, source or "unknown"),
                 "required": bool(answer.get("required")),
                 "review": reason, "note": str(answer.get("note") or ""),
                 "is_file": is_file, "is_letter": is_letter}
        if is_letter:
            name = ""
            if is_file:
                try:
                    from . import coverletter
                    path = coverletter.file_path(
                        listing_id, getattr(store, "data_dir", None) or None)
                    name = os.path.basename(path) if path else ""
                except Exception:
                    name = ""
                letter_how.append(f"Attached as a file"
                                  + (f" ({name})" if name else "")
                                  + f" to \"{label}\"")
                documents.append({"label": label,
                                  "name": name or "cover letter PDF"})
                entry["value"] = (f"{name or 'Cover letter PDF'} - full text "
                                  "under Cover letter below")
            else:
                letter_how.append(f"Pasted into the text box \"{label}\"")
                entry["value"] = "(the cover letter - full text below)"
        elif is_file:
            documents.append({"label": label, "name": value or "attached"})
        if reason:
            needs.append({"kind": "answer", "text": label, "detail": reason})
        page = _page_of(answer)
        if page not in by_page:
            by_page[page] = []
            order.append(page)
        by_page[page].append(entry)
    known = sorted(p for p in order if p is not None)
    pages = [(p, by_page[p]) for p in known]
    if None in by_page:
        pages.append((None, by_page[None]))

    questions, auth, blockers, notes = [], [], [], []
    for item in items:
        kind = item.get("kind") or "question"
        if kind in remoteauth.AUTH_KINDS:
            code = codes["auth"].get(str(item.get("id")), "")
            entry = {"title": remoteauth.TITLES.get(kind, "Sign-in step"),
                     "detail": str(item.get("question") or ""),
                     "context": str(item.get("context") or ""),
                     "code": code, "kind": kind}
            auth.append(entry)
            needs.append({"kind": "auth", "text": entry["title"],
                          "detail": entry["detail"]})
        elif kind == "blocker":
            entry = {"text": str(item.get("question") or ""),
                     "context": str(item.get("context") or "")}
            blockers.append(entry)
            needs.append({"kind": "blocker", "text": entry["text"],
                          "detail": "needs you at the Mac"})
        elif kind == "note":
            notes.append({"text": str(item.get("question") or ""),
                          "context": str(item.get("context") or "")})
        else:
            row = codes["questions"].get(replies.question_key(
                item.get("question")))
            info = {}
            if row:
                try:
                    info = json.loads(row.get("field") or "{}") or {}
                except (TypeError, ValueError):
                    info = {}
            entry = {"text": str(item.get("question") or ""),
                     "context": str(item.get("context") or ""),
                     "code": replies.code(row, store) if row and
                     row.get("state") == "sent" else "",
                     "suggestion": str((row or {}).get("suggestion") or ""),
                     "options": [str(o) for o in (info.get("options") or [])]}
            questions.append(entry)
            needs.append({"kind": "question", "text": entry["text"],
                          "detail": "not answered yet"})
    if status == "needs_review" and not (auth or blockers or questions) \
            and listing.get("status_reason"):
        blockers.append({"text": str(listing["status_reason"]), "context": ""})
        needs.append({"kind": "blocker", "text": str(listing["status_reason"]),
                      "detail": "why it stopped"})

    # What the walk did, and (for a stuck job) the last picture of the page.
    trail_steps, shot = [], ""
    if status != "applied":
        try:
            from . import trail as trail_mod
            data_dir = (getattr(store, "data_dir", None)
                        or getattr(cfg, "data_dir", "") or None)
            for step in trail_mod.load(listing_id, data_dir)[-MAX_TRAIL_LINES:]:
                trail_steps.append({"n": step.get("n"),
                                    "action": str(step.get("action") or ""),
                                    "why": str(step.get("why") or ""),
                                    "url": str(step.get("url") or "")})
            if status == "needs_review":
                shot = trail_mod.last_shot(listing_id, data_dir)
        except Exception as e:
            log.info("no trail in the packet: %s", e)

    mode = str(getattr(cfg, "submit_mode", "manual") or "manual")
    wu = hold(cfg, store, listing)
    if wu.required:
        approval = wu.line()
    elif mode == "auto":
        approval = ("Auto-submit is on, but this one was held for your "
                    "approval" if status == "awaiting_approval"
                    else "Auto-submit is on")
    else:
        approval = "Approval required (manual mode)"

    review_url = ""
    if getattr(cfg, "text_review_links", False):
        # Only when links are wanted at all: a 127.0.0.1 link is no use on
        # the phone this PDF is read on.
        try:
            from . import webreview
            review_url = webreview.review_url(cfg, app["review_token"])
        except Exception:
            pass
    letter = str(app.get("cover_letter") or "")
    return {
        "listing_id": listing_id,
        "person": person,
        "job": job,
        "company": str(listing.get("company") or "Unknown company"),
        "title": str(listing.get("title") or "Application"),
        "location": str(listing.get("location") or ""),
        "url": str(listing.get("url") or ""),
        "status": status,
        "status_label": STATUS_LABELS.get(status, status.replace("_", " ")),
        "status_reason": str(listing.get("status_reason") or ""),
        "review_state": str(app.get("review_state") or ""),
        "submit_mode": mode,
        "approval": approval,
        "warmup_required": wu.required,
        "needs": needs,
        "pages": pages,
        "field_count": len(answers),
        "documents": documents,
        "letter": letter,
        "letter_how": letter_how,
        "questions": questions,
        "auth": auth,
        "blockers": blockers,
        "notes": notes,
        "approve_code": codes["approve"],
        "review_url": review_url,
        "your_note": str(app.get("review_note") or ""),
        "submitted_at": (float(app.get("submitted_at") or 0)
                         or float(listing.get("applied_at") or 0)
                         if status == "applied" else 0.0),
        "archived": bool(listing.get("archived_at")),
        "trail": trail_steps,
        "shot": shot,
        "generated": time.time(),
    }


MAX_TRAIL_LINES = 25


def fingerprint(model: dict) -> str:
    """What decides "has this packet changed" (not when it was drawn, and
    not the codes, which are stable per item)."""
    data = {k: v for k, v in model.items() if k not in ("generated",)}
    blob = json.dumps(data, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


# ------------------------------------------------------------ drawing

PAGE_W, PAGE_H = 420, 720           # narrow: reads on a phone without zoom
MARGIN = 26
BOTTOM = 40                         # room for the footer
BODY, SMALL, H1, H2 = 12, 10, 19, 15
BOLD_WIDEN = 1.08                   # Helvetica-Bold runs wider than the AFM used

INK = (0.10, 0.10, 0.12)
GRAY = (0.40, 0.40, 0.44)
AMBER = (0.80, 0.33, 0.00)
AMBER_DARK = (0.55, 0.22, 0.00)
AMBER_BG = (1.00, 0.95, 0.86)
GREEN = (0.08, 0.48, 0.25)
GREEN_BG = (0.90, 0.97, 0.92)
BLUE = (0.10, 0.33, 0.75)
RULE = (0.82, 0.82, 0.85)
WHITE = (1, 1, 1)
PAGE_BG = (0.96, 0.96, 0.97)


def _rgb(color) -> bytes:
    return b"%.3f %.3f %.3f" % tuple(color)


class _Canvas:
    """Pages of PDF drawing operators, with a top-down cursor `y`."""

    def __init__(self):
        self.pages = []
        self.images = []             # (width px, height px, JPEG bytes)
        self.width = PAGE_W - 2 * MARGIN
        self._new_page()

    def image(self, jpeg: bytes, max_height: float = None) -> bool:
        """Draw a JPEG the full text width (scaled down to max_height)."""
        size = _jpeg_size(jpeg)
        if not size:
            return False
        w_px, h_px = size
        width = self.width
        height = width * h_px / w_px
        limit = max_height or (PAGE_H - MARGIN - BOTTOM)
        if height > limit:
            width, height = width * limit / height, limit
        self.ensure(height + 4)
        name = len(self.images) + 1
        self.images.append((w_px, h_px, jpeg))
        self.ops.append(b"q %.2f 0 0 %.2f %.2f %.2f cm /Im%d Do Q" % (
            width, height, MARGIN, self.y - height, name))
        self.y -= height + 4
        return True

    def _new_page(self):
        self.ops = []
        self.pages.append(self.ops)
        self.y = PAGE_H - MARGIN

    def room(self) -> float:
        return self.y - BOTTOM

    def ensure(self, height: float):
        if self.y - height < BOTTOM:
            self._new_page()

    def text(self, x, baseline, data: bytes, font="F1", size=BODY,
             color=INK):
        self.ops.append(b"BT %s rg /%s %g Tf %.2f %.2f Td %s Tj ET" % (
            _rgb(color), font.encode(), size, x, baseline, _pdf_string(data)))

    def rect(self, x, y, w, h, color):
        self.ops.append(b"%s rg %.2f %.2f %.2f %.2f re f" % (
            _rgb(color), x, y, w, h))

    def rule(self, color=RULE):
        self.ensure(10)
        self.rect(MARGIN, self.y - 4, self.width, 0.8, color)
        self.y -= 10

    def gap(self, h: float):
        self.y -= h


def _jpeg_size(data: bytes):
    """(width, height) from a JPEG's frame header, or None if not a JPEG."""
    if not data or data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return (w, h) if w and h else None
        i += 2 + length
    return None


def _lines(text: str, size: float, width: float, bold=False) -> list:
    """Wrapped lines (bytes) of `text`, keeping its own line breaks."""
    out = []
    wrap_size = size * BOLD_WIDEN if bold else size
    for raw in str(text or "").split("\n"):
        out.extend(_wrap(raw, wrap_size, width) or [b""])
    return out


def _para(c: _Canvas, text: str, size=BODY, font="F1", color=INK, indent=0,
          lead=None, width=None):
    lead = lead or size * 1.38
    width = (width or c.width) - indent
    for line in _lines(text, size, width, bold=font == "F2"):
        c.ensure(lead)
        c.text(MARGIN + indent, c.y - size, line, font, size, color)
        c.y -= lead


def _heading(c: _Canvas, text: str, color=INK):
    c.ensure(H2 * 1.4 + 90)            # never a heading alone at a page end
    c.gap(8)
    _para(c, text, H2, "F2", color)
    c.rule()


def _tag(c: _Canvas, x_right: float, top: float, label=b"REVIEW",
         color=AMBER):
    """A filled tag with white text whose right edge is at x_right."""
    size = 9
    w = _width(label, size) * BOLD_WIDEN + 10
    c.rect(x_right - w, top - 14, w, 14, color)
    c.text(x_right - w + 5, top - 10.5, label, "F2", size, WHITE)
    return w


def _box(c: _Canvas, lines: list, bg, pad=8):
    """Draw pre-laid `lines` [(bytes, font, size, color, indent)] on a
    background. Split over pages when it does not fit on one."""
    total = 2 * pad + sum(s * 1.38 for _, _, s, _, _ in lines)
    if total <= PAGE_H - MARGIN - BOTTOM:
        c.ensure(total)
    start = 0
    while start < len(lines):
        avail = c.room() - 2 * pad
        chunk, used = [], 0.0
        for item in lines[start:]:
            lead = item[2] * 1.38
            if chunk and used + lead > avail:
                break
            chunk.append(item)
            used += lead
        c.rect(MARGIN, c.y - used - 2 * pad, c.width, used + 2 * pad, bg)
        y = c.y - pad
        for data, font, size, color, indent in chunk:
            c.text(MARGIN + pad + indent, y - size, data, font, size, color)
            y -= size * 1.38
        c.y -= used + 2 * pad
        start += len(chunk)
        if start < len(lines):
            c._new_page()


def _box_lines(text, size=BODY, font="F1", color=INK, indent=0,
               width=PAGE_W - 2 * MARGIN - 16) -> list:
    return [(line, font, size, color, indent)
            for line in _lines(text, size, width - indent, bold=font == "F2")]


def _field(c: _Canvas, number: int, f: dict):
    """One filled field: label (+ REVIEW tag), value, source line."""
    pad = 6
    review = bool(f["review"])
    tag_w = (_width(b"REVIEW", 9) * BOLD_WIDEN + 16) if review else 0
    inner = c.width - 2 * pad
    label = f"{number}. {f['label']}" + (" *" if f["required"] else "")
    label_lines = _lines(label, BODY, inner - tag_w, bold=True)
    value = f["value"] if f["value"].strip() else "(left empty)"
    value_color = INK if f["value"].strip() else GRAY
    value_lines = _lines(value, BODY, inner - 10)
    meta = f"from: {f['source']}" + (" - required" if f["required"] else "")
    meta_lines = _lines(meta, SMALL, inner)
    reason_lines = _lines("Why: " + f["review"], SMALL, inner, bold=True) \
        if review else []
    note_lines = _lines(f["note"], SMALL, inner) if f["note"] else []
    lead_b, lead_s = BODY * 1.38, SMALL * 1.38
    height = (2 * pad + lead_b * (len(label_lines) + len(value_lines))
              + lead_s * (len(meta_lines) + len(reason_lines)
                          + len(note_lines)) + 2)
    fits = height <= PAGE_H - MARGIN - BOTTOM
    c.ensure(height if fits else lead_b * 3)
    top = c.y
    if review and fits:
        c.rect(MARGIN, top - height, c.width, height, AMBER_BG)
        c.rect(MARGIN, top - height, 3, height, AMBER)
    if review:
        _tag(c, MARGIN + c.width - 4, top - 3)
    c.y -= pad
    x = MARGIN + pad

    def put(lines, font, size, color, indent=0):
        lead = size * 1.38
        for line in lines:
            c.ensure(lead)
            c.text(x + indent, c.y - size, line, font, size, color)
            c.y -= lead

    put(label_lines, "F2", BODY, INK)
    put(value_lines, "F1", BODY, value_color, indent=10)
    put(reason_lines, "F2", SMALL, AMBER_DARK)
    put(note_lines, "F1", SMALL, GRAY)
    put(meta_lines, "F1", SMALL, GRAY)
    c.y -= pad + 2
    if not review:
        c.rect(MARGIN, c.y + 1, c.width, 0.5, RULE)
    c.gap(4)


def render(model: dict) -> bytes:
    """The packet as PDF bytes."""
    c = _Canvas()
    m = model
    # ---- header
    c.rect(0, PAGE_H - 8, PAGE_W, 8, AMBER if m["needs"] else GREEN)
    _para(c, "AJAP REVIEW PACKET - NOT SUBMITTED YET"
          if m["status"] != "applied" else
          "AJAP APPLICATION RECORD - SUBMITTED"
          + (" (ARCHIVED)" if m.get("archived") else ""),
          SMALL, "F2", GRAY)
    c.gap(2)
    _para(c, (f"#{m['job']}  " if m.get("job") else "") + m["company"], H1,
          "F2")
    _para(c, m["title"], H2, "F2", GRAY)
    c.gap(4)
    when = datetime.datetime.fromtimestamp(m["generated"])
    rows = [("For", m["person"]),
            ("Status", m["status_label"]),
            ("Submit", f"{m['submit_mode']} mode - {m['approval']}"),
            ("Prepared", f"{when:%a %b} {when.day}, {when:%Y %H:%M}")]
    if m.get("submitted_at"):
        sent = datetime.datetime.fromtimestamp(m["submitted_at"])
        rows.insert(2, ("Submitted",
                        f"{sent:%a %b} {sent.day}, {sent:%Y %H:%M}"))
    if m["location"]:
        rows.insert(1, ("Where", m["location"]))
    if m["status_reason"] and m["status"] == "needs_review":
        rows.append(("Why", m["status_reason"]))
    for key, value in rows:
        _para(c, f"{key}:  {value}", BODY - 1, "F1", INK, lead=15)
    if m["url"]:
        _para(c, "Posting: " + m["url"], SMALL, "F1", BLUE)
    c.gap(8)

    # ---- the checklist
    needs = m["needs"]
    if needs:
        lines = _box_lines(f"NEEDS YOU: {len(needs)} item"
                           f"{'s' if len(needs) != 1 else ''} to check",
                           H2, "F2", AMBER_DARK)
        for n in needs:
            lines += _box_lines(f"[  ]  {n['text']}", BODY, "F2", INK)
            if n.get("detail"):
                lines += _box_lines(n["detail"], SMALL, "F1", AMBER_DARK,
                                    indent=22)
        lines += _box_lines("Each one is also marked REVIEW where it appears "
                            "below.", SMALL, "F1", GRAY)
        _box(c, lines, AMBER_BG)
    else:
        _box(c, _box_lines("Nothing flagged", H2, "F2", GREEN)
             + _box_lines("Every field came from your profile, your saved "
                          "answers or your replies. Still worth a skim.",
                          BODY, "F1", INK), GREEN_BG)
    if m["warmup_required"]:
        c.gap(6)
        _box(c, _box_lines(m["approval"] + ". Your first applications "
                           "always wait for your OK, even with auto-submit "
                           "on.", BODY, "F2", BLUE), (0.92, 0.95, 1.0))
    if m["your_note"]:
        c.gap(6)
        _para(c, "Your last note: " + m["your_note"], SMALL, "F1", GRAY)

    # ---- sign-in steps, blockers, questions
    if m["auth"]:
        _heading(c, "Sign-in steps waiting on you", AMBER_DARK)
        for step in m["auth"]:
            _para(c, step["title"], BODY, "F2")
            if step["detail"]:
                _para(c, step["detail"], BODY, indent=10)
            if step["context"]:
                _para(c, step["context"], SMALL, color=GRAY, indent=10)
            if step["code"]:
                _para(c, f"Reply \"{step['code']} <code>\" with it.", BODY,
                      "F2", BLUE, indent=10)
            c.gap(4)
    if m["blockers"]:
        _heading(c, "Needs you at the Mac", AMBER_DARK)
        for b in m["blockers"]:
            _para(c, "- " + b["text"], BODY, "F2")
            if b["context"]:
                _para(c, b["context"], SMALL, color=GRAY, indent=10)
    if m["questions"]:
        _heading(c, f"Questions AJAP could not answer ({len(m['questions'])})",
                 AMBER_DARK)
        for q in m["questions"]:
            _para(c, (f"{q['code']}  " if q["code"] else "") + q["text"],
                  BODY, "F2")
            if q["options"]:
                _para(c, "Options: " + " | ".join(q["options"][:12]), SMALL,
                      color=GRAY, indent=10)
            if q["suggestion"]:
                _para(c, "Suggested: " + q["suggestion"], BODY, indent=10)
            if q["code"]:
                _para(c, f"Reply \"{q['code']} ok\" to use the suggestion or "
                         f"\"{q['code']} <your answer>\".", SMALL, color=BLUE,
                      indent=10)
            c.gap(4)

    # ---- every field
    _heading(c, f"Everything filled in ({m['field_count']} fields)")
    if not m["pages"]:
        _para(c, "No fields were recorded for this application.", BODY,
              color=GRAY)
    number = 0
    multi = len(m["pages"]) > 1 or (m["pages"] and m["pages"][0][0] not in
                                    (None, 1))
    for page, fields in m["pages"]:
        if multi:
            c.ensure(BODY * 6)
            c.gap(4)
            _para(c, (f"Form page {page}" if page is not None
                      else "Other fields").upper(), SMALL, "F2", GRAY)
        for f in fields:
            number += 1
            _field(c, number, f)
    _para(c, "* = required by the form", SMALL, color=GRAY)

    # ---- documents and the letter
    _heading(c, "Documents uploaded")
    if m["documents"]:
        for d in m["documents"]:
            _para(c, f"- {d['label']}: {d['name']}", BODY)
    else:
        _para(c, "No files were uploaded.", BODY, color=GRAY)
    _heading(c, "Cover letter")
    if m["letter"]:
        for how in m["letter_how"] or ["Written, but no field on the form "
                                       "took it"]:
            _para(c, how + ".", SMALL, "F2", GRAY)
        c.gap(4)
        for paragraph in re.split(r"\n\s*\n", m["letter"].strip()):
            _para(c, paragraph, BODY, lead=16.5)
            c.gap(6)
    else:
        _para(c, "No cover letter for this application.", BODY, color=GRAY)
    if m["notes"]:
        _heading(c, "Notes")
        for n in m["notes"]:
            _para(c, "- " + n["text"], BODY)
            if n["context"]:
                _para(c, n["context"], SMALL, color=GRAY, indent=10)

    # ---- what the walk did, and where it stopped
    if m.get("trail"):
        _heading(c, "What AJAP did")
        for step in m["trail"]:
            line = f"{step['n']}. {step['action']}"
            if step.get("why"):
                line += f" - {step['why']}"
            _para(c, line[:300], SMALL)
    if m.get("shot"):
        try:
            with open(m["shot"], "rb") as fh:
                jpeg = fh.read()
        except OSError:
            jpeg = b""
        if _jpeg_size(jpeg):
            c.ensure(PAGE_H / 2)
            _heading(c, "Where it stopped", AMBER_DARK)
            c.image(jpeg)

    # ---- how to answer
    _heading(c, "How to answer", BLUE)
    if m.get("job"):
        _para(c, f"This is job #{m['job']} — the same number in every text "
                 "about it.", SMALL, color=GRAY)
    if m["approve_code"]:
        _para(c, f"Reply \"approve {m['approve_code']}\" to submit it, or "
                 f"\"skip {m['approve_code']}\" to skip it.", BODY, "F2",
              BLUE)
    for q in m["questions"]:
        if q["code"]:
            _para(c, f"\"{q['code']} <answer>\" - {q['text']}", BODY)
    for step in m["auth"]:
        if step["code"]:
            _para(c, f"\"{step['code']} <code>\" - {step['title']}", BODY)
    _para(c, "Or tell me what to change in your own words.", BODY)
    _para(c, "To edit any answer yourself, open AJAP on the Mac.", SMALL,
          color=GRAY)
    if m["review_url"]:
        c.gap(4)
        _para(c, "Review page (edit any answer, approve, request changes):",
              SMALL, color=GRAY)
        _para(c, m["review_url"], SMALL, color=BLUE)

    # ---- footers
    total = len(c.pages)
    foot = f"{m['company']} - {m['title']}"
    for i, ops in enumerate(c.pages, start=1):
        label = f"page {i} of {total}"
        data = _winansi(label)
        ops.append(b"BT %s rg /F1 8 Tf %.2f 18 Td %s Tj ET" % (
            _rgb(GRAY), PAGE_W - MARGIN - _width(data, 8), _pdf_string(data)))
        short = _lines(foot, 8, PAGE_W - 2 * MARGIN - 70)[0]
        ops.append(b"BT %s rg /F1 8 Tf %.2f 18 Td %s Tj ET" % (
            _rgb(GRAY), MARGIN, _pdf_string(short)))
    return _pdf(c.pages, f"Review - {m['company']} - {m['title']}",
                images=c.images)


def _pdf(pages: list, title: str, images: list = None) -> bytes:
    images = images or []
    first_page = 5
    first_image = first_page + 2 * len(pages)
    xobjects = b""
    if images:
        xobjects = b" /XObject << " + b" ".join(
            b"/Im%d %d 0 R" % (n, first_image + n - 1)
            for n in range(1, len(images) + 1)) + b" >>"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [" + b" ".join(
            b"%d 0 R" % (first_page + 2 * i) for i in range(len(pages)))
        + b"] /Count %d >>" % len(pages),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
        b"/Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold "
        b"/Encoding /WinAnsiEncoding >>",
    ]
    for i, ops in enumerate(pages):
        stream = b"\n".join(ops)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
            b"/Resources << /Font << /F1 3 0 R /F2 4 0 R >>%s >> "
            b"/Contents %d 0 R >>" % (PAGE_W, PAGE_H, xobjects,
                                      first_page + 2 * i + 1))
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream)
                       + stream + b"\nendstream")
    for w_px, h_px, jpeg in images:
        objects.append(
            b"<< /Type /XObject /Subtype /Image /Width %d /Height %d "
            b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
            b"/Length %d >>\nstream\n" % (w_px, h_px, len(jpeg))
            + jpeg + b"\nendstream")
    objects.append(b"<< /Title %s /Producer (AJAP) >>"
                   % _pdf_string(_winansi(title)))
    info = len(objects)
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += (b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\n"
            b"startxref\n%d\n%%%%EOF\n" % (len(objects) + 1, info, xref))
    return bytes(out)


# ------------------------------------------------------------ files

def _safe(text: str, limit: int = 50) -> str:
    from .coverletter import _safe_part
    return _safe_part(text, limit)


def packet_dir(listing_id: str, data_dir: str = None) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(listing_id or "unknown"))
    return os.path.join(data_dir or config.DATA_DIR, "review_packets",
                        safe.strip(".") or "_")


def write(cfg, store, listing_id: str, model: dict = None) -> str | None:
    """Write the packet as '<Company> - <Title> - Review.pdf' under the
    person's data folder (replacing any older one). Returns the path."""
    model = model or build(cfg, store, listing_id)
    if model is None:
        return None
    folder = packet_dir(listing_id, getattr(store, "data_dir", None)
                        or getattr(cfg, "data_dir", "") or None)
    os.makedirs(folder, exist_ok=True)
    name = " - ".join(p for p in (_safe(model["company"]),
                                  _safe(model["title"]), "Review") if p)
    path = os.path.join(folder, name + ".pdf")
    for old in glob.glob(os.path.join(glob.escape(folder), "*.pdf")):
        if old != path:
            try:
                os.remove(old)
            except OSError:
                pass
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(render(model))
    os.replace(tmp, path)
    return path


# ------------------------------------------------------------ digest PDF

def render_digest(cfg, store, entries: list) -> bytes:
    """A short PDF listing everything waiting (for a digest too long for a
    text): per application, what it waits on, how many items to check and
    its reply code."""
    c = _Canvas()
    n = len(entries)
    c.rect(0, PAGE_H - 8, PAGE_W, 8, AMBER)
    _para(c, "AJAP - WAITING ON YOU", SMALL, "F2", GRAY)
    _para(c, f"{n} application{'s' if n != 1 else ''}", H1, "F2")
    when = datetime.datetime.now()
    _para(c, f"{when:%a %b} {when.day}, {when:%Y %H:%M}", SMALL, color=GRAY)
    c.gap(6)
    for entry in entries:
        listing, app = entry["listing"], entry["application"]
        model = build(cfg, store, listing["id"]) or {}
        needs = len(model.get("needs") or [])
        lines = _box_lines((f"#{model['job']}  " if model.get("job") else "")
                           + str(listing.get("company") or "?"), BODY + 1,
                           "F2")
        lines += _box_lines(str(listing.get("title") or "Application"),
                            BODY, "F1", GRAY)
        what = (entry["blockers"][0].get("question")
                if entry["blockers"] else entry.get("badge")) or ""
        lines += _box_lines(f"{what} - {model.get('field_count', 0)} fields,"
                            f" {needs} to check", SMALL, "F1",
                            AMBER_DARK if needs or entry["blockers"] else INK)
        if model.get("approve_code") and not entry["blockers"]:
            lines += _box_lines(f"Reply \"approve {model['approve_code']}\" "
                                "to submit it", SMALL, "F2", BLUE)
        _box(c, lines, AMBER_BG if needs or entry["blockers"] else PAGE_BG)
        c.gap(6)
    _para(c, "Each application's own review packet has every field.", SMALL,
          color=GRAY)
    for i, ops in enumerate(c.pages, start=1):
        data = _winansi(f"page {i} of {len(c.pages)}")
        ops.append(b"BT %s rg /F1 8 Tf %.2f 18 Td %s Tj ET" % (
            _rgb(GRAY), PAGE_W - MARGIN - _width(data, 8), _pdf_string(data)))
    return _pdf(c.pages, "AJAP - waiting on you")


def write_digest(cfg, store, entries: list) -> str | None:
    """Write the digest PDF under the person's data folder; its path."""
    try:
        folder = os.path.join(getattr(store, "data_dir", None)
                              or getattr(cfg, "data_dir", "")
                              or config.DATA_DIR, "review_packets")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "Waiting on you.pdf")
        tmp = path + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(render_digest(cfg, store, entries))
        os.replace(tmp, path)
        return path
    except Exception as e:
        log.warning("digest PDF failed: %s: %s", type(e).__name__, e)
        return None


# ------------------------------------------------------------ delivery

def _caption(cfg, model: dict) -> str:
    """The short text sent with the packet — "" when the recap just sent
    already says it all (an application waiting for approval)."""
    job = (f"#{model['job']} " if model.get("job") else "") + model["company"]
    if model["status"] == "awaiting_approval":
        if (getattr(cfg, "email_mode", "") or "") != "when_waiting":
            return ""
        return (f"AJAP — everything filled in for {job} "
                f"({model['title']}) is in this PDF.")
    n, fields = len(model["needs"]), model["field_count"]
    return "\n".join([
        f"AJAP — {job} ({model['title']}) needs you: "
        f"{model['status_reason'] or 'paused mid-form'}.",
        f"What's filled in so far is in this PDF: {fields} "
        f"field{'s' if fields != 1 else ''}, {n} marked REVIEW."])


def deliver(cfg, store, listing_id: str, force: bool = False) -> bool:
    """Write the packet and text it to this application's person — once per
    change. Never raises; True when a packet was sent."""
    try:
        if not getattr(cfg, "review_packet", True):
            return False
        model = build(cfg, store, listing_id)
        if model is None:
            return False
        path = write(cfg, store, listing_id, model)
        from . import notify
        if notify.channel(cfg) != "imessage":
            return False
        key = META_SENT + listing_id
        mark = fingerprint(model)
        if not force and store.meta_get(key, "") == mark:
            log.info("packet for %s unchanged; not sent again", listing_id)
            return False
        from . import imessage
        caption = _caption(cfg, model)
        if caption:
            ok, detail = imessage.send_text(cfg, caption)
            if not ok:
                log.warning("packet caption not sent: %s", detail)
                return False
        ok, detail = imessage.send_file(cfg, path)
        if not ok:
            log.warning("packet not sent: %s", detail)
            return False
        if model["approve_code"]:
            # The code printed in the packet must be one a reply can use.
            try:
                from . import replies
                row = replies.item_code(store, "A", listing_id)
                if row["state"] != "sent":
                    replies._mark_sent(store, row)
            except Exception:
                pass
        store.meta_set(key, mark)
        log.info("review packet texted for %s", listing_id)
        return True
    except Exception as e:          # never fatal
        log.warning("review packet failed: %s: %s", type(e).__name__, e)
    return False
