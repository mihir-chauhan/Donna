"""What an application actually cost.

Prices are per million tokens. Cached input is billed at 0.1x the input rate on
reads and 1.25x on writes, which is the whole reason the caching work pays off —
so the estimate has to account for them separately or it badly overstates cost.
"""
from __future__ import annotations


import datetime

CACHE_READ_MULTIPLIER = 0.1
CACHE_WRITE_MULTIPLIER = 1.25

# model -> {input, output, intro?: {until (inclusive, ISO date), input, output}}
MODEL_PRICES = {
    # OpenAI GPT-6 Astra — the computer-use engine. $10/$50 per MTok; cached
    # input reads bill at 0.1x (CACHE_READ_MULTIPLIER), and OpenAI's automatic
    # caching has no write premium (we report cache_write=0), so the shared
    # cost_usd formula is already correct for it.
    "gpt-6-astra": {"input": 10.0, "output": 50.0},
    "claude-fable-5": {"input": 10.0, "output": 50.0},
    "claude-mythos-5": {"input": 10.0, "output": 50.0},
    "claude-opus-5": {"input": 5.0, "output": 25.0},
    "claude-opus-4-8": {"input": 5.0, "output": 25.0},
    "claude-opus-4-7": {"input": 5.0, "output": 25.0},
    "claude-opus-4-6": {"input": 5.0, "output": 25.0},
    "claude-sonnet-5": {"input": 3.0, "output": 15.0,
                        "intro": {"until": "2026-08-31",
                                  "input": 2.0, "output": 10.0}},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0},
    "claude-haiku-4-5": {"input": 1.0, "output": 5.0},
}


def rates(model: str, when: datetime.date = None):
    """(input, output) $ per 1M tokens, or None for a model we don't know."""
    entry = MODEL_PRICES.get((model or "").strip())
    if entry is None:
        return None
    intro = entry.get("intro")
    if intro:
        when = when or datetime.date.today()
        until = datetime.date.fromisoformat(intro["until"])
        if when <= until:
            return intro["input"], intro["output"]
    return entry["input"], entry["output"]


def cost_usd(model: str, usage: dict, when: datetime.date = None):
    """Cost of one application from accumulated usage, or None if unpriceable.

    `usage` keys: input, output, cache_read, cache_write (all token counts).
    """
    r = rates(model, when)
    if r is None or not usage:
        return None
    in_rate, out_rate = r
    return (
        usage.get("input", 0) * in_rate
        + usage.get("cache_read", 0) * in_rate * CACHE_READ_MULTIPLIER
        + usage.get("cache_write", 0) * in_rate * CACHE_WRITE_MULTIPLIER
        + usage.get("output", 0) * out_rate
    ) / 1_000_000


def fmt(cost) -> str:
    """Short display form; sub-cent costs still need to be visible."""
    if cost is None:
        return ""
    if cost < 0.01:
        return "<$0.01"
    return f"${cost:,.2f}"
