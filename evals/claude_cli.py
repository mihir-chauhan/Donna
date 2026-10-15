"""An instrumented stand-in for `ajap.claudecode.run_text`.

The eval calls AJAP's real entry points (LocalAnswerer.answer and friends);
the only thing swapped is the bottom of the stack, so every `claude -p` call
runs the exact command AJAP builds (`claudecode.text_command`, same system
prompt, no tools, no settings, empty cwd, API key stripped) with one change:
`--output-format json` instead of `text`, so the reply carries the served
model, token usage, stop reason and the CLI's own cost figure. Optional
`--effort` is appended for cost hillclimbs.

Each call lands in the current case's `Calls` (thread-local), which the flow
turns into the trace and the row's model/usage/cost. Transient failures
(rate limits, overload, 5xx) are retried with jittered backoff and counted;
anything else propagates to LocalAnswerer exactly as the real run_text would,
and is recorded so the case is filed as a harness error rather than scored
as the model choosing not to answer.
"""
from __future__ import annotations

import json
import random
import subprocess
import tempfile
import threading
import time

from ajap import claudecode

_local = threading.local()
TRANSIENT = ("rate limit", "rate_limit", "429", "overloaded", "529", "500 ",
             "502", "503", "timeout while", "ECONNRESET", "socket hang up")
MAX_ATTEMPTS = 4


class Calls:
    """Everything one case sent to Claude."""

    def __init__(self, deadline: float, effort: str = ""):
        self.deadline = deadline
        self.effort = effort
        self.calls = []        # one dict per completed call
        self.failures = []     # one dict per failed call (after retries)
        self.retries = 0

    # aggregates for the row
    def models(self) -> set:
        return {c["model"] for c in self.calls if c.get("model")}

    def usage(self) -> dict:
        keys = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens")
        return {k: sum(int(c["usage"].get(k) or 0) for c in self.calls) for k in keys}

    def cost(self) -> float:
        return round(sum(float(c.get("cost_usd") or 0) for c in self.calls), 6)

    def latency(self) -> float:
        return round(sum(float(c.get("latency_s") or 0) for c in self.calls), 3)

    def stop_reasons(self) -> list:
        return [c.get("stop_reason") for c in self.calls]


def begin(deadline: float, effort: str = "") -> Calls:
    _local.calls = Calls(deadline, effort)
    return _local.calls


def current() -> Calls | None:
    return getattr(_local, "calls", None)


def served_model(payload: dict, requested: str = "") -> str:
    """The model that actually answered. The CLI can bill a small helper
    model alongside the main one (seen: a Haiku entry next to Sonnet on a
    reply of a few tokens), so the entry matching the requested model wins;
    otherwise the one with the most output tokens, which the caller then
    flags as a substitution."""
    usage = payload.get("modelUsage") or {}
    if not usage:
        return ""
    for name in usage:
        if requested and model_matches(requested, name):
            return name
    return max(usage.items(), key=lambda kv: kv[1].get("outputTokens", 0))[0]


def model_matches(requested: str, served: str) -> bool:
    """`sonnet` must be served by a claude-sonnet-*, `claude-opus-5-5` by
    claude-opus-5-5[-date]; anything else is a silent substitution."""
    requested, served = (requested or "").lower(), (served or "").lower()
    if not served:
        return False
    if requested in ("", "default"):
        return True
    if requested in ("sonnet", "opus", "haiku", "fable"):
        return f"-{requested}-" in served or served.startswith(f"claude-{requested}")
    return served.startswith(requested)


def run_json(prompt: str, system: str, model: str = "", timeout: float = 120.0,
             effort: str = "", schema: dict | None = None) -> dict:
    """One `claude -p` call; returns the parsed JSON envelope plus latency.
    Raises RuntimeError / subprocess.TimeoutExpired like run_text."""
    command = claudecode.text_command(prompt, system, model)
    i = command.index("--output-format")
    command[i + 1] = "json"
    if effort:
        command += ["--effort", effort]
    if schema is not None:
        command += ["--json-schema", json.dumps(schema)]
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ajap-eval-") as workdir:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, cwd=workdir, env=claudecode._env(),
                              timeout=timeout)
    latency = time.monotonic() - started
    try:
        payload = json.loads(done.stdout or "{}")
    except ValueError:
        payload = {}
    if done.returncode != 0 or payload.get("is_error"):
        raise RuntimeError((payload.get("result") or done.stderr or done.stdout
                            or f"claude exited {done.returncode}").strip()[:300])
    payload["_latency_s"] = round(latency, 3)
    return payload


def call_with_retries(prompt: str, system: str, model: str, timeout: float,
                      effort: str = "", schema: dict | None = None,
                      calls: Calls | None = None) -> dict:
    """run_json with jittered backoff on transient errors. With `calls`,
    every attempt (and the sleeps) stays inside the case deadline."""
    last = None
    for attempt in range(MAX_ATTEMPTS):
        limit = timeout
        if calls is not None:
            limit = min(timeout, calls.deadline - time.monotonic())
            if limit <= 1:
                raise subprocess.TimeoutExpired("claude", 0)
        try:
            return run_json(prompt, system, model, limit, effort, schema)
        except RuntimeError as e:
            last = e
            if not any(t.lower() in str(e).lower() for t in TRANSIENT) \
                    or attempt == MAX_ATTEMPTS - 1:
                raise
            if calls is not None:
                calls.retries += 1
            time.sleep(min(30.0, 2 ** attempt) * (0.5 + random.random()))
    raise last  # pragma: no cover


def run_text(prompt: str, system: str, model: str = "",
             timeout: float = claudecode.TEXT_TIMEOUT_SECS) -> str:
    """Drop-in for claudecode.run_text, recording into the current case."""
    calls = current()
    if calls is None:
        raise RuntimeError("evals.claude_cli.run_text called outside a case")
    remaining = calls.deadline - time.monotonic()
    if remaining <= 1:
        calls.failures.append({"class": "timeout", "error": "case wall-clock ceiling"})
        raise subprocess.TimeoutExpired("claude", 0)
    try:
        payload = call_with_retries(prompt, system, model, min(timeout, remaining),
                                    calls.effort, calls=calls)
    except subprocess.TimeoutExpired as e:
        calls.failures.append({"class": "timeout", "error": f"call timed out ({e.timeout}s)"})
        raise
    except Exception as e:
        # anything else (OSError, ...) too: LocalAnswerer swallows it and
        # returns None, which must not be scored as a deliberate blank
        calls.failures.append({"class": "harness_or_serving",
                               "error": f"{type(e).__name__}: {e}"[:300]})
        raise
    served = served_model(payload, model)
    entry = {"system": system, "prompt": prompt, "requested_model": model,
             "model": served, "usage": payload.get("usage") or {},
             "cost_usd": payload.get("total_cost_usd"),
             "stop_reason": payload.get("stop_reason"),
             "latency_s": payload["_latency_s"], "reply": payload.get("result") or "",
             "billed_models": sorted(payload.get("modelUsage") or {})}
    calls.calls.append(entry)
    if not model_matches(model, served):
        calls.failures.append({"class": "model_mismatch",
                               "error": f"asked for {model!r}, served {served!r}"})
        raise RuntimeError(f"served model {served!r} is not {model!r}")
    return entry["reply"]
