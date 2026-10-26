"""Which credential every Claude call uses: the Claude plan (the default) or
an Anthropic API key (the fallback), and the switch between them: plan
first, the key second.

    plan   the Claude Code login (Max plan usage). Always the default.
    api    the plan said "You've hit your ... limit" (or refused a call in a
           rate-limit event): the CLI gets ANTHROPIC_API_KEY instead, and the
           plan's OAuth token is blanked for that child only. Lasts until the
           reset time the plan reported (else an hour), then flips back to the
           plan on its own. If the plan is still limited, the next call sees
           the limit again and switches again (one quick failed call).

Every call site asks `env()` for the child's credential variables and reports
back what happened: `limit_hit()` on a limit message, `spend()` with the
dollars a call cost while on the key, `key_failed()` when the key is refused.

Spend guard: API dollars are counted per local day in state.json (Claude
Code's own total_cost_usd per call, or an estimate from token counts at list
price). At the daily cap (config `daily_cap_usd`, default $20) the key stops
being used: calls go back to the plan and fail with the plan's limit message
as before (nothing burns silently). Background work (bulk jobs, AJAP, tasks
Donna started herself) may use only `background_share` of the cap, so chat
and the tasks the owner asked for always have room. The owner gets a notice
when the switch to the key happens, when it flips back, and at 50% / 100% of
the cap.

Days are counted in local time (DONNA_TZ, an IANA zone name, overrides).

The key lives in a mode-600 env file (~/.config/donna/claude-fallback.env,
DONNA_CLAUDE_KEY_FILE overrides; ANTHROPIC_FALLBACK_API_KEY in the
environment wins). It is never written to state, logs or notices.

    python -m donna claude-auth                  where things stand
    python -m donna claude-auth set daily_cap_usd 25
    python -m donna claude-auth force api|plan   switch by hand (until reset/1h)
    python -m donna claude-auth test             one tiny call on the key

Stdlib only (it also runs as a plain script).
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import logging
import os
import re
import sys
import threading
import time

log = logging.getLogger("donna.claude_auth")

PLAN, API = "plan", "api"
PERSON, BACKGROUND = "person", "background"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY_FILES = (os.path.expanduser("~/.config/donna/claude-fallback.env"),)
KEY_HELPER = os.path.join(REPO, "donna", "bin", "claude-key")
KEY_VAR = "ANTHROPIC_FALLBACK_API_KEY"
DEFAULT_HOLD = 3600.0          # no reset time given: try the plan again after this
KEY_RETRY = 3600.0             # a refused key is tried again after this
HISTORY = 30
TZ = os.environ.get("DONNA_TZ", "")    # "" = the machine's local time
DEFAULTS = {"enabled": True, "daily_cap_usd": 20.0, "background_share": 0.6,
            "notify": True}

# The CLI's own limit wording ("You've hit your session limit · resets
# 11:20pm (America/Chicago)", "You've hit your limit", "Claude AI usage
# limit reached|1760000000"), and a 429 on the plan. Matched only against a
# short result/error, never against a long answer that talks about limits.
LIMIT_RE = re.compile(
    r"\W{0,3}(?:api error:?\s*)?(?:you(?:'|\u2019)ve hit your (?:\S+ ){0,3}limit"
    r"|(?:claude )?(?:ai )?usage limit reached|out of (?:extra )?usage"
    r"|(?:weekly|5-hour|five-hour|session|opus) limit (?:reached|hit))", re.I)
# In an error (never in an answer) a few more forms count: a 429 on the plan.
ERROR_LIMIT_RE = re.compile(
    r"you(?:'|\u2019)ve hit your (?:\S+ ){0,3}limit|usage limit reached|rate_limit_error"
    r"|api error:?\s*429\b|limit reached\|\d{9,}", re.I)   # a 429 from Anthropic, not any site
CREDIT_RE = re.compile(r"credit balance (?:is )?too low|billing_error|insufficient_quota", re.I)
KEY_RE = re.compile(r"invalid (?:x-)?api[ -]key|invalid_api_key|authentication_error"
                    r"|permission_error|api key.{0,20}(?:revoked|disabled)", re.I)
# "resets 11:20pm (America/Chicago)", and the weekly forms with a date:
# "resets Oct 30, 5pm (...)", "resets Oct 30 at 5:00pm", "resets Thu 5pm".
RESET_AT_RE = re.compile(r"resets\s+(?:on\s+)?(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?"
                         r"(?:([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+)?(?:at\s+)?"
                         r"(\d{1,2})(?::(\d\d))?\s*(am|pm)"
                         r"(?:\s*\(([A-Za-z_]+(?:/[A-Za-z_/+-]+)?)\))?", re.I)
MONTHS = {m: i + 1 for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
RESET_EPOCH_RE = re.compile(r"\|(\d{10})\b")
SECRET_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")
MAX_LIMIT_TEXT = 300

# $ per million tokens (input, output, cache read), Anthropic list prices
# (claude-api skill, 2026-09-25). Cache writes: 1.25x (5 min) / 2x (1 h) input.
PRICES = {"fable": (10.0, 50.0, 0.25), "mythos": (10.0, 50.0, 0.25),
          "opus-5-5": (4.0, 20.0, 0.20), "opus": (5.0, 25.0, 0.50),
          "sonnet-5": (2.0, 10.0, 0.20), "sonnet": (3.0, 15.0, 0.30),
          "haiku": (1.0, 5.0, 0.10)}

_lock = threading.Lock()


# ----------------------------------------------------------------- storage
def root() -> str:
    d = os.environ.get("DONNA_CLAUDE_AUTH_DIR")
    if not d:
        base = os.environ.get("DONNA_DATA_DIR") or os.path.join(REPO, "data", "donna")
        d = os.path.join(base, "claude_auth")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _path(name: str) -> str:
    return os.path.join(root(), name)


def _load(name: str) -> dict:
    try:
        with open(_path(name)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(name: str, data: dict) -> None:
    path = _path(name)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


class _Locked:
    """Read-modify-write of state.json across processes (Donna, launchd jobs,
    AJAP all share it)."""

    def __enter__(self):
        _lock.acquire()
        self.fh = open(_path("state.lock"), "w")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        self.state = _load("state.json")
        return self.state

    def __exit__(self, *exc):
        try:
            if exc[0] is None:
                _save("state.json", self.state)
        finally:
            self.fh.close()
            _lock.release()


def config() -> dict:
    out = dict(DEFAULTS)
    out.update({k: v for k, v in _load("config.json").items() if k in DEFAULTS})
    if os.environ.get("DONNA_CLAUDE_API_CAP_USD"):
        try:
            out["daily_cap_usd"] = float(os.environ["DONNA_CLAUDE_API_CAP_USD"])
        except ValueError:
            pass
    return out


def set_config(name: str, value: str) -> str:
    if name not in DEFAULTS:
        raise ValueError("one of: " + ", ".join(DEFAULTS))
    want = type(DEFAULTS[name])
    try:
        val = json.loads(value)
    except ValueError:
        val = value
    if want is float and isinstance(val, int) and not isinstance(val, bool):
        val = float(val)
    if type(val) is not want:
        raise ValueError(f"{name} takes a {want.__name__}")
    if name == "daily_cap_usd" and val < 0:
        raise ValueError("daily_cap_usd can't be negative")
    if name == "background_share" and not 0 <= val <= 1:
        raise ValueError("background_share is a fraction from 0 to 1")
    raw = _load("config.json")
    raw[name] = val
    _save("config.json", raw)
    return f"{name} = {json.dumps(val)}"


# --------------------------------------------------------------------- key
def key() -> str:
    """The fallback key ('' when none). Never log the return value."""
    k = (os.environ.get(KEY_VAR) or "").strip()
    if k:
        return k
    paths = [os.environ["DONNA_CLAUDE_KEY_FILE"]] if os.environ.get("DONNA_CLAUDE_KEY_FILE") \
        else list(KEY_FILES)
    for path in paths:
        try:
            with open(os.path.expanduser(path)) as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("export "):
                        line = line[7:].strip()
                    if line.startswith(KEY_VAR + "="):
                        return line.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            continue
    return ""


def redact(text) -> str:
    """Text with any Anthropic key blanked (for anything that gets logged)."""
    text = str(text or "")
    k = key()
    if k and k in text:
        text = text.replace(k, "[key]")
    return SECRET_RE.sub("sk-ant-[redacted]", text)


# ------------------------------------------------------------------- days
def _tz():
    if not TZ:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(TZ)
    except Exception:            # py3.8 on an old host, or a bad name: local time
        return None


def day(now: float = None) -> str:
    return dt.datetime.fromtimestamp(now or time.time(), _tz()).strftime("%Y-%m-%d")


def _when(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, _tz()).strftime("%a %-I:%M %p")


def reset_time(text: str, now: float = None) -> float | None:
    """The epoch the plan's limit lifts, from its message ('resets 11:20pm
    (America/Chicago)' or 'limit reached|1760000000'); None if not said."""
    now = now or time.time()
    text = str(text or "")
    m = RESET_EPOCH_RE.search(text)
    if m and float(m.group(1)) > now:
        return float(m.group(1))
    m = RESET_AT_RE.search(text)
    if not m:
        return None
    mon_name, mday, hh, mm, ampm, zone = m.groups()
    month = MONTHS.get((mon_name or "")[:3].lower()) if mon_name else None
    if mon_name and not month:          # "resets at 5pm" style words that aren't months
        return None
    tz = _tz()
    if zone:
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(zone)
        except Exception:
            pass
    hour = int(hh) % 12 + (12 if ampm.lower() == "pm" else 0)
    here = dt.datetime.fromtimestamp(now, tz)
    at = here.replace(hour=hour, minute=int(mm or 0), second=0, microsecond=0)
    if month:
        try:
            at = at.replace(month=month, day=int(mday))
        except ValueError:
            return None
        if at <= here - dt.timedelta(days=1):      # "Jan 2" said in late December
            at = at.replace(year=at.year + 1)
        return at.timestamp() if at > here else None
    if at <= here:
        at += dt.timedelta(days=1)
    return at.timestamp()


# -------------------------------------------------------------- detection
def is_limit(text, error: bool = False) -> bool:
    """Is this the plan's own limit notice? A result text counts only when
    it opens with the wording and is short (an answer that talks about limits
    is not one); an error text (`error=True`) may carry it anywhere."""
    text = str(text or "").strip()
    if not text or len(text) > (600 if error else MAX_LIMIT_TEXT):
        return False
    return bool((ERROR_LIMIT_RE.search if error else LIMIT_RE.match)(text))


def rate_refused(info) -> tuple:
    """(refused?, resets_at) for a Claude Code rate-limit event (SDK
    RateLimitInfo or the raw dict): `rejected` and not carried by overage."""
    get = (info.get if isinstance(info, dict) else lambda k, d=None: getattr(info, k, d))
    status = get("status")
    overage = get("isUsingOverage") or get("is_using_overage")
    resets = get("resetsAt") or get("resets_at")
    try:
        resets = float(resets) if resets else None
    except (TypeError, ValueError):
        resets = None
    return (status == "rejected" and not overage), resets


def key_problem(text) -> str:
    """'credit' / 'key' when the API refused the key itself, else ''."""
    text = str(text or "")
    if CREDIT_RE.search(text):
        return "credit"
    if KEY_RE.search(text):
        return "key"
    return ""


# ------------------------------------------------------------------ spend
def estimate_usd(model: str, usage: dict) -> float:
    """List-price dollars for one message's token counts."""
    m = str(model or "").lower()
    pin, pout, pread = next((p for k, p in PRICES.items() if k in m), PRICES["opus-5-5"])
    u = usage if isinstance(usage, dict) else {}
    n = lambda k: float(u.get(k) or 0)
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    h1, m5 = float(cc.get("ephemeral_1h_input_tokens") or 0), float(cc.get("ephemeral_5m_input_tokens") or 0)
    if not (h1 or m5):
        m5 = n("cache_creation_input_tokens")
    return (n("input_tokens") * pin + n("output_tokens") * pout
            + n("cache_read_input_tokens") * pread + m5 * pin * 1.25 + h1 * pin * 2.0) / 1e6


def spent_today(state: dict = None, now: float = None) -> float:
    state = _load("state.json") if state is None else state
    return float(((state.get("spend") or {}).get(day(now)) or {}).get("usd") or 0.0)


def _cap_for(priority: str, cfg: dict) -> float:
    cap = float(cfg["daily_cap_usd"])
    return cap * float(cfg["background_share"]) if priority == BACKGROUND else cap


def headroom(priority: str = PERSON, now: float = None) -> float:
    """API dollars this kind of work may still spend today."""
    return max(0.0, _cap_for(priority, config()) - spent_today(now=now))


def spend(usd: float, source: str = "", now: float = None, estimated: bool = False) -> None:
    """Count API dollars (only call this for calls that ran on the key)."""
    try:
        usd = float(usd or 0)
    except (TypeError, ValueError):
        return
    if usd <= 0:
        return
    now = now or time.time()
    cfg = config()
    with _Locked() as st:
        days = st.setdefault("spend", {})
        for d in sorted(days)[:-14]:            # two weeks is plenty
            days.pop(d, None)
        today = days.setdefault(day(now), {"usd": 0.0, "calls": 0, "estimated_usd": 0.0, "by": {}})
        before = float(today.get("usd") or 0)
        today["usd"] = round(before + usd, 6)
        today["calls"] = int(today.get("calls") or 0) + 1
        if estimated:
            today["estimated_usd"] = round(float(today.get("estimated_usd") or 0) + usd, 6)
        src = (source or "other")[:60]
        today.setdefault("by", {})[src] = round(float(today["by"].get(src) or 0) + usd, 6)
        cap = float(cfg["daily_cap_usd"])
        marks = today.setdefault("notified", [])
        for frac in (0.5, 1.0):
            tag = str(int(frac * 100))
            if cap and before < cap * frac <= today["usd"] and tag not in marks:
                marks.append(tag)
                if frac >= 1.0:
                    _notice(f"Claude API spend hit today's ${cap:.0f} cap (${today['usd']:.2f}). "
                            "I've stopped using the API key; work waits for the plan to reset"
                            + (f" ({_when(_num(st.get('until')))})" if _num(st.get("until")) > now else "")
                            + ". Raise it with: python -m donna claude-auth set daily_cap_usd N", cfg)
                else:
                    _notice(f"Claude API spend is at 50% of today's ${cap:.0f} cap "
                            f"(${today['usd']:.2f}), plan still limited.", cfg)


# ------------------------------------------------------------------- mode
def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def enabled(cfg: dict = None) -> bool:
    return bool((cfg or config())["enabled"]) and bool(key())


def _blocked(st: dict, now: float) -> bool:
    return _num(st.get("key_blocked_until")) > now


def _flip_back(st: dict, now: float, why: str) -> None:
    st["mode"], st["since"] = PLAN, now
    st["history"] = (st.get("history") or [])[-(HISTORY - 1):] + [
        {"at": now, "to": PLAN, "why": why}]


def mode(priority: str = PERSON, now: float = None) -> str:
    """'api' when this call should use the key, else 'plan'."""
    now = now or time.time()
    st = _load("state.json")
    if st.get("mode") != API:
        return PLAN
    if _num(st.get("until")) <= now:
        with _Locked() as s:
            if s.get("mode") == API and _num(s.get("until")) <= now:
                _flip_back(s, now, "the plan's limit reset")
                # one text per 6h at most: a guessed reset (no time given) can flip
                # back and forth hourly while a weekly limit lasts
                if now - _num(s.get("last_back_notice")) > 6 * 3600:
                    s["last_back_notice"] = now
                    _notice(f"Back on the Claude plan (its limit reset). API spend today: "
                            f"${spent_today(s, now):.2f}.", config(), quiet_hours_ok=True)
        return PLAN
    cfg = config()
    if not enabled(cfg) or _blocked(st, now):
        return PLAN
    if spent_today(st, now) >= _cap_for(priority, cfg):
        return PLAN                 # the cap: back on the (limited) plan, i.e. stop
    return API


def api_active(priority: str = PERSON) -> bool:
    return mode(priority) == API


def env(priority: str = PERSON, now: float = None) -> dict:
    """The credential variables for one Claude CLI child, as overrides on top
    of its inherited environment (empty string = unset for the CLI). On the
    key, the plan's tokens are blanked and the key itself comes from
    `settings()` (an apiKeyHelper), never from the environment: the shell
    commands an agent runs can't see it, and permission modes stay as they are
    (CLAUDE_CODE_SUBPROCESS_ENV_SCRUB would force bypassPermissions off)."""
    if mode(priority, now) == API and key():
        return {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "",
                "CLAUDE_CODE_OAUTH_TOKEN": "", "DONNA_CLAUDE_MODE": API}
    return {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "", "DONNA_CLAUDE_MODE": PLAN}


def on_key(overrides) -> bool:
    return bool(overrides) and overrides.get("DONNA_CLAUDE_MODE") == API


def settings(overrides) -> str | None:
    """Claude Code `--settings` JSON for a child on the key (None on the plan):
    the apiKeyHelper that prints the key from its 600 file."""
    if not on_key(overrides):
        return None
    return json.dumps({"apiKeyHelper": KEY_HELPER})


def cli_args(overrides) -> list:
    """`claude -p` arguments for a child on the key ([] on the plan)."""
    s = settings(overrides)
    return ["--settings", s] if s else []


def apply_env(base: dict, overrides: dict) -> dict:
    """`base` (a full environment) with `overrides` applied for a subprocess:
    an empty override removes the variable."""
    out = dict(base)
    for k, v in overrides.items():
        if v:
            out[k] = v
        else:
            out.pop(k, None)
    return out


def limit_hit(text: str = "", resets_at: float = None, source: str = "",
              priority: str = PERSON, now: float = None) -> bool:
    """The plan refused a call with its limit. Remember until when and move to
    the key. True when the call should be made again on the key now."""
    now = now or time.time()
    until = resets_at if resets_at and resets_at > now else reset_time(text, now)
    until = until or now + DEFAULT_HOLD
    cfg = config()
    with _Locked() as st:
        fresh = st.get("mode") != API
        st["mode"], st["until"] = API, max(until, _num(st.get("until")) if not fresh else until)
        st["limit_text"] = redact(text)[:200]
        if fresh:
            st["since"] = now
            st["history"] = (st.get("history") or [])[-(HISTORY - 1):] + [
                {"at": now, "to": API, "why": redact(text)[:120] or "rate limit event",
                 "source": source[:60]}]
        ok_key = enabled(cfg)
        room = spent_today(st, now) < _cap_for(priority, cfg)
        blocked = _blocked(st, now)
        last = _num(st.get("last_switch_notice"))
        if fresh and ok_key and now - last > 6 * 3600:
            st["last_switch_notice"] = now
            left = max(0.0, float(cfg["daily_cap_usd"]) - spent_today(st, now))
            _notice("Claude plan limit hit"
                    + (f" (resets {_when(st['until'])})" if resets_at or reset_time(text, now) else "")
                    + ". Everything now runs on the Anthropic API key until then; "
                    f"cap ${float(cfg['daily_cap_usd']):.0f}/day (${left:.2f} left today). "
                    "I switch back to the plan by myself.", cfg)
    if fresh:
        log.warning("Claude plan limit hit (%s); using the API key until %s",
                    source or "?", _when(until))
    return ok_key and room and not blocked


def plan_ok(now: float = None) -> bool:
    """A call on the plan just answered: its limit is over (raised, or reset
    early), so stop sending work to the paid key. True when this flipped."""
    now = now or time.time()
    if _load("state.json").get("mode") != API:
        return False
    with _Locked() as st:
        if st.get("mode") != API:
            return False
        _flip_back(st, now, "a call on the plan answered")
        st["until"] = 0
    log.warning("the Claude plan answered again; back on the plan (no more API key)")
    return True


def key_failed(text: str, now: float = None) -> None:
    """The API refused the key (no credit, revoked): stop using it for a while."""
    now = now or time.time()
    why = key_problem(text) or "refused"
    with _Locked() as st:
        fresh = not _blocked(st, now)
        st["key_blocked_until"], st["key_blocked_why"] = now + KEY_RETRY, why
    if fresh:
        log.warning("the Claude API key was refused (%s); not using it for an hour", why)
        _notice("The Anthropic API key was refused ("
                + ("no credit left" if why == "credit" else "invalid or revoked")
                + "), so work waits for the Claude plan. I'll try the key again in an hour.",
                config())


def force(to: str, hours: float = 1.0, now: float = None) -> str:
    now = now or time.time()
    with _Locked() as st:
        if to == API:
            st["mode"], st["since"], st["until"] = API, now, now + hours * 3600
            st["history"] = (st.get("history") or [])[-(HISTORY - 1):] + [
                {"at": now, "to": API, "why": "forced by hand"}]
        else:
            _flip_back(st, now, "forced by hand")
            st["until"] = 0
        st.pop("key_blocked_until", None)
    return f"mode = {to}"


# ---------------------------------------------------------------- notices
def _notice(text: str, cfg: dict, quiet_hours_ok: bool = False) -> None:
    """Tell the owner (through Donna's notify queue; notices.jsonl is the
    record when no Donna runs here). Never carries the key."""
    text = redact(text)
    log.info("notice: %s", text)
    rec = {"at": time.time(), "text": text, "host": os.uname().nodename,
           "id": f"{time.time_ns()}-{os.getpid()}"}
    try:
        fd = os.open(_path("notices.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        log.warning("notice not saved: %s", e)
    _queue_text(text, cfg)


def _queue_text(text: str, cfg: dict) -> None:
    if not cfg.get("notify") or os.environ.get("DONNA_CLAUDE_AUTH_NO_TEXT"):
        return
    try:
        try:
            from . import proactive
        except ImportError:         # run as a script
            from donna import proactive
        proactive.request("notify", text=redact(text))
    except Exception as e:          # no Donna here: the file is the record
        log.info("notice not queued for a text: %s", e)


def notices_since(ts: float) -> list:
    out = []
    try:
        with open(_path("notices.jsonl")) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if _num(r.get("at")) > ts:
                    out.append(r)
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- helpers
def run_with_fallback(call, priority: str = BACKGROUND, source: str = ""):
    """Run `call(env_overrides)` -> (result, text_to_check, cost_usd_or_None,
    error_text). On the plan's limit, switch and run it once more on the key.
    Spend is counted when it ran on the key. Returns the last result."""
    for attempt in (0, 1):
        ov = env(priority)
        on_key = ov.get("DONNA_CLAUDE_MODE") == API
        result, text, cost, err = call(ov)
        if on_key:
            if cost:
                spend(cost, source)
            if key_problem(err or text):
                key_failed(err or text)
            return result
        notice = text if is_limit(text) else (err if is_limit(err, error=True) else None)
        if attempt == 0 and notice and limit_hit(notice, source=source, priority=priority):
            continue
        return result
    return result


def status(now: float = None) -> dict:
    now = now or time.time()
    st = _load("state.json")
    cfg = config()
    m = mode(PERSON, now)
    st = _load("state.json")
    return {"mode": m, "stored_mode": st.get("mode", PLAN),
            "until": _num(st.get("until")), "since": _num(st.get("since")),
            "key_present": bool(key()), "enabled": bool(cfg["enabled"]),
            "key_blocked_until": _num(st.get("key_blocked_until")),
            "daily_cap_usd": float(cfg["daily_cap_usd"]),
            "background_share": float(cfg["background_share"]),
            "spent_today_usd": round(spent_today(st, now), 4),
            "by_today": ((st.get("spend") or {}).get(day(now)) or {}).get("by") or {},
            "limit_text": st.get("limit_text") or "",
            "history": (st.get("history") or [])[-5:]}


def report() -> str:
    s = status()
    now = time.time()
    lines = [f"Claude credential: {s['mode'].upper()}"
             + (f" (API key until {_when(s['until'])}, then back to the plan)" if s["mode"] == API else
                " (the plan; the API key takes over if the plan's limit is hit)")]
    if s["stored_mode"] == API and s["mode"] == PLAN:
        lines.append("  plan is limited but the key is held back (cap reached, key refused or off)")
    lines.append(f"Fallback key: {'present' if s['key_present'] else 'MISSING'}"
                 + ("" if s["enabled"] else " (switch disabled)")
                 + (f"; refused, retry {_when(s['key_blocked_until'])}" if s["key_blocked_until"] > now else ""))
    lines.append(f"API spend today: ${s['spent_today_usd']:.2f} of ${s['daily_cap_usd']:.2f} cap "
                 f"(background work may use {s['background_share']:.0%})")
    for src, usd in sorted(s["by_today"].items(), key=lambda kv: -kv[1])[:6]:
        lines.append(f"  ${usd:.2f}  {src}")
    for h in s["history"]:
        lines.append(f"  {_when(h['at'])} -> {h['to']}: {h.get('why', '')[:80]}")
    return "\n".join(lines)


def test_key(timeout: float = 90.0) -> str:
    """One tiny call on the key through the Claude CLI and the apiKeyHelper
    (about $0.01): says which credential the CLI used and what it cost."""
    import subprocess
    import tempfile
    if not key():
        return "no key"
    ov = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "", "CLAUDE_CODE_OAUTH_TOKEN": "",
          "DONNA_CLAUDE_MODE": API}
    cmd = ["claude", "-p", "Reply with the word ok.", "--model", "claude-haiku-4-5",
           "--tools", "", "--strict-mcp-config", "--setting-sources", "",
           "--no-session-persistence", "--output-format", "stream-json", "--verbose",
           *cli_args(ov)]
    with tempfile.TemporaryDirectory(prefix="donna-keytest-") as d:
        try:
            done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  cwd=d, env=apply_env(os.environ, ov), timeout=timeout)
        except (OSError, subprocess.SubprocessError) as e:
            return f"failed: {type(e).__name__}"
    source, res = "?", {}
    for line in done.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "system" and ev.get("subtype") == "init":
            source = ev.get("apiKeySource") or "?"
        elif ev.get("type") == "result":
            res = ev
    cost = _num(res.get("total_cost_usd"))
    if cost and source == "apiKeyHelper":
        spend(cost, "key test")
    if not res:
        return "failed: " + redact(done.stderr or done.stdout)[-200:]
    return (("ok" if not res.get("is_error") else "error") + f" via {source}: "
            f"{redact(res.get('result'))[:80]!r} (${cost:.4f})")


def main(argv: list) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m donna claude-auth")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status")
    sub.add_parser("json")
    s = sub.add_parser("set")
    s.add_argument("name")
    s.add_argument("value")
    f = sub.add_parser("force")
    f.add_argument("to", choices=(API, PLAN))
    f.add_argument("--hours", type=float, default=1.0)
    sub.add_parser("test")
    a = ap.parse_args(argv)
    if a.cmd == "set":
        try:
            print(set_config(a.name, a.value))
        except ValueError as e:
            print(e)
            return 2
        return 0
    if a.cmd == "force":
        print(force(a.to, a.hours))
        return 0
    if a.cmd == "json":
        print(json.dumps(status()))
        return 0
    if a.cmd == "test":
        print(test_key())
        return 0
    print(report())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
