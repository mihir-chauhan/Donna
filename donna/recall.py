"""Pick which note LINES go into the prompt when the notes are too big to
inline whole (brain.build_context). Code only: no model call, no index.

Two tiers, both from notes/<topic>.md bullets ("- (2026-10-01) fact"):
  standing rules  every preferences line, plus any line in people/schedule
                  that says never / always / don't. Always on, capped at
                  CORE_CAP chars (newest lines win when over the cap).
  relevant lines  the rest, ranked by idf-weighted word overlap with the
                  current message (ties: newest), until BUDGET is used.

Feed digests ("Instagram feed today: ...") are logs, not knowledge: never
inlined (they stay in the files and in the FTS search).
"""
from __future__ import annotations

import math
import re

from . import kb as kbmod

BUDGET = 9000            # chars for everything this module returns
MAX_RELEVANT = 30        # relevant lines at most (tied matches are noise)
REL_FLOOR = 0.5          # a line must score >= half the best line's score
CORE_CAP = 3500          # chars for the always-on standing rules
RULE_TOPICS = ("people", "schedule")
_RULE_RE = re.compile(r"\b(never|always|don'?t|do not)\b", re.I)
_FEED_RE = re.compile(r"\bfeed today\b", re.I)
_DATE_RE = re.compile(r"\((\d{4}-\d{2}-\d{2})\)")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9']+")


def _stem(w: str) -> str:
    w = w.strip("'")
    for suf in ("ing", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[:-len(suf)]
    return w


def _terms(text: str) -> set:
    return {_stem(w) for w in _WORD_RE.findall(str(text).lower())
            if len(w.strip("'")) >= 2 and w not in kbmod._STOP}


def is_feed(line: str) -> bool:
    return bool(_FEED_RE.search(line))


def _items(notes: dict) -> list:
    """[(topic, line, sort_key)] for every fact line, minus feed logs."""
    out, pos = [], 0
    for topic, text in notes.items():
        for raw in str(text).splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or is_feed(line):
                continue
            m = _DATE_RE.search(line)
            out.append((topic, line, ((m.group(1) if m else ""), pos)))
            pos += 1
    return out


def is_standing(topic: str, line: str) -> bool:
    return topic == "preferences" or (
        topic in RULE_TOPICS and bool(_RULE_RE.search(line)))


def select(notes: dict, query: str, budget: int = BUDGET,
           core_cap: int = CORE_CAP) -> tuple:
    """-> (standing, relevant): lists of (topic, line), each in file order,
    with the rendered size summing to <= budget overall and <= core_cap for the
    standing list."""
    items = _items(notes)
    cost = lambda it: len(it[0]) + len(it[1]) + 4   # "[topic] line\n"  # noqa: E731

    core, used = [], 0
    for it in sorted((i for i in items if is_standing(i[0], i[1])),
                     key=lambda i: i[2], reverse=True):
        if used + cost(it) <= min(core_cap, budget):
            core.append(it)
            used += cost(it)
    core_ids = {id(i) for i in core}

    q = _terms(query)
    rest = [i for i in items if id(i) not in core_ids]   # incl. over-cap rules
    scored = []
    if q and rest:
        toks = [(i, _terms(i[1])) for i in rest]
        df: dict = {}
        for _i, t in toks:
            for w in t:
                df[w] = df.get(w, 0) + 1
        n = len(toks)
        for i, t in toks:
            hit = q & t
            if hit:
                scored.append((sum(math.log(1 + n / df[w]) for w in hit), i))
    scored.sort(key=lambda s: (s[0], s[1][2]), reverse=True)
    floor = REL_FLOOR * scored[0][0] if scored else 0
    picked = []
    for sc, it in scored:
        if sc < floor or len(picked) >= MAX_RELEVANT:
            break
        if used + cost(it) <= budget:
            picked.append(it)
            used += cost(it)

    order = lambda its: [(t, ln) for t, ln, _k in sorted(  # noqa: E731
        its, key=lambda i: (list(notes).index(i[0]), i[2][1]))]
    return order(core), order(picked)


def render(standing: list, relevant: list) -> str:
    parts = []
    if standing:
        parts.append("STANDING RULES AND PREFERENCES (always on):\n"
                     + "\n".join(f"[{t}] {ln}" for t, ln in standing))
    if relevant:
        parts.append("NOTE LINES MOST RELEVANT TO THIS MESSAGE:\n"
                     + "\n".join(f"[{t}] {ln}" for t, ln in relevant))
    return "\n\n".join(parts)
