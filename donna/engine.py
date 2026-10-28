"""Which model engine Donna runs on: Claude (the default) or GPT through the
Codex CLI (codex_engine.py), and the switch between them.

The rule (a raw Claude limit message must never be texted back as an
answer, and the owner should never have to ask twice to "continue with
codex"):

  * Any Claude limit / spend / quota / auth refusal is a trigger
    (`claude_out`). The call that hit it is made again on Codex in the same
    turn (llm.py), and the engine flips to Codex so the next calls go there
    first, with no Claude round trip.
  * A monitor (`monitor_tick`, from Donna's housekeeping thread) probes
    Claude every few minutes: on Codex it switches back once a probe
    answers; on Claude it flips early when the plan says it's limited and
    the probe confirms.
  * The state is a file (data/donna/engine/state.json), so a restart, a
    launchd job and the task runner all agree.
  * The owner gets one notice per switch, and at most one repeat of the
    same switch per 6 hours (a limit that flaps must not spam them).
  * `codex_failover` (settings) off = Claude only, as before. `force` pins
    an engine by hand: `python -m donna engine force codex|claude|auto`.
  * `force pace` (use every plan's week evenly, to its reset): each call goes to the engine with more of this hour's slice
    left (pacing.choose); a used-up or refusing one is skipped. Claude's
    own refusal still flips to Codex as under auto.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import threading
import time

log = logging.getLogger("donna.engine")

CLAUDE, CODEX = "claude", "codex"
PACE = "pace"
NOTICE_GAP = 6 * 3600          # one repeat of the same switch per 6h at most
IDLE_PROBE = 15 * 60           # on Claude: probe when nothing ran on it for this long
HISTORY = 40
PROBE_MODEL = ""                # "" = the chat model (a limit may cover only Opus/Sonnet)
PROBES_TO_RETURN = 2           # answers in a row before switching back (no flapping)

_lock = threading.Lock()
_last_tick = [0.0]

# Claude refused the call itself: limits, spend caps, quota, billing, auth.
# Searched in an ERROR (anywhere), or in a short reply that opens like
# Claude Code's own notice ("You've hit your monthly spend limit · raise it
# at claude.ai/settings/usage ...") AND carries one of its marks.
OUT_RE = re.compile(
    r"you(?:'|’)ve (?:hit|reached) your (?:\S+ ){0,3}limit"
    r"|(?:usage|spend(?:ing)?|monthly|weekly|session|5-hour|five-hour|opus|sonnet|daily)"
    r" limits? (?:reached|hit|exceeded)"
    r"|(?:claude )?(?:ai )?usage limit reached|limit reached\|\d{9,}"
    r"|reached (?:your|its) (?:specified |monthly |weekly )?(?:api )?usage limits?"
    r"|regain access on|does not have access to claude|please (?:re-?)?log ?in again"
    r"|out of (?:extra )?usage|claude\.ai/settings/usage|raise it at claude\.ai"
    r"|credit balance (?:is )?too low|insufficient_quota|billing_error|quota exceeded"
    r"|rate_limit_error|api error:\s*(?:400 you have reached|401|403|429)\b"
    r"|invalid (?:x-)?api[ -]key|invalid_api_key|authentication_error|permission_error"
    r"|oauth token (?:has )?(?:expired|been revoked)"
    r"|please run /login|not logged in(?: ·|\s*[-:]\s*please run)|run `?claude (?:setup-token|login)",
    re.I)
# A reply that *opens* with one of these (one short word like "Sorry!" may
# come first) is a candidate notice ...
NOTICE_START = re.compile(
    r"\W{0,3}(?:\w{1,10}[!.,]\s+)?"
    r"(?:api error:|you(?:'|’)ve (?:hit|reached) your|you have reached your"
    r"|your organization|claude ai usage limit|(?:claude )?usage limit reached|credit balance"
    r"|invalid api key|oauth token|please run /login|not logged in|out of (?:extra )?usage"
    r"|(?:(?:opus|sonnet|claude)\s+)?(?:weekly|monthly|session|5-hour|daily|usage|opus|sonnet)\s+limit)",
    re.I)
# ... and it is Claude Code's only with one of its marks in it (a reply about
# "your daily spend limit on the trading bot" has none).
CC_MARK = re.compile(r"\bresets?\b|claude|anthropic|/login|/upgrade|/extra-usage|/usage"
                     r"|api error:|\|\d{9,}|regain access", re.I)
# Not Claude being out, just a bad moment: retried on Codex, no flip.
SOFT_RE = re.compile(r"overloaded_error|api error:?\s*(?:500|502|503|529)\b|internal server error",
                     re.I)


def claude_out(text: str = "", error: str = "", limit: str = "") -> str:
    """The refusal text when this Claude result means Claude can't be used
    (limit, spend cap, quota, auth), else ''. A long answer that merely talks
    about limits never counts."""
    if limit:
        return str(limit)[:300]
    err = str(error or "")
    if err and len(err) <= 8000 and OUT_RE.search(err):
        return err[:300]
    t = str(text or "").strip()
    if t and len(t) <= 400 and NOTICE_START.match(t) and OUT_RE.search(t) and CC_MARK.search(t):
        return t[:300]
    return ""


def result_out(res) -> str:
    """claude_out for an llm.Result. A reply that came with no error and
    after tool calls is an answer, not a refusal: only error/limit count then."""
    text = getattr(res, "text", "")
    if not getattr(res, "error", "") and getattr(res, "tool_calls", None):
        text = ""
    return claude_out(text, getattr(res, "error", ""), getattr(res, "limit", ""))


def soft_error(res) -> bool:
    """A transient Claude failure worth one Codex retry (no engine flip)."""
    err = str(getattr(res, "error", "") or "")
    return bool(err) and not getattr(res, "text", "") and bool(SOFT_RE.search(err))


def looks_like_notice(text: str) -> bool:
    """Would texting this send the owner a raw Claude error? (brain.py guard)"""
    return bool(claude_out(text=text)) or bool(
        re.match(r"\W{0,3}(?:api error:|resulterror|claude code returned an error)", str(text or ""), re.I))


# ------------------------------------------------------------------ state
def root() -> str:
    d = os.environ.get("DONNA_ENGINE_DIR")
    if not d:
        base = os.environ.get("DONNA_DATA_DIR") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "donna")
        d = os.path.join(base, "engine")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _path(name: str) -> str:
    return os.path.join(root(), name)


def _load() -> dict:
    try:
        with open(_path("state.json")) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    path = _path("state.json")
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


class _Locked:
    """Read-modify-write of state.json across threads and processes."""

    def __enter__(self):
        _lock.acquire()
        self.fh = open(_path("state.lock"), "w")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        self.state = _load()
        return self.state

    def __exit__(self, *exc):
        try:
            if exc[0] is None:
                _save(self.state)
        finally:
            self.fh.close()
            _lock.release()


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _settings():
    from . import settings as settingsmod
    return settingsmod.Settings.load()


def failover_on(s=None) -> bool:
    try:
        return bool(getattr(s or _settings(), "codex_failover", True))
    except Exception:
        return True


def current(s=None) -> str:
    """'codex' or 'claude': where the next call goes."""
    st = _load()
    force = st.get("force") or ""
    live = not _num(st.get("force_until")) or _num(st.get("force_until")) > time.time()
    if force in (CLAUDE, CODEX) and live:
        return force if (force == CLAUDE or failover_on(s)) else CLAUDE
    if not failover_on(s):
        return CLAUDE
    if st.get("engine") == CODEX:
        return CODEX
    if force == PACE and live:
        try:
            from . import pacing
            return CODEX if pacing.choose(s) == CODEX else CLAUDE
        except Exception as e:
            log.warning("pacing unavailable (%s); using Claude", e)
    return CLAUDE


def forced() -> str:
    st = _load()
    f = st.get("force") or ""
    if f in (CLAUDE, CODEX, PACE) and (not _num(st.get("force_until")) or
                                 _num(st.get("force_until")) > time.time()):
        return f
    return ""


def status() -> dict:
    st = _load()
    st.setdefault("engine", CLAUDE)
    st["current"] = current()
    return st


def _when(ts: float) -> str:
    return time.strftime("%a %-I:%M %p", time.localtime(ts)) if ts else "?"


def _short(why: str) -> str:
    w = str(why or "").lower()
    if "monthly spend" in w or "spend limit" in w:
        return "monthly spend limit"
    if "weekly" in w:
        return "weekly limit"
    if "api usage limits" in w or "credit" in w or "quota" in w or "billing" in w:
        return "API spend/quota limit"
    if re.search(r"login|oauth|token|api[ -]key|authentication|401|403", w):
        return "sign-in problem"
    return "usage limit"


def _history(st: dict, to: str, why: str, source: str, now: float) -> None:
    st["history"] = (st.get("history") or [])[-(HISTORY - 1):] + [
        {"at": now, "to": to, "why": str(why)[:160], "source": str(source)[:60]}]


def _notify(text: str) -> None:
    """One notice to the owner through Donna's notify queue (proactive.request)."""
    log.info("engine notice: %s", text)
    if os.environ.get("DONNA_ENGINE_NO_TEXT"):
        return
    try:
        from . import proactive
        proactive.request("notify", text=text)
    except Exception as e:
        log.info("engine notice not queued: %s", e)


def flip_to_codex(why: str, source: str = "", now: float = None) -> bool:
    """Claude is out: the next calls go to Codex. True when this flipped."""
    now = now or time.time()
    if not failover_on() or forced() == CLAUDE:
        return False
    from . import claude_auth
    until = 0.0
    try:
        until = claude_auth.reset_time(why, now) or 0.0
    except Exception:
        pass
    text = None
    with _Locked() as st:
        fresh = st.get("engine") != CODEX
        st["last_out"], st["last_out_why"] = now, str(why)[:300]
        if until:
            st["until"] = until
        if not fresh:
            return False
        st.update(engine=CODEX, since=now, why=str(why)[:300], until=until or 0,
                  probe_fails=0, probe_oks=0)
        _history(st, CODEX, why, source, now)
        notes = st.setdefault("notices", {})
        if now - _num(notes.get(CODEX)) > NOTICE_GAP:
            notes[CODEX] = now
            text = (f"Claude is out ({_short(why)}"
                    + (f", resets {_when(until)}" if until else "")
                    + "). I've switched to Codex (GPT) and everything keeps working: "
                    "calendar, email, AJAP, reminders, tasks. I'll switch back by myself "
                    "once Claude answers again.")
    log.warning("engine -> codex (%s, from %s)", str(why)[:160], source or "?")
    if text:
        _notify(text)
    return True


def flip_to_claude(why: str = "probe answered", source: str = "monitor",
                   now: float = None) -> bool:
    now = now or time.time()
    text = None
    with _Locked() as st:
        if st.get("engine") != CODEX:
            return False
        was = _num(st.get("since"))
        st.update(engine=CLAUDE, since=now, why=str(why)[:300], until=0, probe_fails=0,
                  probe_oks=0, last_claude_ok=now)
        _history(st, CLAUDE, why, source, now)
        notes = st.setdefault("notices", {})
        if now - _num(notes.get(CLAUDE)) > NOTICE_GAP:
            notes[CLAUDE] = now
            hrs = (now - was) / 3600 if was else 0
            text = ("Claude is back, so I'm on Claude again"
                    + (f" (was on Codex for {hrs:.1f}h)" if hrs >= 0.1 else "") + ".")
    log.warning("engine -> claude (%s)", why)
    try:                    # the plan answered: stop paying for the API key
        from . import claude_auth
        if claude_auth.status().get("mode") == claude_auth.API:
            claude_auth.force(claude_auth.PLAN)
    except Exception as e:
        log.info("claude_auth back to plan failed: %s", e)
    if text:
        _notify(text)
    return True


def force(to: str, hours: float = 0.0, now: float = None) -> str:
    """Pin an engine by hand ('auto' unpins)."""
    now = now or time.time()
    with _Locked() as st:
        if to == "auto":
            st.pop("force", None)
            st.pop("force_until", None)
        elif to in (CLAUDE, CODEX, PACE):
            st["force"], st["force_until"] = to, (now + hours * 3600 if hours else 0)
            _history(st, f"force {to}", "by hand", "cli", now)
        else:
            raise ValueError("engine must be claude, codex, pace or auto")
    return f"engine = {current()} (force: {to})"


def note_claude_ok(now: float = None) -> None:
    """A Claude call just worked (llm.py). Cheap: writes at most once a minute."""
    now = now or time.time()
    st = _load()
    if now - _num(st.get("last_claude_ok")) < 60 and st.get("engine") != CODEX:
        return
    with _Locked() as s:
        s["last_claude_ok"] = now


def note_codex(ok: bool, detail: str = "", now: float = None) -> None:
    now = now or time.time()
    try:
        with _Locked() as st:
            key = "last_codex_ok" if ok else "last_codex_fail"
            st[key] = now
            if not ok:
                st["last_codex_error"] = str(detail)[:300]
    except Exception:
        pass


def codex_refusing(now: float = None, fresh: float = 30 * 60) -> str:
    """Codex's last refusal (its plan's usage limit, a lost login) when it
    hasn't answered since and the limit hasn't lifted yet (its "try again
    at ..." time, else `fresh` seconds): the error, else "". Calls use it to
    skip a Codex that would leave Donna mute."""
    now = now or time.time()
    st = _load()
    fail, ok = _num(st.get("last_codex_fail")), _num(st.get("last_codex_ok"))
    err = str(st.get("last_codex_error") or "")
    if not fail or fail <= ok:
        return ""
    from . import codex_engine
    if not codex_engine.codex_out(err):
        return ""
    until = codex_engine.reset_time(err, now=fail)
    if until:
        return err if now < until else ""
    return err if now - fail < fresh else ""


# ------------------------------------------------------------------ probe
def probe(timeout: float = 60.0) -> tuple:
    """Ask Claude (the plan, never the paid key) for one word. (ok, detail)."""
    import asyncio
    from . import claude_auth, llm
    env = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "",
           "DONNA_CLAUDE_MODE": claude_auth.PLAN}
    t0 = time.monotonic()
    try:
        s = _settings()
        model = PROBE_MODEL or getattr(s, "chat_model", "") or "claude-sonnet-5-5"
        if "opus" in str(_load().get("why") or "").lower():     # an Opus-only limit
            model = getattr(s, "task_model", "") or "claude-opus-5-5"
        res = asyncio.run(llm._run_once("Reply with the single word OK.",
                                        "You are a health check. Reply OK.", env,
                                        model=model, builtin_tools=[], max_turns=1,
                                        effort="low", timeout=timeout))
    except Exception as e:
        return False, f"probe failed: {e}"
    secs = time.monotonic() - t0
    out = result_out(res)
    if out:
        return False, out
    if res.error or not (res.text or "").strip():
        return False, res.error or "empty reply"
    return True, f"answered in {secs:.1f}s"


def _record_probe(ok: bool, detail: str, now: float) -> int:
    with _Locked() as st:
        st["last_probe"], st["last_probe_ok"], st["last_probe_detail"] = now, ok, str(detail)[:300]
        st["probe_fails"] = 0 if ok else int(st.get("probe_fails") or 0) + 1
        st["probe_oks"] = int(st.get("probe_oks") or 0) + 1 if ok else 0
        if ok:
            st["last_claude_ok"] = now
        return st["probe_oks"]


def _claude_looks_limited(now: float) -> str:
    """Signals (without spending a call) that the plan is refusing."""
    try:
        from . import budget
        until = budget.limited_until()
        if until and until > now:
            return "budget: Claude limit noted until " + _when(until)
    except Exception:
        pass
    try:
        from . import claude_auth
        cs = claude_auth.status()
        if cs.get("mode") == claude_auth.API and _num(cs.get("until")) > now \
                and not claude_auth.api_active(claude_auth.PERSON):
            return "claude_auth: plan limited, API key capped or refused"
    except Exception:
        pass
    return ""


def claude_refused(now: float = None, within: float = 3600.0) -> str:
    """Claude's own refusal (noted by flip_to_codex, or a failed probe that was a refusal)
    with nothing since that says it is back (no Claude call worked, no probe answered): its
    stated reset is still ahead, or the refusal is under `within` seconds old."""
    now = now or time.time()
    st = _load()
    out = _num(st.get("last_out"))
    if st.get("last_probe_ok") is False and claude_out(error=str(st.get("last_probe_detail") or "")):
        out = max(out, _num(st.get("last_probe")))
    if not out or _num(st.get("last_claude_ok")) >= out:
        return ""
    if _num(st.get("until")) > now:
        return "engine: Claude refused, resets " + _when(_num(st.get("until")))
    if now - out < within:
        return "engine: Claude refused " + str(int((now - out) / 60)) + " min ago"
    return ""


def monitor_tick(now: float = None, s=None, prober=None, force_run: bool = False) -> str:
    """One look at Claude (rate-limited to engine_monitor_secs). Returns what it did."""
    now = now or time.time()
    s = s or _settings()
    if not failover_on(s):
        return "off"
    every = float(getattr(s, "engine_monitor_secs", 300.0) or 300.0)
    if not force_run and now - _last_tick[0] < every:
        return "wait"
    _last_tick[0] = now
    st = _load()
    if st.get("force") in (CLAUDE, CODEX):
        return "forced"
    prober = prober or probe
    if st.get("engine") == CODEX:
        ok, detail = prober()
        oks = _record_probe(ok, detail, now)
        if ok and oks >= PROBES_TO_RETURN:
            flip_to_claude(f"probe: {detail} ({oks} in a row)", now=now)
            return "back to claude"
        if ok:
            _last_tick[0] = now - every + 60     # confirm a minute from now
            return f"claude answered ({oks}/{PROBES_TO_RETURN})"
        return "still out: " + str(detail)[:80]
    why = _claude_looks_limited(now)
    idle = now - max(_num(st.get("last_claude_ok")), _num(st.get("last_probe"))) > IDLE_PROBE
    if not why and not idle:
        return "claude ok"
    ok, detail = prober()
    _record_probe(ok, detail, now)
    if ok:
        return "claude ok (probed)"
    if claude_out(error=detail):
        try:
            from . import codex_engine
            if not codex_engine.available():
                return "claude out, codex missing"
        except Exception:
            pass
        flip_to_codex(detail, source="monitor", now=now)
        return "flipped to codex"
    return "probe failed (not a limit): " + str(detail)[:80]


def report() -> str:
    st = status()
    lines = [f"Engine: {st['current']}"
             + (f" (forced: {st['force']})" if st.get("force") else ""),
             f"Since: {_when(_num(st.get('since')))}  why: {str(st.get('why') or '-')[:120]}"]
    if st.get("until"):
        lines.append(f"Claude said it resets: {_when(_num(st['until']))}")
    if st.get("last_probe"):
        lines.append(f"Last probe: {_when(_num(st['last_probe']))} "
                     f"{'OK' if st.get('last_probe_ok') else 'refused'}: "
                     f"{str(st.get('last_probe_detail') or '')[:100]}")
    for h in (st.get("history") or [])[-6:]:
        lines.append(f"  {_when(_num(h.get('at')))} -> {h.get('to')}: {str(h.get('why'))[:90]}")
    return "\n".join(lines)


def main(argv: list) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="donna engine")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status")
    f = sub.add_parser("force")
    f.add_argument("to", choices=[CLAUDE, CODEX, PACE, "auto"])
    f.add_argument("--hours", type=float, default=0.0)
    sub.add_parser("probe")
    sub.add_parser("tick")
    a = ap.parse_args(argv)
    if a.cmd == "force":
        print(force(a.to, a.hours))
    elif a.cmd == "probe":
        ok, detail = probe()
        print(("OK " if ok else "OUT ") + detail)
    elif a.cmd == "tick":
        print(monitor_tick(force_run=True))
    else:
        print(report())
    return 0
