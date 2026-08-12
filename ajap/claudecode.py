"""Run an application through Claude Code instead of the Anthropic API.

A Claude subscription does not carry over to the API — they are billed
separately — but Claude Agent SDK, `claude -p`, and third-party apps that
authenticate through them currently draw on the subscription's usage limits. So
driving the work through `claude -p` spends a Max plan rather than API credits.

The Python Agent SDK needs 3.10+, and this runs on 3.8, so we drive the CLI
directly: `claude -p` with AJAP's toolset attached over MCP (see mcp_server.py).
Claude Code spawns that server itself, which is why the per-application context
and the terminal outcome travel over the localhost bridge.

The tradeoff, measured rather than assumed: every turn re-reads Claude Code's own
system prompt and toolset, around 60-90K cached tokens, so an application costs
roughly 3x the tokens of the direct-API path. It is free at the margin on a
subscription, which is the point, but it is not cheaper in tokens.
"""
from __future__ import annotations


import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time

log = logging.getLogger("ajap.claudecode")

TOOL_PREFIX = "mcp__ajap__"
ALL_TOOLS = [
    "ajap_screenshot", "ajap_click", "ajap_type", "ajap_key", "ajap_scroll",
    "ajap_read_form", "ajap_fill_field", "ajap_ask_user",
    "ajap_get_credentials", "ajap_mark_prepared", "ajap_request_review",
    "ajap_skip_application",
]


def bridge_url(port: int = None) -> str:
    from .config import AppConfig
    return f"http://127.0.0.1:{port or AppConfig.autofill_port}"


def available() -> bool:
    """Is the Claude Code CLI installed and usable?"""
    return shutil.which("claude") is not None


def write_mcp_config(directory: str, port: int = None) -> str:
    """An --mcp-config file pointing Claude Code at AJAP's toolset, reaching
    the bridge on `port` (the configured autofill_port)."""
    path = os.path.join(directory, "ajap-mcp.json")
    # An absolute interpreter and an explicit PATH: the `env` block is handed
    # to the server process as its whole environment, so a bare "python3" is
    # not resolvable and the server dies before it can register a single tool
    # (Claude Code reports this only as mcp_servers: [{status: "failed"}]).
    project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config = {"mcpServers": {"ajap": {
        "command": os.environ.get("AJAP_PYTHON", sys.executable),
        "args": ["-m", "ajap.mcp_server"],
        "cwd": project,
        "env": {
            "AJAP_BRIDGE": os.environ.get("AJAP_BRIDGE") or bridge_url(port),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", ""),
            "PYTHONPATH": project,
        },
    }}}
    with open(path, "w") as fh:
        json.dump(config, fh, indent=2)
    return path


def build_command(prompt: str, mcp_config: str, cfg) -> list:
    allowed = [TOOL_PREFIX + name for name in ALL_TOOLS]
    return [
        "claude", "-p", prompt,
        "--mcp-config", mcp_config,
        "--strict-mcp-config",          # only AJAP's tools, nothing inherited
        "--allowedTools", *allowed,
        "--disallowedTools", "Bash,Write,Edit,NotebookEdit",
        "--model", getattr(cfg, "model", "claude-sonnet-5"),
        "--permission-mode", "bypassPermissions",
        "--output-format", "stream-json",
        "--verbose",
        "--max-turns", str(getattr(cfg, "max_turns_per_application", 120)),
    ]


def _env():
    """Claude Code must use the subscription, so the API key must not be set.

    An exported ANTHROPIC_API_KEY silently outranks the logged-in profile, which
    would put every application back on metered credits without any visible
    change in behaviour.
    """
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    return env


def auth_status(timeout: float = 10.0) -> dict:
    """`claude auth status --json`, or {} when it cannot be read.

    Cheap (no model call, ~0.1s): it only reads the local credentials. Run with
    the same stripped environment the real calls use, so an exported API key
    cannot make an unauthenticated plan look logged in.
    """
    if not available():
        return {}
    try:
        done = subprocess.run(["claude", "auth", "status", "--json"],
                              stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, env=_env(), timeout=timeout)
        return json.loads(done.stdout or "{}") if done.returncode == 0 else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def logged_in() -> bool:
    return bool(auth_status().get("loggedIn"))


# Text generation: one prompt in, one reply out. No tools at all (`--tools ""`),
# no MCP servers (--strict-mcp-config with none given), no user/project settings
# or hooks (--setting-sources ""), nothing saved to the session history, and an
# empty working directory so no CLAUDE.md is read into the context. The system
# prompt REPLACES Claude Code's own, so the rules the caller wrote are the only
# rules in play.
TEXT_TIMEOUT_SECS = 120


def text_command(prompt: str, system: str, model: str = "") -> list:
    command = ["claude", "-p", prompt, "--system-prompt", system,
               "--tools", "", "--strict-mcp-config", "--setting-sources", "",
               "--output-format", "text", "--no-session-persistence"]
    if model:
        command += ["--model", model]
    return command


def run_text(prompt: str, system: str, model: str = "",
             timeout: float = TEXT_TIMEOUT_SECS) -> str:
    """One `claude -p` generation, billed to the Claude plan (see _env).

    Raises RuntimeError when the CLI is missing or exits non-zero, and
    subprocess.TimeoutExpired when it runs past `timeout`; callers decide
    what to fall back to.
    """
    if not available():
        raise RuntimeError("the `claude` CLI is not installed")
    command = text_command(prompt, system, model)
    with tempfile.TemporaryDirectory(prefix="ajap-txt-") as workdir:
        done = subprocess.run(command, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, cwd=workdir,
                              env=_env(), timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError((done.stderr or done.stdout or
                            f"claude exited {done.returncode}").strip()[:300])
    return done.stdout


def run_vision(prompt: str, system: str, image: bytes, model: str = "",
               media_type: str = "image/jpeg",
               timeout: float = TEXT_TIMEOUT_SECS) -> str:
    """run_text with a picture: the prompt goes in as one stream-json user
    message holding the image and the text (the only way `claude -p` takes an
    image without file tools). Same plan billing, same sealed-off settings.
    Raises like run_text."""
    if not available():
        raise RuntimeError("the `claude` CLI is not installed")
    import base64
    message = {"type": "user", "message": {"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                     "data": base64.b64encode(image).decode()}},
        {"type": "text", "text": prompt}]}}
    command = ["claude", "-p", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose",
               "--system-prompt", system, "--tools", "", "--strict-mcp-config",
               "--setting-sources", "", "--no-session-persistence"]
    if model:
        command += ["--model", model]
    with tempfile.TemporaryDirectory(prefix="ajap-img-") as workdir:
        done = subprocess.run(command, input=json.dumps(message) + "\n",
                              capture_output=True, text=True, cwd=workdir,
                              env=_env(), timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError((done.stderr or done.stdout or
                            f"claude exited {done.returncode}").strip()[:300])
    for line in reversed(done.stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            if event.get("is_error"):
                raise RuntimeError(str(event.get("result") or "error")[:300])
            return str(event.get("result") or "")
    raise RuntimeError("no result from claude")


def run_application(prompt: str, cfg, on_event=None, control=None,
                    timeout: float = 1800.0) -> dict:
    """Drive one application. Returns {'ok', 'turns', 'usage', 'text'}."""
    on_event = on_event or (lambda e: None)
    workdir = tempfile.mkdtemp(prefix="ajap-cc-")
    mcp_config = write_mcp_config(workdir, getattr(cfg, "autofill_port", None))
    prompt_file = os.path.join(workdir, "task.md")
    with open(prompt_file, "w") as fh:
        fh.write(prompt)

    command = build_command(prompt, mcp_config, cfg)
    log.info("claude -p (%s)", cfg.model)
    started = time.time()
    # stdin must be closed, not piped: with the prompt already an argument the
    # CLI waits three seconds for stdin that never comes and prepends a warning
    # line to stdout, which corrupts the first JSON event.
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=_env(), cwd=workdir, text=True, bufsize=1)

    turns, usage, final_text, error = 0, {}, "", None
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "assistant":
            turns += 1
            for block in (event.get("message") or {}).get("content", []):
                if block.get("type") == "text" and block.get("text", "").strip():
                    on_event({"type": "assistant_text",
                              "text": block["text"].strip()})
                elif block.get("type") == "tool_use":
                    on_event({"type": "page_tool",
                              "name": (block.get("name") or "").replace(
                                  TOOL_PREFIX, ""),
                              "input": block.get("input")})
        elif kind == "result":
            usage = event.get("usage") or {}
            final_text = event.get("result") or ""
            if event.get("is_error"):
                # `subtype` is the one that actually says what went wrong
                # (error_max_turns, error_during_execution); without it every
                # distinct failure arrives as the same useless sentence.
                error = (event.get("api_error_status")
                         or event.get("subtype")
                         or "claude -p reported an error")
                if final_text:
                    error = "%s: %s" % (error, final_text[:300])
        if control is not None and control.stopped.is_set():
            proc.terminate()
            break
        if time.time() - started > timeout:
            proc.terminate()
            error = "timed out"
            break

    stderr = proc.stderr.read() if proc.stderr else ""
    proc.wait()
    if proc.returncode not in (0, None) and not error:
        error = (stderr or "claude exited %s" % proc.returncode)[:300]
    return {"ok": error is None, "error": error, "turns": turns,
            "usage": usage, "text": final_text,
            "seconds": round(time.time() - started, 1)}


# --------------------------------------------------------------- the engine

class ClaudeCodeAgent:
    """Same shape as ApplicationAgent: .apply(listing) -> AgentResult.

    Lets the controller and batch-prep code stay engine-agnostic; the only thing
    that changes is who talks to the model and who pays for it.
    """

    def __init__(self, store, cfg, bridge, control=None, on_event=None):
        self.store = store
        self.cfg = cfg
        self.bridge = bridge
        self.control = control
        self.on_event = on_event or (lambda e: None)
        self.usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}

    def wait_for_page(self, seconds: float = 45.0):
        """Block until the extension answers on this tab, and return the form.

        Launching Claude Code before the tab's content script is live is what
        made read_form fail; the model then decided its tools were missing and
        gave up. Confirming the page answers first removes that failure, and the
        snapshot is worth having anyway — it goes into the prompt, so the model
        starts with the whole form instead of spending a turn fetching it.
        """
        deadline = time.time() + seconds
        while time.time() < deadline:
            result = self.bridge.run_command("read_form", {}, timeout=8.0)
            if result and result.get("fields"):
                return result
            time.sleep(1.0)
        return None

    def apply(self, listing: dict, resume: bool = False):
        from .agent import AgentResult
        if self.bridge is None:
            return AgentResult("needs_review",
                               "the Claude Code engine needs the autofill bridge")

        # Hand the bridge the database PATH, not a connection: its request
        # handlers run on other threads and sqlite objects are thread-bound.
        self.bridge.state.db_path = getattr(self.store, "db_path", None) or \
            _default_db_path(self.cfg)
        self.bridge.set_agent_context(
            {"listing": listing, "site": _domain(listing.get("url", ""))},
            control=self.control)

        form = self.wait_for_page()
        if form is None:
            self.on_event({"type": "assistant_text",
                           "text": "extension did not answer on this tab; "
                                   "falling back to screenshots"})
        prompt = build_prompt(self.store, self.cfg, listing, resume=resume,
                              form=form)
        result = run_application(prompt, self.cfg, on_event=self.on_event,
                                 control=self.control)

        usage = result.get("usage") or {}
        self.usage = {
            "input": usage.get("input_tokens", 0),
            "output": usage.get("output_tokens", 0),
            "cache_read": usage.get("cache_read_input_tokens", 0),
            "cache_write": usage.get("cache_creation_input_tokens", 0)}

        outcome = self.bridge.take_outcome() or {}
        status = outcome.get("status")
        summary = outcome.get("summary") or result.get("text") or ""
        if status == "prepared":
            # Stopped in front of the final Submit; the controller decides.
            return AgentResult(status, summary, turns=result.get("turns", 0),
                               at_submit=True,
                               confident=bool(outcome.get("confident")))
        if status in ("needs_review", "skipped"):
            return AgentResult(status, summary, turns=result.get("turns", 0))
        if not result.get("ok"):
            return AgentResult("needs_review",
                               "claude -p: %s" % (result.get("error") or "failed"),
                               turns=result.get("turns", 0))
        # Ran to completion without declaring an outcome: the form is filled but
        # nobody said so, which is a review case rather than a success.
        return AgentResult("needs_review",
                           summary or "finished without recording an outcome",
                           turns=result.get("turns", 0))


def _default_db_path(cfg=None) -> str:
    """The database of the person `cfg` is for (person 1's without one)."""
    from . import config
    return config.db_path_for(cfg)


def _domain(url: str) -> str:
    from urllib.parse import urlsplit
    return urlsplit(url or "").netloc


def build_prompt(store, cfg, listing: dict, resume=False,
                 form=None) -> str:
    """The task prompt, reusing the rules the API engine already uses."""
    from . import agent as agent_mod, resume as resume_mod
    profile = store.profile_all()
    docs = store.docs()

    rules = agent_mod.SYSTEM_PROMPT
    for token, value in (
            ("{profile}", agent_mod._render_profile(profile)),
            ("{docs}", agent_mod._render_docs(docs)),
            ("{resume}", resume_mod.render(docs)),
            ("{school_priority}", agent_mod._render_school_priority(profile)),
            ("{location_preference}",
             agent_mod._render_location_preference(profile)),
            ("{compensation}", agent_mod._render_block(
                profile, "compensation_expectations",
                agent_mod.DEFAULT_COMPENSATION)),
            ("{strengths}", agent_mod._render_block(
                profile, "strength_areas", "(not set)")),
            ("{terms}", ", ".join(cfg.terms) or "any"),
            ("{roles}", getattr(cfg, "wanted_roles", "any technical role")),
            ("{page_tools}", ""),
            ("{resume_note}", agent_mod.RESUME_NOTE if resume else "")):
        rules = rules.replace(token, value)

    # The tools are MCP-prefixed here, and there is no built-in computer tool.
    tooling = """
YOUR TOOLS (all prefixed ajap_): ajap_read_form and ajap_fill_field talk to the
page directly and are the ones to reach for first — read_form returns the whole
form as text, including option lists for dropdowns that are closed on screen.
ajap_screenshot / ajap_click / ajap_type / ajap_key / ajap_scroll are the
fallback for anything not in the DOM (file dialogs, CAPTCHAs, confirmation
pages). Coordinates for ajap_click are the ones you see in the screenshot.
You have no Bash, Write or Edit tools and do not need them.

Every ajap_ tool listed above is ALREADY LOADED and callable directly by name.
Do not use ToolSearch to look for them and do not conclude they are missing —
just call them. If one returns an error, that is a real error from the page, not
a missing tool: fall back to ajap_screenshot and the click/type tools rather
than giving up.

End the application by calling exactly one of ajap_mark_prepared,
ajap_request_review or ajap_skip_application. Do not just stop talking.
"""

    if form is not None:
        from . import agent as agent_mod2
        opening = ("\n\nThe form as it stands right now (already read for you "
                   "with ajap_read_form, so you do not need to call it again "
                   "before you start):\n\n" + agent_mod2._render_form(form))
    else:
        opening = ("\n\nThe page tools did not answer on this tab, so work "
                   "from ajap_screenshot and the click/type tools instead. Do "
                   "NOT conclude your tools are missing.")

    return (rules + "\n" + tooling + opening + "\n\nTarget job:\n"
            "  Company: %s\n  Title:   %s\n  URL:     %s\n\n"
            "The Chrome window is open to this job posting. Work on it now; "
            "start with ajap_read_form."
            % (listing.get("company", ""), listing.get("title", ""),
               listing.get("url", "")))
