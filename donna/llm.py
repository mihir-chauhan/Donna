"""The one place Donna calls Claude: the Claude Agent SDK (Claude Code as a
library), so every call bills to the Max plan through the local Claude Code
login. Bulk jobs that name themselves (`job=`) may be sent to a free hosted
model instead once the day's Claude budget is spent (budget.py, freellm.py). ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN are stripped from the
environment the CLI child inherits — an exported key would silently outrank
the subscription login. The one exception: while the plan reports its limit
hit, the call runs on the Anthropic API key instead (claude_auth.py), and a
call the plan refused with its limit is made once more there.

Claude out altogether (any limit, spend cap, quota or sign-in refusal,
engine.claude_out): the same call is made again on GPT through the Codex CLI
with the same tools (codex_engine.py) and the engine flips to Codex, so the
next calls skip Claude until the monitor sees it answer again (engine.py).
Codex comes before the API key: the ChatGPT plan is already paid for. The
key is the last resort when Codex fails too.

Tests replace `run` / `text` here; nothing else in donna/ imports the SDK
at module load.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field

from . import budget, claude_auth, engine

log = logging.getLogger("donna.llm")

_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def strip_api_env() -> None:
    """Make the plan login the only credential (the SDK merges os.environ
    into the CLI's environment)."""
    for k in _KEYS:
        os.environ.pop(k, None)


@dataclass
class Result:
    text: str = ""
    session_id: str = ""
    cost_usd: float = 0.0
    turns: int = 0
    tool_calls: list = field(default_factory=list)   # [(name, input)]
    error: str = ""
    duration: float = 0.0
    on_key: bool = False        # ran on the API key (claude_auth.py)
    limit: str = ""             # the plan's limit notice, when it refused
    resets_at: float = 0.0
    engine: str = "claude"      # "codex" when GPT answered (codex_engine.py)


# Room for a tool result carrying an image (base64 in one JSON line); the
# SDK default of 1 MB crashed a task that opened a phone photo.
MAX_BUFFER = 32 * 1024 * 1024


async def run_async(prompt: str, system: str, *, model: str,
                    mcp_servers: dict = None, builtin_tools: list = None,
                    cwd: str = None, max_turns: int = 20, effort: str = None,
                    hooks: dict = None, add_dirs: list = None,
                    timeout: float = 300.0,
                    attachments: list = None, job: str = None) -> Result:
    """One Claude run. `job` names a bulk background job (budget.py): past
    the day's budget a plain-text one goes to a free hosted model instead,
    and while Claude reports its limit hit it fails at once."""
    eng = _engine()
    if job:
        early = await asyncio.to_thread(_bulk, prompt, system, job, not (
            mcp_servers or builtin_tools or attachments), timeout, eng == engine.CODEX)
        if early is not None:
            return early
    kw = dict(model=model, mcp_servers=mcp_servers, builtin_tools=builtin_tools,
              cwd=cwd, max_turns=max_turns, effort=effort, hooks=hooks,
              add_dirs=add_dirs, timeout=timeout, attachments=attachments)
    priority = claude_auth.BACKGROUND if job else claude_auth.PERSON
    source = job or "donna chat"
    kind = None if job else ("chat" if mcp_servers else "bulk")

    if eng == engine.CODEX:     # Claude is out: no round trip to it at all
        alt = await _codex(prompt, system, kind, source, **kw)
        if _answered(alt):
            return alt
        log.warning("Codex failed for %s; trying Claude", source)
        prompt = _after_tools(prompt, alt)      # what Codex already did happened

    def auth_env():             # the switch must never break a call: plan on trouble
        try:
            return claude_auth.env(priority)
        except Exception as e:
            log.warning("claude_auth unavailable (%s); using the plan", e)
            return {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "",
                    "DONNA_CLAUDE_MODE": claude_auth.PLAN}

    out = await _run_once(prompt, system, auth_env(), **kw)
    out_why = _out(out)
    if out_why and eng != engine.CODEX and engine.failover_on() and _codex_ready() \
            and engine.forced() != engine.CLAUDE:
        # Claude refused (limit, spend cap, quota, sign-in): this same call on
        # Codex now, and the next ones go there first (engine.py).
        try:
            engine.flip_to_codex(out_why, source=source)
        except Exception as e:
            log.warning("engine flip failed: %s", e)
        alt = await _codex(_after_tools(prompt, out), system, kind, source, **kw)
        if _answered(alt):
            log.warning("Claude out (%s); %s answered on Codex", out_why[:120], source)
            return alt
        prompt = _after_tools(prompt, alt)
    elif not out_why and engine.soft_error(out) and engine.failover_on() and _codex_ready() \
            and engine.forced() != engine.CLAUDE:
        alt = await _codex(_after_tools(prompt, out), system, kind, source, **kw)  # no flip
        if _answered(alt):
            return alt
        prompt = _after_tools(prompt, alt)
    try:
        retry = bool(out.limit and not out.on_key and
                     claude_auth.limit_hit(out.limit, resets_at=out.resets_at, source=source,
                                           priority=priority))
    except Exception as e:
        log.warning("claude_auth limit_hit failed: %s", e)
        retry = False
    if retry:
        log.warning("Claude plan limit hit; %s runs again on the API key", source)
        out = await _run_once(_after_tools(prompt, out), system, auth_env(), **kw)
    if out.on_key:
        try:
            claude_auth.spend(out.cost_usd, source)
            if out.error and claude_auth.key_problem(out.error):
                claude_auth.key_failed(out.error)
        except Exception as e:
            log.warning("claude_auth spend failed: %s", e)
    return out


def _engine() -> str:
    try:
        return engine.current()
    except Exception as e:      # the switch must never break a call
        log.warning("engine state unreadable (%s); using Claude", e)
        return engine.CLAUDE


def _answered(res) -> bool:
    return res is not None and not (res.error and not res.text)


def _after_tools(prompt: str, res) -> str:
    """Claude was cut off after it had already used tools: say so, so the
    retry doesn't do the same things twice (a reminder set twice)."""
    if res is None or not res.tool_calls or "effects HAPPENED" in prompt:
        return prompt
    import json
    done = "\n".join(f"- {n.replace('mcp__', '')}({json.dumps(i, default=str)[:200]})"
                     for n, i in res.tool_calls[:20])
    return (prompt + "\n\nSYSTEM NOTE: an earlier attempt at this turn was cut off, but it "
            "had already made these tool calls (their effects HAPPENED; don't repeat any that "
            "change something, just use or report them):\n" + done)


def _codex_ready() -> bool:
    try:
        from . import codex_engine
        return codex_engine.available()
    except Exception:
        return False


def _out(res: Result) -> str:
    try:
        return engine.result_out(res)
    except Exception:
        return ""


async def _codex(prompt: str, system: str, kind, source: str, **kw) -> Result | None:
    """The call on Codex (a failed one too: its tool calls matter); None when
    Codex couldn't even start."""
    try:
        from . import codex_engine
        if not codex_engine.available():
            log.warning("codex CLI missing; %s can't fail over", source)
            return None
        alt = await codex_engine.run_async(prompt, system, kind=kind, **kw)
    except Exception as e:
        log.warning("codex run failed for %s: %s", source, e)
        return None
    if alt.error and not alt.text:
        log.warning("codex refused %s: %s", source, alt.error[:200])
    return alt


async def _run_once(prompt: str, system: str, auth_env: dict, *, model: str,
                    mcp_servers: dict = None, builtin_tools: list = None,
                    cwd: str = None, max_turns: int = 20, effort: str = None,
                    hooks: dict = None, add_dirs: list = None,
                    timeout: float = 300.0, attachments: list = None) -> Result:
    import claude_agent_sdk as sdk
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                                  ResultMessage, TextBlock, ToolUseBlock,
                                  query)
    rate_event = getattr(sdk, "RateLimitEvent", ())
    strip_api_env()
    workdir = cwd or tempfile.mkdtemp(prefix="donna-")
    os.makedirs(workdir, exist_ok=True)
    opts = ClaudeAgentOptions(
        system_prompt=system,
        model=model,
        tools=list(builtin_tools or []),
        mcp_servers=mcp_servers or {},
        strict_mcp_config=True,
        permission_mode="bypassPermissions",
        setting_sources=[],
        cwd=workdir,
        max_turns=max_turns,
        hooks=hooks,
        add_dirs=list(add_dirs or []),
        max_buffer_size=MAX_BUFFER,
        env=dict(auth_env),
        settings=claude_auth.settings(auth_env),     # the key's apiKeyHelper (None on the plan)
    )
    if effort:
        opts.effort = effort
    out = Result()
    out.on_key = auth_env.get("DONNA_CLAUDE_MODE") == claude_auth.API
    rejected = [False]          # a rate-limit event said the plan refused
    texts = []
    started = time.monotonic()

    async def one_message():     # prompt + native image/document blocks
        yield {"type": "user", "parent_tool_use_id": None,
               "session_id": "default",
               "message": {"role": "user", "content": [
                   {"type": "text", "text": prompt}, *attachments]}}

    async def consume():
        async for m in query(prompt=one_message() if attachments else prompt,
                             options=opts):
            if isinstance(m, AssistantMessage):
                chunk = []
                for b in m.content:
                    if isinstance(b, TextBlock):
                        chunk.append(b.text)
                    elif isinstance(b, ToolUseBlock):
                        out.tool_calls.append((b.name, b.input))
                if chunk:
                    texts.append("".join(chunk))
            elif isinstance(m, ResultMessage):
                out.session_id = m.session_id
                out.cost_usd = m.total_cost_usd or 0.0
                out.turns = m.num_turns
                if m.is_error:
                    out.error = (m.subtype or "error") + (
                        ": " + "; ".join(m.errors) if m.errors else "")
                if m.result:
                    out.text = m.result
            elif rate_event and isinstance(m, rate_event):
                budget.note_rate_event(m.rate_limit_info)
                refused, resets = claude_auth.rate_refused(m.rate_limit_info)
                if refused and not out.on_key:
                    out.resets_at = resets or out.resets_at
                    rejected[0] = True
    try:
        await asyncio.wait_for(consume(), timeout=timeout)
    except asyncio.TimeoutError:
        out.error = f"timed out after {timeout:.0f}s"
    except Exception as e:      # the CLI transport (e.g. an oversized message)
        out.error = f"{type(e).__name__}: {str(e)[:300]}"
    if not out.text and texts:
        out.text = texts[-1]
    out.duration = time.monotonic() - started
    try:
        notice = next((t for t in (out.text, out.error.split(": ", 1)[-1])
                       if budget.is_limit(t)), None)
        if not notice and out.error and claude_auth.is_limit(out.error, error=True):
            notice = out.error
        if not notice and rejected[0] and (out.error or not out.text):
            notice = out.error or "rate limit event: rejected"
        if notice and not out.on_key:
            budget.note_limit(notice)
            out.limit = notice
        elif not out.error and not out.on_key:
            budget.note_ok()
            engine.note_claude_ok()
            claude_auth.plan_ok()
    except Exception as e:
        log.debug("budget feedback failed: %s", e)
    return out


def _bulk(prompt: str, system: str, job: str, plain: bool,
          timeout: float = 90.0, on_codex: bool = False) -> Result | None:
    """A bulk job's answer without Claude, or None to go on to Claude."""
    try:
        s = _settings()
        if plain and budget.route(job, s) == "free":
            from . import freellm
            started = time.monotonic()
            try:
                text, who = freellm.text(
                    prompt, system, s=s, timeout=min(timeout, 180.0),
                    private=job in (s.budget_private_jobs or []))
                log.info("%s ran on a free model (%s)", job, who)
                return Result(text=text, turns=1,
                              duration=time.monotonic() - started)
            except freellm.Unavailable as e:
                log.info("%s: no free model took it (%s)", job, str(e)[:160])
        until = budget.limited_until() if s.budget_enabled and not on_codex else 0
        if until and not claude_auth.api_active(claude_auth.BACKGROUND):
            return Result(error="Claude limit hit; holding until "
                          + time.strftime("%a %-I:%M %p", time.localtime(until)))
    except Exception as e:              # the budget must never break a call
        log.warning("budget routing failed for %s: %s", job, e)
    return None


def _settings():
    from . import settings as settingsmod
    return settingsmod.Settings.load()


def run(prompt: str, system: str, **kw) -> Result:
    """run_async from synchronous code (each call its own event loop)."""
    return asyncio.run(run_async(prompt, system, **kw))


EFFORTS = ("low", "medium", "high", "xhigh", "max")


def effort_for(job: str, settings=None) -> str | None:
    """The effort for one background job (settings.job_effort, config.json
    overrides); None, i.e. the model's default, when unset or not a level."""
    if settings is None:
        from . import settings as settingsmod
        settings = settingsmod.Settings.load()
    level = str((getattr(settings, "job_effort", None) or {}).get(job) or "")
    level = level.strip().lower()
    return level if level in EFFORTS else None


def text(prompt: str, system: str, model: str, timeout: float = 180.0,
         effort: str = None, job: str = None) -> str:
    """One text generation, no tools. Raises RuntimeError on failure."""
    res = run(prompt, system, model=model, builtin_tools=[], max_turns=1,
              timeout=timeout, effort=effort, job=job)
    if res.error and not res.text:
        raise RuntimeError(res.error)
    return res.text
