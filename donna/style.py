"""How each person texts, learned on the job — never hard-coded.

Every message they send updates cheap running stats (kept in their knowledge
base's state): length, emoji rate and favourites, capitalisation, end
punctuation, exclamation marks, slang/abbreviations, laughter. A plain-English
guide is derived from those stats alone (always available), and every
`style_refine_every` messages Claude refines it, from the stats and a sample
of their recent texts, into a short style guide. Both go into the system
prompt so Donna mirrors them: emojis if they use emojis, terse if they're
terse.
"""
from __future__ import annotations

import logging
import re
from collections import Counter

log = logging.getLogger("donna.style")

_EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF"
    "\U0001F900-\U0001F9FF❤✨⭐‼⁉]")
_WORD = re.compile(r"[A-Za-z']+")
SLANG = {"lol", "lmao", "lmfao", "u", "ur", "rn", "tbh", "idk", "omg", "ngl",
         "pls", "plz", "thx", "ty", "k", "kk", "btw", "imo", "fr", "bc", "cuz",
         "gonna", "wanna", "gotta", "ya", "yea", "yeah", "yep", "nah", "bro",
         "dude", "sus", "lowkey", "highkey", "bet", "tmrw", "tmr", "abt",
         "w/", "smth", "sth", "ppl", "msg", "srsly", "omw", "wyd", "hbu",
         "np", "jk", "ikr", "iirc", "fyi", "asap", "slay", "vibes", "literally",
         "haha", "hahaha", "hehe", "lolol", "xd"}
_LAUGH = re.compile(r"\b(lol+|lmao+|haha+|hehe+|ahaha+)\b", re.I)

EMPTY = {"n": 0, "chars": 0, "words": 0, "emoji_msgs": 0, "emojis": 0,
         "emoji_top": {}, "lower_start": 0, "all_lower": 0, "end_period": 0,
         "exclaim": 0, "question": 0, "ellipsis": 0, "laugh": 0,
         "slang": {}, "multi_line": 0, "caps_words": 0}


def update(stats: dict, text: str) -> dict:
    """Stats with one more message folded in (a new dict)."""
    s = {k: (dict(v) if isinstance(v, dict) else v)
         for k, v in {**EMPTY, **(stats or {})}.items()}
    text = str(text or "").strip()
    if not text:
        return s
    s["n"] += 1
    s["chars"] += len(text)
    words = _WORD.findall(text)
    s["words"] += len(words)
    emojis = _EMOJI.findall(text)
    if emojis:
        s["emoji_msgs"] += 1
        s["emojis"] += len(emojis)
        for e in emojis:
            s["emoji_top"][e] = s["emoji_top"].get(e, 0) + 1
    letters = [c for c in text if c.isalpha()]
    if letters and letters[0].islower():
        s["lower_start"] += 1
    if letters and not any(c.isupper() for c in letters):
        s["all_lower"] += 1
    stripped = _EMOJI.sub("", text).rstrip()
    if stripped.endswith(".") and not stripped.endswith("..."):
        s["end_period"] += 1
    if "!" in text:
        s["exclaim"] += 1
    if "?" in text:
        s["question"] += 1
    if "..." in text or "…" in text:
        s["ellipsis"] += 1
    if _LAUGH.search(text):
        s["laugh"] += 1
    if "\n" in text:
        s["multi_line"] += 1
    s["caps_words"] += sum(1 for w in words if len(w) > 2 and w.isupper())
    for w in (w.lower() for w in re.findall(r"[A-Za-z/']+", text)):
        if w in SLANG:
            s["slang"][w] = s["slang"].get(w, 0) + 1
    # keep the favourites maps small
    for key in ("emoji_top", "slang"):
        if len(s[key]) > 40:
            s[key] = dict(Counter(s[key]).most_common(30))
    return s


def _rate(s: dict, key: str) -> float:
    return s.get(key, 0) / s["n"] if s.get("n") else 0.0


def guide_from_stats(s: dict) -> str:
    """A short plain-English description of how they text (no Claude)."""
    if not s or s.get("n", 0) < 1:
        return ("No texts from them yet: keep it short, warm and natural, "
                "and adapt as you learn.")
    n = s["n"]
    avg_words = s["words"] / n
    lines = []
    if n < 5:
        lines.append(f"Early read (only {n} text{'s' if n > 1 else ''} so "
                     "far — a greeting or two says little about them. Mirror "
                     "lightly and adjust as you see more; until then, be "
                     "Donna: warm, confident, short):")
    if n < 5 and avg_words <= 6:
        lines.append("Short so far. Keep replies short too — but a short "
                     "reply still has personality and a step-ahead line.")
    elif avg_words <= 6:
        lines.append(f"Very terse (about {avg_words:.0f} words a text). Match "
                     "the length: a few words, one short text, no filler — "
                     "still with a dry, confident Donna edge.")
    elif avg_words <= 14:
        lines.append(f"Short texts (about {avg_words:.0f} words). Keep replies "
                     "brief.")
    else:
        lines.append(f"Writes fuller messages (about {avg_words:.0f} words). "
                     "Replies can be a bit fuller, still text-sized.")
    er = _rate(s, "emoji_msgs")
    top = [e for e, _ in Counter(s.get("emoji_top") or {}).most_common(5)]
    if er >= 0.35:
        lines.append(f"Uses emojis a lot ({er:.0%} of texts; favourites "
                     f"{' '.join(top)}). Use emojis naturally too, favouring "
                     "those.")
    elif er >= 0.1:
        lines.append(f"Uses an emoji now and then ({' '.join(top)}). An "
                     "occasional one is fine.")
    elif n < 5:
        lines.append("No emojis from them yet; go easy on them.")
    else:
        lines.append("Doesn't use emojis. Don't use them.")
    if _rate(s, "all_lower") >= 0.6 and n < 5:
        lines.append("Types in lowercase so far. Do the same.")
    elif _rate(s, "all_lower") >= 0.6:
        lines.append("Types in all lowercase. Do the same.")
    elif _rate(s, "lower_start") >= 0.6:
        lines.append("Mostly skips capital letters at the start. Casual "
                     "lowercase is fine.")
    else:
        lines.append("Uses normal capitalisation.")
    if _rate(s, "end_period") < 0.2:
        lines.append("Rarely ends a text with a period. Skip final periods.")
    if _rate(s, "exclaim") >= 0.3:
        lines.append("Uses exclamation marks freely — upbeat energy.")
    if _rate(s, "laugh") >= 0.2:
        lines.append("Laughs in text (lol/haha) — playful tone welcome.")
    slang = [w for w, c in Counter(s.get("slang") or {}).most_common(8)
             if c >= 2 and w not in ("haha", "hahaha")]
    if slang:
        lines.append("Their abbreviations/slang: " + ", ".join(slang)
                     + ". Mirror lightly, don't overdo it.")
    return " ".join(lines)


REFINE_SYSTEM = """You write a short texting-style guide for an assistant \
named Donna, describing how ONE person texts so Donna can mirror them. You \
get statistics about their messages and a sample of their recent texts. \
Write 3-6 short bullet-free sentences (under 90 words total): length, tone, \
emoji use (which ones), capitalisation, punctuation, slang, how warm/terse. \
Describe only what the evidence shows. Output just the guide text."""


def refine(stats: dict, samples: list, model: str,
           effort: str = None) -> str | None:
    """Claude's style guide from stats + sample texts, or None."""
    from . import llm
    shown = "\n".join(f"- {t[:200]}" for t in samples[-30:])
    prompt = (f"STATISTICS (from {stats.get('n', 0)} texts):\n"
              f"{guide_from_stats(stats)}\n\nRECENT TEXTS:\n{shown}")
    try:
        out = llm.text(prompt, REFINE_SYSTEM, model=model, effort=effort,
                       job="style")
    except Exception as e:
        log.info("style refine failed: %s", type(e).__name__)
        return None
    out = (out or "").strip()
    return out[:900] or None


def observe(kb, text: str) -> dict:
    """Fold one of their messages into their stats (cheap; before the turn,
    so even the first reply mirrors them)."""
    stats = update(kb.get("style_stats") or {}, text)
    kb.set("style_stats", stats)
    return stats


def maybe_refine(kb, settings) -> None:
    """Every `style_refine_every` messages, have Claude refine the guide."""
    stats = kb.get("style_stats") or {}
    if not stats:
        return
    every = max(5, int(getattr(settings, "style_refine_every", 20) or 20))
    last = int(kb.get("style_refined_at_n") or 0)
    if stats.get("n", 0) >= 5 and stats["n"] - last >= every:
        kb.set("style_refined_at_n", stats["n"])
        samples = [m["text"] for m in kb.recent(80) if m["role"] == "user"
                   and not m["text"].startswith("(call) ")]
        from . import llm
        guide = refine(stats, samples, settings.reflect_model,
                       effort=llm.effort_for("style", settings))
        if guide:
            kb.set("style_guide", guide)


def guide(kb) -> str:
    """What goes in the prompt: Claude's guide (if any) plus the live stats."""
    stats = kb.get("style_stats") or {}
    base = guide_from_stats(stats)
    refined = kb.get("style_guide") or ""
    if refined:
        return refined + "\nLive stats: " + base
    return base
