"""Reminders and notes as plain text files per person (no Reminders/Notes.app).

    ~/Donna/<Name>/reminders.txt   one reminder per line
    ~/Donna/<Name>/notes.txt       notes separated by headers

reminders.txt line format (human-editable):

    [ ] r3 | due 2026-09-29 14:00 | Call the registrar about the hold
    [!] r2 | due 2026-09-28 09:00 | Submit ENGR 270 lab     <- surfaced, not done
    [x] r1 | done 2026-09-27 18:02 | Buy printer paper
    [ ] r4 | Pick up dry cleaning                          <- no due time
    [!] r5 | due 2026-09-29 08:45 | #important Submit PA3   <- important: Donna
                                                             FaceTimes until acked
    [!] r6 | due 2026-09-29 08:45 | #important #acked PA3   <- acked: calls stop

notes.txt entries:

    ## n2 · 2026-09-28 14:03 · #wifi #home
    Router password is on the fridge.

Both files are indexed by the core's knowledge base (search_docs) and are
searchable here with a simple token scorer.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import threading

from .tasks import DEFAULT_ROOT, PERSON_DIRS

_LOCK = threading.RLock()
_REM_RE = re.compile(r"^\[(?P<st>[ x!])\]\s+(?P<id>r\d+)\s*\|\s*(?:(?P<kind>due|done)\s+"
                     r"(?P<when>\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d)?)\s*\|\s*)?(?P<text>.*)$")
_NOTE_HDR = re.compile(r"^## (?P<id>n\d+) · (?P<when>[\d\- :]+)(?: · (?P<tags>.*))?$")
_FMT = "%Y-%m-%d %H:%M"
_TAGS = ("important", "acked")
_TAG_RE = re.compile(r"(?<!\S)#(important|acked)\b\s*", re.I)


def person_root(person_id: str, root: str | None = None) -> str:
    base = root or os.environ.get("DONNA_WORKSPACE_ROOT") or DEFAULT_ROOT
    d = os.path.join(base, PERSON_DIRS.get(person_id, person_id))
    os.makedirs(d, exist_ok=True)
    return d


def reminders_path(person_id, root=None):
    return os.path.join(person_root(person_id, root), "reminders.txt")


def notes_path(person_id, root=None):
    return os.path.join(person_root(person_id, root), "notes.txt")


# ------------------------------------------------------------- time parsing
_WD = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _clock(s: str) -> tuple[int, int] | None:
    s = s.strip().lower().replace(".", "")
    if s in ("noon", "midday"):
        return 12, 0
    if s == "midnight":
        return 0, 0
    if s in ("morning",):
        return 9, 0
    if s in ("afternoon",):
        return 15, 0
    if s in ("evening", "tonight"):
        return 19, 0
    m = re.match(r"^(\d{1,2})(?::(\d\d))?\s*(am|pm|a|p)?$", s)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap and ap.startswith("p") and h < 12:
        h += 12
    if ap and ap.startswith("a") and h == 12:
        h = 0
    if h > 23 or mi > 59:
        return None
    return h, mi


def parse_when(text: str | None, now: dt.datetime | None = None) -> dt.datetime | None:
    """Parse ISO-ish or casual times: '2026-09-29 14:00', 'tomorrow 9am',
    'in 2 hours', 'friday 3pm', 'tonight', '5pm'. Returns naive local time."""
    if not text or not str(text).strip():
        return None
    now = (now or dt.datetime.now()).replace(second=0, microsecond=0)
    s = str(text).strip().lower()
    s = re.sub(r"^(at|on|by)\s+", "", s)
    raw = str(text).strip().replace("t", "T") if re.match(r"^\d{4}-\d\d-\d\dt", s) else str(text).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            d = dt.datetime.strptime(raw, fmt)
            return d if fmt != "%Y-%m-%d" else d.replace(hour=9)
        except ValueError:
            pass
    try:
        d = dt.datetime.fromisoformat(str(text).strip())
        if d.tzinfo:
            d = d.astimezone().replace(tzinfo=None)
        return d
    except ValueError:
        pass
    m = re.match(r"^in\s+(\d+|an?|half an?)\s*(min|minute|minutes|mins|hour|hours|hr|hrs|day|days|week|weeks)$", s)
    if m:
        n = m.group(1)
        n = 0.5 if n.startswith("half") else (1 if n in ("a", "an") else int(n))
        unit = m.group(2)
        delta = (dt.timedelta(minutes=n) if unit.startswith("min") else
                 dt.timedelta(hours=n) if unit.startswith("h") else
                 dt.timedelta(days=n) if unit.startswith("day") else dt.timedelta(weeks=n))
        return now + delta
    day = None
    rest = s
    for word, off in (("today", 0), ("tonight", 0), ("tomorrow", 1), ("tmrw", 1), ("tmr", 1)):
        if s.startswith(word):
            day = now.date() + dt.timedelta(days=off)
            rest = s[len(word):].strip() or ("tonight" if word == "tonight" else "9am")
            break
    if day is None:
        m = re.match(r"^(next\s+)?(" + "|".join(_WD) + r"|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)\b\s*(.*)$", s)
        if m:
            key = m.group(2)[:3]
            idx = [w[:3] for w in _WD].index(key)
            ahead = (idx - now.weekday()) % 7
            if ahead == 0 or m.group(1):
                ahead = ahead or 7
            day = now.date() + dt.timedelta(days=ahead)
            rest = m.group(3).strip() or "9am"
    rest = re.sub(r"^(at|@)\s*", "", rest)
    c = _clock(rest)
    if c is None:
        return None
    if day is None:
        cand = now.replace(hour=c[0], minute=c[1])
        return cand if cand > now else cand + dt.timedelta(days=1)
    return dt.datetime.combine(day, dt.time(*c))


# ---------------------------------------------------------------- reminders
def _read_lines(path) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return f.read().splitlines()


def _write_lines(path, lines):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines).rstrip("\n") + "\n")
    os.replace(tmp, path)


def parse_reminders(lines: list[str]) -> list[dict]:
    out = []
    for ln, line in enumerate(lines):
        m = _REM_RE.match(line.strip())
        if not m:
            continue
        d = m.groupdict()
        when = None
        if d["when"]:
            try:
                when = dt.datetime.strptime(d["when"].replace("T", " ")[:16], _FMT) if len(d["when"]) > 10 \
                    else dt.datetime.strptime(d["when"], "%Y-%m-%d").replace(hour=9)
            except ValueError:
                when = None
        tags = {t.lower() for t in _TAG_RE.findall(d["text"])}
        out.append({"id": d["id"], "line": ln,
                    "text": " ".join(_TAG_RE.sub(" ", d["text"]).split()),
                    "important": "important" in tags, "acked": "acked" in tags,
                    "done": d["st"] == "x", "surfaced": d["st"] == "!",
                    "due": when if d["kind"] == "due" else None,
                    "done_at": when if d["kind"] == "done" else None})
    return out


def _fmt_rem(r: dict) -> str:
    st = "x" if r["done"] else ("!" if r.get("surfaced") else " ")
    mid = ""
    if r["done"] and r.get("done_at"):
        mid = f"done {r['done_at'].strftime(_FMT)} | "
    elif r.get("due"):
        mid = f"due {r['due'].strftime(_FMT)} | "
    tags = "".join(f"#{t} " for t in _TAGS if r.get(t))
    return f"[{st}] {r['id']} | {mid}{tags}{r['text']}"


def _next_id(items, prefix):
    nums = [int(i["id"][1:]) for i in items if i["id"][1:].isdigit()]
    return f"{prefix}{max(nums, default=0) + 1}"


def parse_lead(text) -> dt.timedelta | None:
    """'3 hours', '90 min', '1 day', '2h' -> timedelta (None if unreadable)."""
    m = re.match(r"^\s*(\d+(?:\.\d+)?|an?|half an?)\s*(m|min|mins|minutes?|h|hr|hrs|hours?|d|days?)\s*"
                 r"(?:before|early|ahead)?\s*$", str(text or "").lower())
    if not m:
        return None
    n = m.group(1)
    n = 0.5 if n.startswith("half") else (1.0 if n in ("a", "an") else float(n))
    u = m.group(2)
    return (dt.timedelta(minutes=n) if u.startswith("m") else
            dt.timedelta(hours=n) if u.startswith("h") else dt.timedelta(days=n))


def add_reminder(person_id, text, due=None, root=None, now=None, important=False, lead=None) -> dict:
    """due is when Donna reminds them; with lead ('3 hours') due is the
    deadline and the reminder fires that long before it."""
    when = parse_when(due, now) if due else None
    if due and when is None:
        raise ValueError(f"Couldn't understand the time '{due}'. Use e.g. '2026-09-29 14:00' or 'tomorrow 9am'.")
    if lead:
        delta = parse_lead(lead)
        if delta is None or when is None:
            raise ValueError(f"Couldn't use lead time '{lead}': pass a due time and e.g. '3 hours'.")
        when -= delta
    if when is not None and (when.second or when.microsecond):
        # The file keeps minutes: round "in 2 min" up, never fire early.
        when = when.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    with _LOCK:
        path = reminders_path(person_id, root)
        lines = _read_lines(path)
        items = parse_reminders(lines)
        r = {"id": _next_id(items, "r"), "text": " ".join(_TAG_RE.sub(" ", text).split()), "done": False,
             "surfaced": False, "due": when, "done_at": None, "important": bool(important), "acked": False}
        lines.append(_fmt_rem(r))
        _write_lines(path, lines)
    return r


def list_reminders(person_id, include_done=False, root=None) -> list[dict]:
    items = parse_reminders(_read_lines(reminders_path(person_id, root)))
    if not include_done:
        items = [i for i in items if not i["done"]]
    far = dt.datetime.max
    return sorted(items, key=lambda i: (i["done"], i["due"] or far, i["id"]))


def _mutate(person_id, rid, fn, root=None) -> dict | None:
    with _LOCK:
        path = reminders_path(person_id, root)
        lines = _read_lines(path)
        for r in parse_reminders(lines):
            if r["id"] == rid:
                fn(r)
                lines[r["line"]] = _fmt_rem(r)
                _write_lines(path, lines)
                return r
    return None


def find_reminder(person_id, ref: str, root=None) -> dict | None:
    """By id ('r3') or by best text match among open reminders."""
    ref = ref.strip()
    items = list_reminders(person_id, include_done=False, root=root)
    for r in items:
        if r["id"] == ref.lower():
            return r
    hits = search_items([(r, r["text"]) for r in items], ref)
    return hits[0] if hits else None


def complete_reminder(person_id, ref, root=None, now=None) -> dict | None:
    r = find_reminder(person_id, ref, root)
    if not r:
        return None

    def f(x):
        x["done"], x["surfaced"], x["done_at"] = True, False, (now or dt.datetime.now()).replace(second=0,
                                                                                                microsecond=0)
    return _mutate(person_id, r["id"], f, root)


def get_reminder(person_id, rid: str, root=None) -> dict | None:
    """By exact id, done or not."""
    for r in parse_reminders(_read_lines(reminders_path(person_id, root))):
        if r["id"] == str(rid).strip().lower():
            return r
    return None


def ack_reminder(person_id, ref, root=None) -> dict | None:
    """They acknowledged an important reminder: tag it #acked (stays open
    unless they also said it's done). Calls about it stop."""
    r = find_reminder(person_id, ref, root)
    if not r:
        return None

    def f(x):
        x["acked"] = True
    return _mutate(person_id, r["id"], f, root)


def set_important(person_id, ref, on=True, root=None) -> dict | None:
    r = find_reminder(person_id, ref, root)
    if not r:
        return None

    def f(x):
        x["important"] = bool(on)
        if on:
            x["acked"] = False
    return _mutate(person_id, r["id"], f, root)


def snooze_reminder(person_id, ref, until, root=None, now=None) -> dict | None:
    r = find_reminder(person_id, ref, root)
    when = parse_when(until, now)
    if not r or not when:
        return None

    def f(x):
        x["due"], x["surfaced"], x["acked"] = when, False, False
    return _mutate(person_id, r["id"], f, root)


def due_reminders(person_id: str, now: dt.datetime | None = None, root=None, mark: bool = True) -> list[dict]:
    """Open reminders whose due time has passed and that haven't been surfaced
    yet. With mark=True they are flagged '[!]' so each is surfaced once."""
    now = now or dt.datetime.now()
    with _LOCK:
        path = reminders_path(person_id, root)
        lines = _read_lines(path)
        due = [r for r in parse_reminders(lines)
               if not r["done"] and not r["surfaced"] and r["due"] and r["due"] <= now]
        if mark and due:
            for r in due:
                r["surfaced"] = True
                lines[r["line"]] = _fmt_rem(r)
            _write_lines(path, lines)
    return due


def next_due(person_id: str, now=None, root=None) -> dt.datetime | None:
    now = now or dt.datetime.now()
    ds = [r["due"] for r in list_reminders(person_id, root=root) if r["due"] and not r["surfaced"]]
    return min(ds) if ds else None


# -------------------------------------------------------------------- notes
def parse_notes(text: str) -> list[dict]:
    notes, cur = [], None
    for line in text.splitlines():
        m = _NOTE_HDR.match(line)
        if m:
            if cur:
                notes.append(cur)
            tags = [t.lstrip("#") for t in (m.group("tags") or "").split() if t.startswith("#")]
            cur = {"id": m.group("id"), "when": m.group("when").strip(), "tags": tags, "body": ""}
        elif cur is not None:
            cur["body"] += line + "\n"
    if cur:
        notes.append(cur)
    for n in notes:
        n["body"] = n["body"].strip()
    return notes


def add_note(person_id, text, tags=None, root=None, now=None) -> dict:
    tags = [t.strip().lstrip("#").replace(" ", "-") for t in (tags or []) if t and t.strip()]
    tags += [t for t in re.findall(r"(?<![\w&])#([A-Za-z][\w-]*)", text) if t not in tags]
    with _LOCK:
        path = notes_path(person_id, root)
        existing = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
        notes = parse_notes(existing)
        nid = _next_id(notes, "n")
        when = (now or dt.datetime.now()).strftime(_FMT)
        hdr = f"## {nid} · {when}" + (" · " + " ".join("#" + t for t in tags) if tags else "")
        block = f"{hdr}\n{text.strip()}\n"
        with open(path, "a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n\n"):
                f.write("\n" if existing.endswith("\n") else "\n\n")
            f.write(block)
    return {"id": nid, "when": when, "tags": tags, "body": text.strip()}


def list_notes(person_id, root=None) -> list[dict]:
    p = notes_path(person_id, root)
    return parse_notes(open(p, encoding="utf-8").read()) if os.path.exists(p) else []


def delete_note(person_id, nid, root=None) -> bool:
    with _LOCK:
        notes = list_notes(person_id, root)
        keep = [n for n in notes if n["id"] != nid]
        if len(keep) == len(notes):
            return False
        text = "\n".join(f"## {n['id']} · {n['when']}" + (" · " + " ".join('#' + t for t in n['tags'])
                                                          if n['tags'] else "") + f"\n{n['body']}\n"
                         for n in keep)
        _write_lines(notes_path(person_id, root), text.splitlines())
    return True


# ------------------------------------------------------------------ search
_STOP = {"the", "a", "an", "and", "or", "of", "to", "my", "is", "for", "in", "on", "what", "whats",
         "where", "did", "i", "me", "about", "that", "it", "was", "at"}


def _tokens(s: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in _STOP and len(t) > 1]


def _stem(t: str) -> str:
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    for suf in ("ing", "ed", "es", "s"):
        if len(t) > len(suf) + 2 and t.endswith(suf):
            return t[: -len(suf)]
    return t


def search_items(pairs: list[tuple], query: str) -> list:
    """pairs: [(item, text)] -> items ranked by token overlap (prefix/stem aware)."""
    q = [_stem(t) for t in _tokens(query)]
    if not q:
        return []
    scored = []
    for item, text in pairs:
        toks = [_stem(t) for t in _tokens(text)]
        if not toks:
            continue
        score = 0.0
        for qt in q:
            if qt in toks:
                score += 2
            elif len(qt) >= 3 and any(t.startswith(qt) or qt.startswith(t) for t in toks if len(t) >= 3):
                score += 1
        if query.lower().strip() and query.lower().strip() in text.lower():
            score += 3
        if score:
            scored.append((score / (1 + 0.02 * len(toks)), item))
    scored.sort(key=lambda x: -x[0])
    return [i for _, i in scored]


def search(person_id, query, root=None, limit=8) -> list[dict]:
    pairs = [({"type": "note", **n}, n["body"] + " " + " ".join(n["tags"])) for n in list_notes(person_id, root)]
    pairs += [({"type": "reminder", **r}, r["text"]) for r in list_reminders(person_id, True, root)]
    return search_items(pairs, query)[:limit]


# ---------------------------------------------------------------- formatting
def fmt_when(d: dt.datetime | None, now=None) -> str:
    if not d:
        return ""
    now = now or dt.datetime.now()
    day = (d.date() - now.date()).days
    t = d.strftime("%-I:%M%p").lower().replace(":00", "")
    if day == 0:
        return f"today {t}"
    if day == 1:
        return f"tomorrow {t}"
    if day == -1:
        return f"yesterday {t}"
    if 1 < day < 7:
        return d.strftime("%a ") + t
    return d.strftime("%b %-d ") + t


def fmt_reminder(r: dict, now=None) -> str:
    s = f"{r['id']}: " + ("[IMPORTANT] " if r.get("important") else "") + r["text"]
    if r.get("due"):
        s += f" (due {fmt_when(r['due'], now)}{', overdue' if r['due'] < (now or dt.datetime.now()) and not r['done'] else ''})"
    if r.get("done"):
        s += " [done]"
    elif r.get("acked"):
        s += " [acked]"
    return s


def fmt_note(n: dict, n_chars=240) -> str:
    body = " ".join(n["body"].split())
    body = body if len(body) <= n_chars else body[: n_chars - 1] + "…"
    tags = (" " + " ".join("#" + t for t in n["tags"])) if n.get("tags") else ""
    return f"{n['id']} ({n['when'][:10]}){tags}: {body}"
