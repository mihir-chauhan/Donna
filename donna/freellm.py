"""Free hosted models for bulk text work (sorting, summaries, picks) when
Claude's budget for the day is spent (budget.py decides; llm.py calls this).

Nothing runs on this Mac and nothing is installed: each provider is one
HTTPS POST to its official OpenAI-style chat endpoint with the person's own
API key (free tier, made in the provider's console). No consumer-login reuse,
no proxy. Keys live in data/donna/secrets/free_llm.json (mode 600) or the
environment (GROQ_API_KEY, ...), and are only ever sent to their provider.

Providers are tried in settings.free_providers order. A job with personal
content (budget_private_jobs: mail, conversations) only goes to providers
whose terms say they don't train on or keep inputs (`private`). A provider
that rate-limits or errors cools down and the next one is tried; when none
can take the job the caller falls back to Claude.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request

from . import settings as settingsmod

log = logging.getLogger("donna.freellm")

# base: OpenAI-compatible root. prefer: model-id fragments, best first (the
# live /models list picks the first that exists; settings.free_models pins
# one). max_chars: the biggest prompt worth sending on the free tier.
PROVIDERS = {
    "cerebras": dict(base="https://api.cerebras.ai/v1", env="CEREBRAS_API_KEY",
                     private=True, max_chars=24_000,
                     prefer=["gpt-oss-120b", "qwen-3", "llama-3.3-70b",
                             "llama3.3-70b", "llama"],
                     keys_url="https://cloud.cerebras.ai"),
    "groq": dict(base="https://api.groq.com/openai/v1", env="GROQ_API_KEY",
                 private=True, max_chars=30_000,
                 prefer=["llama-3.3-70b-versatile", "gpt-oss-120b", "kimi",
                         "qwen", "llama-4", "llama"],
                 keys_url="https://console.groq.com/keys"),
    "gemini": dict(base="https://generativelanguage.googleapis.com/v1beta/openai",
                   env="GEMINI_API_KEY", private=False, max_chars=600_000,
                   prefer=["flash-latest", "flash"],
                   avoid=["lite", "image", "tts", "audio", "live", "embedding"],
                   keys_url="https://aistudio.google.com/apikey"),
    "openrouter": dict(base="https://openrouter.ai/api/v1",
                       env="OPENROUTER_API_KEY", private=False,
                       max_chars=300_000, prefer=["openrouter/free"],
                       fixed="openrouter/free",
                       keys_url="https://openrouter.ai/keys"),
}
UA = "donna-freellm/1 (personal assistant)"


class Unavailable(RuntimeError):
    """No free provider could take the job."""


def _secrets_path() -> str:
    return os.path.join(settingsmod.data_root(), "secrets", "free_llm.json")


def _state_path() -> str:
    d = os.path.join(settingsmod.data_root(), "budget")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "free_state.json")


def _load(path: str) -> dict:
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: str, data: dict, mode: int = 0o600) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


def key_for(name: str) -> str:
    return (_load(_secrets_path()).get(name)
            or os.environ.get(PROVIDERS[name]["env"]) or "").strip()


def set_key(name: str, key: str) -> None:
    if name not in PROVIDERS:
        raise ValueError(f"unknown provider {name!r}; one of "
                         + ", ".join(PROVIDERS))
    key = (key or "").strip()
    if key and (len(key) < 16 or any(c.isspace() for c in key)):
        raise ValueError("that doesn't look like an API key")
    keys = _load(_secrets_path())
    if key:
        keys[name] = key
    else:
        keys.pop(name, None)
    _save(_secrets_path(), keys)
    st = _load(_state_path())
    st.pop(name, None)                   # a new key starts with a clean slate
    _save(_state_path(), st)


def redact(text: str) -> str:
    """`text` with every saved provider key blanked (someone may have texted
    a key, and conversations are what reflect sends out)."""
    for name, key in _load(_secrets_path()).items():
        if isinstance(key, str) and len(key) >= 16:
            text = text.replace(key, f"[{name} key]")
    return text


def _order(s) -> list:
    return [n for n in (s.free_providers or list(PROVIDERS)) if n in PROVIDERS]


def _private_ok(name: str, s) -> bool:
    allowed = s.free_private_providers
    return name in allowed if allowed else PROVIDERS[name]["private"]


def usable(private: bool = False, s=None, now: float = None) -> list:
    """Providers that have a key, aren't cooling down and may see this job."""
    s = s or settingsmod.Settings.load()
    now = now or time.time()
    st = _load(_state_path())
    return [n for n in _order(s) if key_for(n)
            and float((st.get(n) or {}).get("until") or 0) <= now
            and (not private or _private_ok(n, s))]


def ready(private: bool = False, s=None) -> bool:
    return bool(usable(private, s))


def summary(s=None) -> str:
    s = s or settingsmod.Settings.load()
    st, now, parts = _load(_state_path()), time.time(), []
    for n in _order(s):
        if not key_for(n):
            parts.append(f"{n} (no key)")
            continue
        cool = float((st.get(n) or {}).get("until") or 0)
        note = (f"cooling down, {(st[n].get('why') or '')[:40]}" if cool > now
                else f"ready, {int((st.get(n) or {}).get('calls') or 0)} calls")
        parts.append(f"{n} ({note}{'' if _private_ok(n, s) else ', public data only'})")
    return "; ".join(parts) or "none configured"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Authorization header to another host."""

    def redirect_request(self, *a, **k):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http(url: str, key: str, body: dict = None, timeout: float = 60.0) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {key}", "User-Agent": UA,
                 "Content-Type": "application/json"},
        method="POST" if body is not None else "GET")
    with _OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def model_for(name: str, s=None, refresh: bool = False) -> str:
    """The model to use at a provider: pinned in settings.free_models, fixed
    by the provider entry, or the best match in its live model list (kept a
    day)."""
    s = s or settingsmod.Settings.load()
    p = PROVIDERS[name]
    pinned = (s.free_models or {}).get(name)
    if pinned:
        return pinned
    if p.get("fixed"):
        return p["fixed"]
    st = _load(_state_path())
    mine = st.setdefault(name, {})
    if mine.get("model") and not refresh \
            and time.time() - float(mine.get("model_at") or 0) < 86400:
        return mine["model"]
    data = _http(p["base"] + "/models", key_for(name), timeout=30)
    ids = [str(m.get("id") or "").removeprefix("models/")
           for m in data.get("data") or []]
    ids = [i for i in ids if i and not any(a in i.lower()
                                           for a in p.get("avoid", []))]
    pick = next((i for frag in p["prefer"] for i in sorted(ids, reverse=True)
                 if frag in i.lower()), None)
    if not pick:
        raise Unavailable(f"{name}: no usable model in its list")
    mine["model"], mine["model_at"] = pick, time.time()
    _save(_state_path(), st)
    return pick


def _cool(name: str, secs: float, why: str) -> None:
    st = _load(_state_path())
    mine = st.setdefault(name, {})
    mine["until"], mine["why"] = time.time() + secs, why[:200]
    mine["fails"] = int(mine.get("fails") or 0) + 1
    _save(_state_path(), st)
    log.info("free model %s cooling down %ds: %s", name, secs, why[:120])


def _ok(name: str) -> None:
    st = _load(_state_path())
    mine = st.setdefault(name, {})
    day = time.strftime("%Y-%m-%d")
    if mine.get("day") != day:
        mine["day"], mine["calls"] = day, 0
    mine["calls"] = int(mine.get("calls") or 0) + 1
    mine["fails"], mine["until"] = 0, 0
    _save(_state_path(), st)


def _call(name: str, prompt: str, system: str, s, timeout: float,
          max_tokens: int) -> str:
    p = PROVIDERS[name]
    try:
        body = {"model": model_for(name, s), "max_tokens": max_tokens,
                "messages": ([{"role": "system", "content": system}] if system
                             else []) + [{"role": "user", "content": prompt}]}
        data = _http(p["base"] + "/chat/completions", key_for(name), body,
                     timeout)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code == 404 or (e.code == 400 and "model" in detail.lower()):
            st = _load(_state_path())          # model retired: re-pick next time
            st.setdefault(name, {}).pop("model", None)
            _save(_state_path(), st)
        if e.code == 429:
            try:
                wait = float(e.headers.get("Retry-After") or 0)
            except ValueError:
                wait = 0
            fails = int((_load(_state_path()).get(name) or {}).get("fails") or 0)
            _cool(name, min(3600, max(wait, 60 * 2 ** min(fails, 5))),
                  "rate limited")
        elif e.code in (401, 403):
            _cool(name, 6 * 3600, f"key rejected ({e.code})")
        elif e.code == 413:
            pass                               # too big for it; not its fault
        else:
            _cool(name, 120, f"HTTP {e.code}")
        if e.code in (401, 403):
            detail = "key rejected"         # the body may echo part of the key
        raise Unavailable(f"{name}: HTTP {e.code} {detail}") from None
    except (OSError, ValueError) as e:         # network, timeout, bad JSON
        _cool(name, 120, type(e).__name__)
        raise Unavailable(f"{name}: {type(e).__name__}: {e}") from None
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        text = ""
    if not (text or "").strip():
        _cool(name, 120, "empty reply")
        raise Unavailable(f"{name}: empty reply")
    _ok(name)
    return text


def text(prompt: str, system: str = "", *, private: bool = False, s=None,
         timeout: float = 90.0, max_tokens: int = 4096) -> tuple:
    """(reply, provider) from the first free provider that answers. Raises
    Unavailable when none can (no key, cooling down, prompt too big)."""
    s = s or settingsmod.Settings.load()
    prompt, system = redact(prompt), redact(system or "")
    size, errors = len(prompt) + len(system), []
    deadline = time.monotonic() + timeout
    for name in usable(private, s):
        if size > PROVIDERS[name]["max_chars"]:
            errors.append(f"{name}: prompt too big ({size} chars)")
            continue
        try:
            left = deadline - time.monotonic()
            if left < 5:
                errors.append("out of time")
                break
            return _call(name, prompt, system, s, left, max_tokens), name
        except Unavailable as e:
            errors.append(str(e)[:160])
    raise Unavailable("; ".join(errors) or "no free provider is set up"
                      + (" for private jobs" if private else ""))


def replace_key(name: str, key: str, s=None) -> str:
    """Save a key and test it; a key that fails the test is not kept (the
    one that was there, if any, comes back)."""
    if not (key or "").strip():
        raise ValueError("no key given")
    old = _load(_secrets_path()).get(name) if name in PROVIDERS else None
    set_key(name, key)
    result = test(name, s)
    if result.startswith("ok"):
        return f"Saved the {name} key. Test: {result}"
    set_key(name, old or "")
    return (f"Not saved: the {name} key failed its test ({result[:120]})"
            + (". The earlier key is still in place." if old else "."))


def test(name: str, s=None) -> str:
    if name not in PROVIDERS:
        return "unknown provider"
    if not key_for(name):
        return f"no key yet (make one at {PROVIDERS[name]['keys_url']})"
    s = s or settingsmod.Settings.load()
    try:
        out = _call(name, "Reply with the single word: ready", "", s, 45, 32)
        return f"ok ({model_for(name, s)}): {out.strip()[:40]}"
    except Unavailable as e:
        return f"failed: {str(e)[:200]}"
