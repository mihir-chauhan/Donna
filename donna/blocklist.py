"""Names a person never wants to hear about again, enforced in code.

A rule in a prompt is a request; this is the filter. When the owner asks
Donna never to bring someone up again, a prompt alone tends to leak (an old
calendar item or a "known fixed item" carries the name back in). So every
text Donna sends (daemon.send), what she says on a call, and the briefing's
text, PDF and inputs (proactive.py) drop each sentence that names them.

The list is config only: settings.never_mention, {person id: [regex, ...]},
empty by default. Keep the patterns narrow (a full name, "call with <first
name>") so someone else with the same first name still gets through.
"""
from __future__ import annotations

import json
import re

_ZW = re.compile("[\u200b-\u200f\u2060\ufeff\u00ad]")
# Sentence ends (not after "Prof." / "Dr." ...), and "; " clauses.
_SENT = re.compile(r"(?<!\bProf\.)(?<!\bDr\.)(?<!\bMr\.)(?<!\bMs\.)(?<!\bMrs\.)(?<!\bSt\.)"
                   r"(?<=[.!?])\s+|;\s+")


def pattern(person_id: str, settings=None):
    """The compiled regex for this person (settings.never_mention), or None."""
    table = getattr(settings, "never_mention", None) if settings is not None else None
    pats = (table if isinstance(table, dict) else {}).get(person_id) or []
    if not pats:
        return None
    return re.compile("|".join(f"(?:{p})" for p in pats), re.I)


def scrub(text: str, rx) -> str:
    """Text without the sentences (and list lines) that match; never a
    leftover fragment."""
    if rx is None or not text:
        return text
    text = _ZW.sub("", str(text))           # "Ja\u200bne" is still Jane
    if not rx.search(re.sub(r"\s+", " ", text)):
        return text
    # A name split over lines is joined, so its line is dropped like any other.
    text = rx.sub(lambda m: m.group(0).replace("\n", " "), text)
    out = []
    for line in str(text).splitlines():
        if not rx.search(line):
            out.append(line)
            continue
        kept = [s for s in _SENT.split(line) if s and not rx.search(s)]
        rest = " ".join(kept).strip()
        if len(re.findall(r"[A-Za-z0-9]+", rest)) >= 2 and len(re.sub(r"\W", "", rest)) >= 5:
            out.append(rest)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def drop(obj, rx):
    """A JSON-like structure without the list items that mention a blocked
    name; strings are scrubbed, dicts walked."""
    if rx is None:
        return obj
    if isinstance(obj, str):
        return scrub(obj, rx)
    if isinstance(obj, list):
        return [drop(x, rx) for x in obj
                if not (isinstance(x, (str, dict, list)) and rx.search(_flat(x)))]
    if isinstance(obj, dict):
        return {k: drop(v, rx) for k, v in obj.items()}
    return obj


def _flat(x) -> str:
    try:
        return x if isinstance(x, str) else json.dumps(x, default=str)
    except Exception:
        return str(x)
