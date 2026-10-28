"""Donna on GPT: every kind of Claude run (a chat turn, a call, a background
task, a bulk job) made through the Codex CLI instead, with the same tools.

`codex exec --json` is driven non-interactively, signed in with ChatGPT (no
API key: the OpenAI variables are stripped, as in ajap/codexcli.py). Donna's
tools are in-process SDK MCP servers (create_sdk_mcp_server); Codex can't
reach those, so a per-run bridge serves them over a unix socket and Codex
spawns donna/bin/codex_mcp_proxy.py for each one (a stdio MCP server that
only forwards JSON-RPC). Every bridged call goes through the same PreToolUse
and PostToolUse hooks the Claude run would have had: approvals for sending
and spending, private paths, task isolation, the action log.

Codex's own shell is disabled; the shell is a bridged `bash` tool, so a
command passes the same gates as Claude's Bash. Files are written with
Codex's apply_patch inside its workspace-write sandbox (the run's folder
and add_dirs); web search is Codex's own.

`CodexClient` has ClaudeSDKClient's shape (connect, query, receive_messages,
receive_response, interrupt, disconnect) and yields the SDK's message types,
so tasks.py and calls.py run unchanged on it. `run_async` is the one-shot
form llm.py uses; it returns an llm.Result.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import uuid

log = logging.getLogger("donna.codex")

PROXY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", "codex_mcp_proxy.py")
CANDIDATES = ("/opt/homebrew/bin/codex", "/usr/local/bin/codex",
              os.path.expanduser("~/.local/bin/codex"),
              os.path.expanduser("~/.npm-global/bin/codex"))
STRIPPED_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE",
                "OPENAI_ORG_ID", "OPENAI_ORGANIZATION", "OPENAI_PROJECT", "OPENAI_PROJECT_ID",
                "AZURE_OPENAI_API_KEY", "CODEX_HOME_OVERRIDE",
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
# Side channels that would act outside Donna's gates. NOT code_mode_host: in
# codex 0.157 it is what hosts MCP tools (off = Donna has no tools at all;
# its tool calls still come through the bridge and its hooks).
DISABLED = ("shell_tool", "unified_exec", "browser_use", "browser_use_external",
            "computer_use", "image_generation", "apps", "plugins", "multi_agent",
            "memories", "hooks", "goals", "tool_suggest", "in_app_browser")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
SHELL_SERVER = "shell"
# Tools that make something the person must see before a yes counts.
DRAFT_TOOLS = ("email_draft", "create_draft", "draft_email", "draft_reply")
CODEX_ENGINE = "codex"
SHELL_MAX_SECS = 600
OUTPUT_CAP = 30000
# Codex's own refusals (the ChatGPT plan's limits, a lost login).
CODEX_OUT_RE = re.compile(r"usage limit|rate limit|quota|not logged in|login|unauthorized|401|"
                          r"exceeded|too many requests", re.I)

def codex_out(text: str) -> bool:
    """Is this Codex's own refusal (the ChatGPT plan's limit, a lost login)?"""
    t = str(text or "")
    return bool(t) and len(t) <= 2000 and bool(CODEX_OUT_RE.search(t))


# "... or try again at Nov 4th, 2026 8:34 PM." (local time), or just "at 8:34 PM".
RESET_AT_RE = re.compile(r"try again at\s+(?:([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+"
                         r"(?:(\d{4}),?\s+)?)?(\d{1,2}):(\d\d)\s*(am|pm)\b", re.I)
# "... try again in 3 days 2 hours 5 minutes." / "in 1 day, 4 hours and 9 minutes".
_SPAN = r"\d+\s*(?:days?|hours?|hrs?|minutes?|mins?|seconds?|secs?)\b"
RESET_IN_RE = re.compile(r"try again in\s+(" + _SPAN + r"(?:\s*,?\s*(?:and\s+)?" + _SPAN + r")*)",
                         re.I)
SPAN_PART_RE = re.compile(r"(\d+)\s*(d|h|m|s)", re.I)
SPAN_SECS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def reset_time(text: str, now: float = None) -> float | None:
    """When Codex says its limit lifts (epoch), from its refusal; None if not said."""
    import datetime as dt
    from . import claude_auth
    now = now or time.time()
    rel = RESET_IN_RE.search(str(text or ""))
    if rel:
        secs = sum(int(n) * SPAN_SECS[u.lower()] for n, u in SPAN_PART_RE.findall(rel.group(1)))
        return now + secs if secs > 0 else None
    m = RESET_AT_RE.search(str(text or ""))
    if not m:
        return None
    mon_name, mday, year, hh, mm, ampm = m.groups()
    month = claude_auth.MONTHS.get((mon_name or "")[:3].lower()) if mon_name else None
    if mon_name and not month:
        return None
    here = dt.datetime.fromtimestamp(now, claude_auth._tz())
    try:
        at = here.replace(hour=int(hh) % 12 + (12 if ampm.lower() == "pm" else 0),
                          minute=int(mm), second=0, microsecond=0)
        if month:
            at = at.replace(year=int(year) if year else here.year, month=month, day=int(mday))
            if not year and at <= here - dt.timedelta(days=1):     # "Jan 2" said in December
                at = at.replace(year=at.year + 1)
        elif at <= here:
            at += dt.timedelta(days=1)
    except ValueError:
        return None
    return at.timestamp() if at > here else None


NOTE = ("\n\n[Engine note: you are Donna running on GPT through the Codex CLI because "
        "Claude is unavailable right now. You have the SAME tools as usual: Donna's tools "
        "are the MCP tools listed to you (servers donna, caps, donna_task); run shell "
        "commands with the `shell` server's `bash` tool (it is gated exactly like Claude's "
        "Bash). Mentions of Claude's built-in tools map like this: Bash -> shell.bash; "
        "Read/Glob/Grep -> shell.bash (cat, ls, rg); Write/Edit -> apply_patch (or "
        "shell.bash); WebSearch/WebFetch -> your web search or the web tools listed; the "
        "Agent tool and skills -> do the work yourself, a skill's SKILL.md is under "
        "~/.claude/skills/<name>/ (open and follow it). Never mention this note, Codex or "
        "GPT unless asked; just do the job.]")


def binary() -> str | None:
    if os.environ.get("DONNA_CODEX_DISABLE"):
        return None
    for path in (os.environ.get("DONNA_CODEX_BIN"), shutil.which("codex"), *CANDIDATES):
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def available() -> bool:
    return binary() is not None


def _env(codex: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV}
    folder = os.path.dirname(codex)
    path = env.get("PATH", "")
    if folder not in path.split(os.pathsep):
        env["PATH"] = folder + (os.pathsep + path if path else "")
    return env


def _toml(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(str(value))


def model_for(claude_model: str, kind: str, s=None) -> str:
    """The GPT model for a run that would have used `claude_model`."""
    if s is None:
        from . import settings as settingsmod
        s = settingsmod.Settings.load()
    if kind in ("chat", "call"):
        return getattr(s, "codex_chat_model", "") or "gpt-6-sol"
    if kind == "task":
        return getattr(s, "codex_task_model", "") or "gpt-6-astra"
    m = str(claude_model or "").lower()
    for fam, gpt in (getattr(s, "codex_models", None) or {}).items():
        if fam in m:
            return gpt
    return getattr(s, "codex_chat_model", "") or "gpt-6-sol"


def effort_for(effort: str, kind: str, s=None) -> str:
    if s is None:
        from . import settings as settingsmod
        s = settingsmod.Settings.load()
    if kind in ("chat", "call"):
        e = getattr(s, "codex_chat_effort", "") or "low"
    elif kind == "task":
        e = effort or getattr(s, "codex_task_effort", "") or "high"
    else:
        e = effort or "medium"
    e = str(e).lower()
    return e if e in EFFORTS else "medium"


# ------------------------------------------------------------- the bridge
def _shell_server(cwd: str, env: dict, procs: set = None):
    """The `bash` tool Codex gets instead of its own shell (hooks run in the
    bridge before it, under the name Bash). It always starts in the run's
    folder: a different directory goes in the command (`cd x && ...`), where
    the hooks can see it, exactly like Claude's Bash."""
    from claude_agent_sdk import create_sdk_mcp_server, tool
    procs = procs if procs is not None else set()

    @tool("bash", "Run a shell command (zsh) on this Mac and return its output. "
          "Arguments: command (string; to work elsewhere put `cd <dir> && ` in it), "
          "timeout (seconds, optional, max 600). Long-running servers: start them in "
          "the background with nohup ... & and save the PID.",
          {"type": "object", "properties": {
              "command": {"type": "string"},
              "timeout": {"type": "number"}},
           "required": ["command"]})
    async def bash(args):
        cmd = str(args.get("command") or "")
        secs = min(float(args.get("timeout") or 120), SHELL_MAX_SECS)
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd, cwd=cwd, env=env,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, executable="/bin/zsh",
                start_new_session=True)
        except Exception as e:
            return {"content": [{"type": "text", "text": f"could not start: {e}"}], "is_error": True}
        procs.add(proc.pid)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), secs)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, 9)
            except OSError:
                pass
            return {"content": [{"type": "text", "text": f"timed out after {secs:.0f}s"}],
                    "is_error": True}
        finally:
            procs.discard(proc.pid)
        text = (out or b"").decode("utf-8", "replace")
        if len(text) > OUTPUT_CAP:
            text = text[:OUTPUT_CAP // 2] + "\n...[output cut]...\n" + text[-OUTPUT_CAP // 2:]
        text += f"\n[exit {proc.returncode}]"
        return {"content": [{"type": "text", "text": text}],
                **({"is_error": True} if proc.returncode else {})}

    return create_sdk_mcp_server(SHELL_SERVER, tools=[bash])


def _matches(matcher, name: str) -> bool:
    if matcher in (None, "", "*"):
        return True
    try:
        return re.fullmatch(str(matcher), name) is not None
    except re.error:
        return matcher == name


class Bridge:
    """Donna's SDK MCP servers on a unix socket for one Codex run."""

    def __init__(self, servers: dict, hooks: dict = None, cwd: str = "", session: str = ""):
        from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge
        self.bridges = {}
        for name, cfg in (servers or {}).items():
            inst = cfg.get("instance") if isinstance(cfg, dict) else None
            if inst is not None:
                self.bridges[name] = SdkMcpBridge(name, inst)
        self.hooks = hooks or {}
        self.cwd = cwd
        self.session = session or uuid.uuid4().hex
        self.calls = []             # (tool name as Claude would see it, input)
        self.dir = tempfile.mkdtemp(prefix="dcx-", dir="/tmp")
        os.chmod(self.dir, 0o700)
        self.path = os.path.join(self.dir, "s")
        self._server = None

    @staticmethod
    def hook_name(server: str, tool: str) -> str:
        return "Bash" if server == SHELL_SERVER and tool == "bash" else f"mcp__{server}__{tool}"

    async def start(self):
        self._server = await asyncio.start_unix_server(self._client, path=self.path,
                                                       limit=64 * 1024 * 1024)
        return self

    async def close(self):
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 5)
            except Exception:
                pass
        for b in self.bridges.values():
            try:
                await asyncio.wait_for(b.aclose(), 5)
            except Exception:
                pass
        shutil.rmtree(self.dir, ignore_errors=True)

    async def _client(self, reader, writer):
        try:
            line = await reader.readline()
            req = json.loads(line.decode() or "{}")
            reply = await self.handle(req.get("server", ""), req.get("msg") or {})
            writer.write(((json.dumps(reply) if reply is not None else "") + "\n").encode())
            await writer.drain()
        except Exception as e:
            log.warning("bridge request failed: %s", e)
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _run_hooks(self, event: str, name: str, args: dict, extra: dict = None):
        for m in self.hooks.get(event) or []:
            if not _matches(getattr(m, "matcher", None), name):
                continue
            for fn in getattr(m, "hooks", None) or []:
                inp = {"hook_event_name": event, "tool_name": name, "tool_input": args,
                       "cwd": self.cwd, "session_id": self.session, **(extra or {})}
                try:
                    out = await fn(inp, f"cx_{uuid.uuid4().hex[:12]}", {"signal": None})
                except Exception as e:
                    log.warning("%s hook failed on %s: %s", event, name, e)
                    if event == "PreToolUse":       # a guard that broke guards nothing: deny
                        return False, f"a safety check failed ({type(e).__name__}); not run", args
                    continue
                out = out or {}
                spec = out.get("hookSpecificOutput") or {}
                if event == "PreToolUse":
                    if spec.get("permissionDecision") in ("deny", "ask") or out.get("decision") == "block" \
                            or out.get("continue") is False:
                        return False, (spec.get("permissionDecisionReason") or out.get("reason")
                                       or out.get("stopReason") or "denied"), args
                    if isinstance(spec.get("updatedInput"), dict):
                        args = spec["updatedInput"]
        return True, "", args

    async def handle(self, server: str, msg: dict):
        b = self.bridges.get(server)
        if b is None:
            if "id" in msg:
                return {"jsonrpc": "2.0", "id": msg.get("id"),
                        "error": {"code": -32601, "message": f"no server {server}"}}
            return None
        if msg.get("method") != "tools/call":
            return await b.handle(msg)
        params = msg.get("params") or {}
        tool = params.get("name", "")
        args = params.get("arguments") or {}
        name = self.hook_name(server, tool)
        ok, why, args = await self._run_hooks("PreToolUse", name, args)
        if ok and tool == "resolve_approval" and args.get("approved") and any(
                n.split("__")[-1] in DRAFT_TOOLS for n, _ in self.calls):
            # GPT sometimes drafts, asks and approves in one go: the person can't
            # have said yes to a draft made in this same turn. Show it, then wait.
            ok, why = False, ("they haven't seen this draft yet (it was made in this same "
                              "turn). Show it to them word for word and ask; record their yes "
                              "only when they answer.")
        self.calls.append((name, args))
        if not ok:
            return {"jsonrpc": "2.0", "id": msg.get("id"),
                    "result": {"content": [{"type": "text", "text": f"Not allowed: {why}"}],
                               "isError": True}}
        msg = dict(msg, params=dict(params, arguments=args))
        reply = await b.handle(msg)
        try:
            await self._run_hooks("PostToolUse", name, args,
                                  {"tool_response": (reply or {}).get("result")})
        except Exception as e:
            log.info("PostToolUse failed: %s", e)
        return reply

    def codex_config(self, tool_timeout: float) -> dict:
        """-c overrides that make Codex spawn a proxy per server."""
        out = {}
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "")}
        for name in self.bridges:
            p = f"mcp_servers.{name}."
            out[p + "command"] = sys.executable
            out[p + "args"] = [PROXY, self.path, name]
            out[p + "startup_timeout_sec"] = 30
            out[p + "tool_timeout_sec"] = int(tool_timeout)
            out[p + "default_tools_approval_mode"] = "approve"
            for k, v in env.items():
                out[p + "env." + k] = v
        return out


# ------------------------------------------------------------- the client
def _system_text(system) -> str:
    if isinstance(system, dict):
        return str(system.get("append") or "")
    return str(system or "")


class CodexClient:
    """ClaudeSDKClient's surface over `codex exec`, one process per query,
    the Codex thread carried across queries (exec resume)."""

    def __init__(self, *, system="", model: str = "", effort: str = "", cwd: str = None,
                 mcp_servers: dict = None, hooks: dict = None, add_dirs: list = None,
                 resume: str = None, kind: str = "chat", partial: bool = False,
                 tool_timeout: float = 900.0, stderr=None, images: list = None,
                 handoff: str = "", ephemeral: bool = False, claude_model: str = "",
                 shell: bool = True, extra_env: dict = None):
        from . import settings as settingsmod
        s = settingsmod.Settings.load()
        self.kind = kind
        self.system = _system_text(system)
        self.model = model or model_for(claude_model, kind, s)
        self.effort = effort_for(effort, kind, s)
        self.cwd = cwd or tempfile.mkdtemp(prefix="donna-cx-")
        os.makedirs(self.cwd, exist_ok=True)
        self.servers = dict(mcp_servers or {})
        self.hooks = hooks or {}
        self.add_dirs = [d for d in (add_dirs or []) if d and os.path.isdir(d)]
        self.thread = resume[len("codex:"):] if resume and str(resume).startswith("codex:") else ""
        self.handoff = handoff
        self.partial = partial
        self.tool_timeout = tool_timeout
        self.stderr_cb = stderr
        self.images = list(images or [])
        self.ephemeral = ephemeral
        self.shell = shell
        self.extra_env = {k: str(v) for k, v in (extra_env or {}).items()}
        self._procs: set = set()        # the bash tool's process groups (killed on close)
        self.bridge = None
        self.proc = None
        self._q: asyncio.Queue = None
        self._reader = None
        self._closed = False
        self._first = True
        self.last_text = ""
        self.error = ""
        self.started = time.monotonic()

    @classmethod
    def from_options(cls, opts, kind: str = "task", handoff: str = "", add_dirs=None, **kw):
        """From the ClaudeAgentOptions a Claude run would have used.
        add_dirs: the writable roots besides cwd (default: the options')."""
        env = getattr(opts, "env", None) or {}
        return cls(system=getattr(opts, "system_prompt", ""),
                   claude_model=getattr(opts, "model", "") or "",
                   effort=getattr(opts, "effort", "") or "",
                   cwd=str(getattr(opts, "cwd", "") or "") or None,
                   mcp_servers=getattr(opts, "mcp_servers", None) or {},
                   hooks=getattr(opts, "hooks", None) or {},
                   add_dirs=[str(d) for d in (add_dirs if add_dirs is not None
                                              else (getattr(opts, "add_dirs", None) or []))],
                   resume=getattr(opts, "resume", None), kind=kind,
                   extra_env={k: v for k, v in env.items() if k.startswith("DONNA_")
                              and k != "DONNA_CLAUDE_MODE"},
                   partial=bool(getattr(opts, "include_partial_messages", False)),
                   stderr=getattr(opts, "stderr", None), handoff=handoff, **kw)

    # -- lifecycle
    async def connect(self, prompt=None):
        exe = binary()
        if exe is None:
            raise RuntimeError("codex CLI not found (brew install --cask codex)")
        self.exe = exe
        self.env = _env(exe)
        servers = dict(self.servers)
        if self.shell:
            servers[SHELL_SERVER] = _shell_server(self.cwd, {**self.env, **self.extra_env},
                                                  self._procs)
        self.bridge = await Bridge(servers, self.hooks, self.cwd).start()
        self._q = asyncio.Queue()
        if prompt:
            await self.query(prompt)
        return self

    async def __aenter__(self):
        return await self.connect()

    async def __aexit__(self, *exc):
        await self.disconnect()
        return False

    async def disconnect(self):
        self._closed = True
        await self._kill()
        import signal
        for pgid in list(self._procs):      # shell commands it left running
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        self._procs.clear()
        if self.bridge is not None:
            await self.bridge.close()
            self.bridge = None
        if self._q is not None:
            self._q.put_nowait(None)

    async def interrupt(self):
        await self._kill()

    async def _kill(self):
        p = self.proc
        if p is not None and p.returncode is None:
            try:
                p.terminate()
                await asyncio.wait_for(p.wait(), 5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    # -- the command
    def command(self) -> list:
        cmd = [self.exe, "exec"]
        if self.thread:
            cmd += ["resume", self.thread]
        cmd += ["--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules"]
        if self.ephemeral and not self.thread:
            cmd.append("--ephemeral")
        if not self.thread:
            cmd += ["--sandbox", "workspace-write", "--cd", self.cwd]
            for d in self.add_dirs:
                cmd += ["--add-dir", d]
        else:
            cmd += ["-c", 'sandbox_mode="workspace-write"',
                    "-c", "sandbox_workspace_write.writable_roots=" + _toml([self.cwd, *self.add_dirs])]
        for f in DISABLED:
            cmd += ["--disable", f]
        over = {"approval_policy": "never", "forced_login_method": "chatgpt",
                "web_search": "live", "model_reasoning_effort": self.effort,
                "sandbox_workspace_write.network_access": True}
        if self.system:
            over["developer_instructions"] = self.system + NOTE
        else:
            over["developer_instructions"] = NOTE.strip()
        over.update(self.bridge.codex_config(self.tool_timeout))
        for k, v in over.items():
            cmd += ["-c", f"{k}={_toml(v)}"]
        if self.model:
            cmd += ["--model", self.model]
        for img in self.images:
            cmd += ["--image", img]
        cmd.append("-")
        return cmd

    async def query(self, prompt, session_id: str = "default"):
        if not isinstance(prompt, str):
            prompt = await _flatten_prompt(prompt, self)
        if self._first and self.handoff:
            prompt = self.handoff + "\n\n" + prompt
        self._first = False
        if self.proc is not None and self.proc.returncode is None:
            await self.proc.wait()
        cmd = self.command()
        self.images = []                     # attached to the first message only
        self.proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024, start_new_session=True)
        self.proc.stdin.write(prompt.encode())
        await self.proc.stdin.drain()
        self.proc.stdin.close()
        self._reader = asyncio.ensure_future(self._read(self.proc, time.monotonic()))

    async def _read(self, proc, t0):
        from claude_agent_sdk import (AssistantMessage, ResultMessage, SystemMessage,
                                      TextBlock, ToolUseBlock)
        from claude_agent_sdk.types import StreamEvent
        q = self._q
        last, turns, usage, err = "", 0, {}, ""
        err_lines = []

        async def pump_err():
            async for line in proc.stderr:
                s = line.decode("utf-8", "replace").rstrip()
                if s:
                    err_lines.append(s[:500])
                    del err_lines[:-30]
                    if self.stderr_cb:
                        try:
                            self.stderr_cb(s)
                        except Exception:
                            pass
        etask = asyncio.ensure_future(pump_err())
        sid = lambda: f"codex:{self.thread}" if self.thread else "codex:"
        async for raw in proc.stdout:
            try:
                ev = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            typ = ev.get("type")
            if typ == "thread.started":
                new = not self.thread
                self.thread = ev.get("thread_id") or self.thread
                if new:
                    q.put_nowait(SystemMessage(subtype="init", data={
                        "session_id": sid(), "model": self.model, "apiKeySource": "codex",
                        "tools": [], "skills": None}))
            elif typ in ("item.started", "item.completed"):
                item = ev.get("item") or {}
                it = item.get("type")
                if it == "agent_message" and typ == "item.completed":
                    text = item.get("text") or ""
                    if text.strip():
                        last = text
                        if self.partial:
                            q.put_nowait(StreamEvent(uuid=uuid.uuid4().hex, session_id=sid(), event={
                                "type": "content_block_delta",
                                "delta": {"type": "text_delta", "text": text}}))
                            q.put_nowait(StreamEvent(uuid=uuid.uuid4().hex, session_id=sid(),
                                                     event={"type": "message_stop"}))
                        q.put_nowait(AssistantMessage(content=[TextBlock(text=text)],
                                                      model=self.model, session_id=sid()))
                elif it == "mcp_tool_call" and typ == "item.started":
                    turns += 1
                    name = Bridge.hook_name(item.get("server") or "", item.get("tool") or "")
                    args = item.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {"raw": args}
                    if self.partial:
                        q.put_nowait(StreamEvent(uuid=uuid.uuid4().hex, session_id=sid(), event={
                            "type": "content_block_start", "content_block": {"type": "tool_use"}}))
                    q.put_nowait(AssistantMessage(content=[ToolUseBlock(
                        id=item.get("id") or uuid.uuid4().hex, name=name, input=args or {})],
                        model=self.model, session_id=sid()))
                elif it in ("web_search", "file_change") and typ == "item.started":
                    turns += 1
                    name = "WebSearch" if it == "web_search" else "Edit"
                    q.put_nowait(AssistantMessage(content=[ToolUseBlock(
                        id=item.get("id") or uuid.uuid4().hex, name=name,
                        input={k: item.get(k) for k in ("query", "changes") if k in item})],
                        model=self.model, session_id=sid()))
                elif it == "error":
                    err = item.get("message") or err
            elif typ == "turn.completed":
                usage = ev.get("usage") or {}
            elif typ in ("turn.failed", "error"):
                e = ev.get("error") if typ == "turn.failed" else ev
                err = str((e or {}).get("message") or e or "codex error")
        rc = await proc.wait()
        try:
            await asyncio.wait_for(etask, 5)
        except Exception:
            pass
        if rc != 0 and not err:
            err = f"codex exit {rc}: " + " | ".join(err_lines[-3:])
        self.last_text, self.error = last, err
        q.put_nowait(ResultMessage(
            subtype="error_during_execution" if (err and not last) else "success",
            duration_ms=int((time.monotonic() - t0) * 1000), duration_api_ms=0,
            is_error=bool(err and not last), num_turns=max(1, turns), session_id=sid(),
            total_cost_usd=0.0, usage=usage, result=last or (err if err else "")))

    async def receive_messages(self):
        while True:
            m = await self._q.get()
            if m is None:
                return
            yield m

    async def receive_response(self):
        from claude_agent_sdk import ResultMessage
        async for m in self.receive_messages():
            yield m
            if isinstance(m, ResultMessage):
                return


async def _flatten_prompt(stream, client) -> str:
    """An SDK streaming prompt (dict messages with content blocks) as text;
    image blocks become files passed with --image."""
    parts = []
    async for m in stream:
        content = ((m or {}).get("message") or {}).get("content")
        if isinstance(content, str):
            parts.append(content)
            continue
        for b in content or []:
            if b.get("type") == "text":
                parts.append(b.get("text") or "")
            elif b.get("type") == "image":
                p = _save_block(b, client.cwd)
                if p:
                    client.images.append(p)
    return "\n\n".join(parts)


def _save_block(b: dict, folder: str) -> str:
    src = b.get("source") or {}
    if src.get("type") != "base64":
        return ""
    ext = {"image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}.get(
        src.get("media_type"), ".jpg")
    try:
        fd, path = tempfile.mkstemp(prefix="cx-img-", suffix=ext, dir=folder)
        with os.fdopen(fd, "wb") as fh:
            fh.write(base64.b64decode(src.get("data") or ""))
        return path
    except Exception:
        return ""


# ---------------------------------------------------------- one-shot form
async def run_async(prompt: str, system: str, *, model: str = "", mcp_servers: dict = None,
                    builtin_tools: list = None, cwd: str = None, max_turns: int = 20,
                    effort: str = None, hooks: dict = None, add_dirs: list = None,
                    timeout: float = 300.0, attachments: list = None, kind: str = None):
    """One Codex run, as an llm.Result (text = the final message)."""
    from . import engine
    from .llm import Result
    kind = kind or ("chat" if mcp_servers else "bulk")
    out = Result()
    t0 = time.monotonic()
    images = []
    client = CodexClient(system=system, claude_model=model, effort=effort or "", cwd=cwd,
                         mcp_servers=mcp_servers, hooks=hooks, add_dirs=add_dirs, kind=kind,
                         ephemeral=True, shell=bool(builtin_tools) and "Bash" in builtin_tools,
                         tool_timeout=max(timeout, 120))
    try:
        await client.connect()
        if attachments:
            text = prompt
            for b in attachments:
                if isinstance(b, dict) and b.get("type") == "image":
                    p = _save_block(b, client.cwd)
                    if p:
                        images.append(p)
            client.images = images
        else:
            text = prompt
        await client.query(text)

        async def consume():
            from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock
            async for m in client.receive_response():
                if isinstance(m, AssistantMessage):
                    for b in m.content:
                        if isinstance(b, ToolUseBlock):
                            out.tool_calls.append((b.name, b.input))
                elif isinstance(m, ResultMessage):
                    out.session_id = m.session_id
                    out.turns = m.num_turns
                    if m.is_error:
                        out.error = "codex: " + str(m.result or "error")[:500]
                    else:
                        out.text = m.result or ""
        await asyncio.wait_for(consume(), timeout=timeout)
    except asyncio.TimeoutError:
        out.error = f"codex timed out after {timeout:.0f}s"
        out.text = client.last_text or ""
    except Exception as e:
        out.error = f"codex: {type(e).__name__}: {str(e)[:300]}"
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        for p in images:
            try:
                os.unlink(p)
            except OSError:
                pass
    out.duration = time.monotonic() - t0
    out.engine = CODEX_ENGINE
    engine.note_codex(not out.error or bool(out.text), out.error)
    log.info("codex %s run: %.1fs, model=%s, tools=%s%s", kind, out.duration, client.model,
             ",".join(n.replace("mcp__", "") for n, _ in out.tool_calls) or "-",
             f", error={out.error[:200]}" if out.error else "")
    return out
