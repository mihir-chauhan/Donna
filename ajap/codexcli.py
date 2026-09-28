"""Run an application through the Codex CLI, billed to a ChatGPT plan.

The `api` engine talks to OpenAI's Responses API with OPENAI_API_KEY and is
billed per token to API credits. A ChatGPT subscription (Plus/Pro/Business)
does not carry over to the API, but the Codex CLI signed in with
`codex login` ("Sign in with ChatGPT") draws on the plan's Codex usage
instead. So this engine drives `codex exec` non-interactively, with AJAP's
toolset attached over MCP (ajap/mcp_server.py) — the same twelve tools the
Claude Code engine used: screenshot, click, type, key, scroll, read_form,
fill_field, ask_user, get_credentials, mark_prepared, request_review,
skip_application.

Codex spawns the MCP server itself, so the per-application context, the
operator's pause/stop/takeover state and the terminal outcome all travel over
the localhost bridge the extension already uses (see bridge.py /agent/*).

Safety is the api engine's, not a looser copy of it:

  * No submit tool exists in the toolset; the controller submits.
  * get_credentials returns {{EMAIL}}/{{PASSWORD}} placeholders; the MCP
    server substitutes the real values at the keystroke.
  * Every screen action waits while the operator holds the mouse or the run
    is paused, and reports its own pointer moves so the takeover monitor does
    not mistake them for the operator.
  * Codex's own shell is disabled and its sandbox is read-only with approvals
    set to "never", so the model has nothing but AJAP's tools to act with.
  * OPENAI_API_KEY / CODEX_API_KEY are stripped from the child and
    forced_login_method is "chatgpt": a run can never quietly fall back to
    API billing.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

log = logging.getLogger("ajap.codexcli")

SERVER = "ajap"
ALL_TOOLS = [
    "ajap_screenshot", "ajap_click", "ajap_type", "ajap_key", "ajap_scroll",
    "ajap_read_form", "ajap_fill_field", "ajap_ask_user",
    "ajap_get_credentials", "ajap_mark_prepared", "ajap_request_review",
    "ajap_skip_application",
]

# A GUI app launched from Finder gets a minimal PATH without Homebrew, so
# `shutil.which` alone would miss a perfectly good install.
CANDIDATES = ("/opt/homebrew/bin/codex", "/usr/local/bin/codex",
              os.path.expanduser("~/.local/bin/codex"),
              os.path.expanduser("~/.npm-global/bin/codex"))

# Any of these makes Codex (or the OpenAI client inside it) bill API credits
# instead of the ChatGPT plan, or point it somewhere else entirely.
STRIPPED_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL",
                "OPENAI_API_BASE", "OPENAI_ORG_ID", "OPENAI_ORGANIZATION",
                "OPENAI_PROJECT", "OPENAI_PROJECT_ID", "AZURE_OPENAI_API_KEY",
                "CODEX_HOME_OVERRIDE")

# Codex features the form filler must not have. The shell is the big one: the
# model acts only through AJAP's tools. The rest are tools or side channels
# (a browser of its own, its own computer use, web search, sub-agents) that
# would act outside the operator's pause/takeover and the never-submit rule.
DISABLED_FEATURES = ("shell_tool", "unified_exec", "browser_use",
                     "browser_use_external", "computer_use", "image_generation",
                     "apps", "plugins", "multi_agent", "memories", "hooks",
                     "goals", "tool_suggest", "in_app_browser")

EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
TIMEOUT_SECS = 1800.0


# ----------------------------------------------------------------- the CLI

def binary(cfg=None) -> str | None:
    """Absolute path of the codex CLI, or None."""
    configured = getattr(cfg, "codex_path", "") if cfg is not None else ""
    for path in (configured, shutil.which("codex"), *CANDIDATES):
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def available(cfg=None) -> bool:
    return binary(cfg) is not None


def _env(codex: str | None = None) -> dict:
    """The child's environment: no API key, so billing stays on the plan.

    An exported OPENAI_API_KEY would otherwise be one config switch away from
    putting every application on metered credits with no visible change.
    """
    env = dict(os.environ)
    for key in STRIPPED_ENV:
        env.pop(key, None)
    if codex:
        folder = os.path.dirname(codex)
        parts = env.get("PATH", "").split(os.pathsep)
        if folder not in parts:
            env["PATH"] = os.pathsep.join([folder] + [p for p in parts if p])
    return env


def login_status(cfg=None, timeout: float = 20.0) -> tuple:
    """(state, detail). state: "chatgpt" | "api_key" | "none" | "missing" |
    "unknown". Only "chatgpt" bills the ChatGPT plan."""
    codex = binary(cfg)
    if codex is None:
        return "missing", "codex CLI not found (brew install --cask codex)"
    try:
        proc = subprocess.run([codex, "login", "status"], capture_output=True,
                              text=True, timeout=timeout, env=_env(codex),
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "unknown", "codex login status failed: %s" % e
    text = " ".join(((proc.stdout or "") + " " + (proc.stderr or "")).split())
    low = text.lower()
    if "not logged in" in low:
        return "none", text or "not logged in"
    if "chatgpt" in low:
        return "chatgpt", text
    if "api key" in low or "api_key" in low:
        return "api_key", text
    return "unknown", text or "codex login status exited %s" % proc.returncode


# ---------------------------------------------------------- the invocation

def _toml(value) -> str:
    """A -c value, TOML-encoded (JSON strings/bools/numbers are valid TOML)."""
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(value)


def server_config(port: int, shot_dir: str, screenshots: str = "image") -> dict:
    """AJAP's MCP server as Codex should launch it.

    An absolute interpreter and an explicit PATH/HOME/PYTHONPATH: a stdio MCP
    server does not inherit the caller's shell, so a bare "python3" or a
    missing PYTHONPATH kills it before it registers a tool — and the model then
    reports, correctly, that the tools do not exist.
    """
    from .config import AppConfig
    bridge = "http://127.0.0.1:%s" % (port or AppConfig.autofill_port)
    project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return {
        "command": os.environ.get("AJAP_PYTHON", sys.executable),
        "args": ["-m", "ajap.mcp_server"],
        "cwd": project,
        "env": {
            "AJAP_BRIDGE": os.environ.get("AJAP_BRIDGE") or bridge,
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", ""),
            "PYTHONPATH": project,
            "AJAP_MCP_SCREENSHOTS": screenshots,
            "AJAP_MCP_SHOT_DIR": shot_dir,
            "AJAP_MCP_REPORT_POINTER": "1",
        },
    }


def build_command(cfg, workdir: str, port: int = None,
                  last_message: str = "", codex: str = None,
                  server: dict = None) -> list:
    """`codex exec` for one application. The prompt goes in on stdin."""
    codex = codex or binary(cfg) or "codex"
    screenshots = getattr(cfg, "codex_screenshots", "image") or "image"
    server = server or server_config(
        port or getattr(cfg, "autofill_port", None),
        os.path.join(workdir, "shots"), screenshots)
    prefix = "mcp_servers.%s." % SERVER
    overrides = {
        # Never ask anyone anything: there is no one at the terminal.
        "approval_policy": "never",
        # A plan login or nothing: never fall back to API-key billing.
        "forced_login_method": "chatgpt",
        "web_search": "disabled",
        prefix + "command": server["command"],
        prefix + "args": server["args"],
        prefix + "cwd": server["cwd"],
        # read_form waits up to 60s on the page, ask_user and every screen
        # action may wait out an operator takeover (up to 180s).
        prefix + "startup_timeout_sec": 30,
        prefix + "tool_timeout_sec": 300,
        # AJAP's tools run without a per-call approval prompt.
        prefix + "default_tools_approval_mode": "approve",
    }
    for key, value in server["env"].items():
        overrides[prefix + "env." + key] = value
    effort = getattr(cfg, "effort", "") or ""
    if effort in ("max",):
        effort = "xhigh"
    if effort in EFFORTS:
        overrides["model_reasoning_effort"] = effort

    command = [codex, "exec", "--json", "--ephemeral", "--skip-git-repo-check",
               "--ignore-user-config", "--ignore-rules",
               "--sandbox", "read-only", "--cd", workdir]
    features = list(DISABLED_FEATURES)
    if screenshots == "image":
        # Screenshots arrive inline, so the model has no file to look at.
        features.append("view_image")
    for feature in features:
        command += ["--disable", feature]
    for key, value in overrides.items():
        command += ["-c", "%s=%s" % (key, _toml(value))]
    model = (getattr(cfg, "codex_model", "") or "").strip()
    if model:
        command += ["--model", model]
    if last_message:
        command += ["--output-last-message", last_message]
    command.append("-")                 # read the prompt from stdin
    return command


def _tool_text(item: dict) -> str:
    result = item.get("result") or {}
    parts = []
    for block in (result.get("content") or []):
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text") or "")
    if item.get("error"):
        parts.append(str((item["error"] or {}).get("message") or item["error"]))
    return "\n".join(parts)


def _reader(stream, sink):
    try:
        for line in stream:
            sink.put(line)
    finally:
        sink.put(None)


def run_application(prompt: str, cfg, on_event=None, control=None,
                    on_tool=None, timeout: float = TIMEOUT_SECS,
                    popen=subprocess.Popen) -> dict:
    """Drive one application through `codex exec`.

    Returns {'ok', 'error', 'turns', 'tool_calls', 'usage', 'text',
    'seconds'}. `on_tool(item)` sees every finished MCP tool call.
    """
    on_event = on_event or (lambda e: None)
    on_tool = on_tool or (lambda item: None)
    codex = binary(cfg)
    if codex is None:
        return {"ok": False, "error": "the codex CLI is not installed",
                "turns": 0, "tool_calls": 0, "usage": {}, "text": "",
                "seconds": 0.0}
    workdir = tempfile.mkdtemp(prefix="ajap-codex-")
    last_message = os.path.join(workdir, "last-message.txt")
    command = build_command(cfg, workdir, getattr(cfg, "autofill_port", None),
                            last_message=last_message, codex=codex)
    max_calls = int(getattr(cfg, "max_turns_per_application", 120) or 120)
    log.info("codex exec (%s)", getattr(cfg, "codex_model", "") or "default model")
    started = time.time()
    proc = popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                 stderr=subprocess.PIPE, env=_env(codex), cwd=workdir,
                 text=True, bufsize=1)
    try:
        proc.stdin.write(prompt)
        proc.stdin.close()
    except (OSError, ValueError):
        pass

    lines = queue.Queue()
    threading.Thread(target=_reader, args=(proc.stdout, lines),
                     daemon=True).start()
    errors = []
    threading.Thread(target=lambda: errors.extend(proc.stderr or []),
                     daemon=True).start()

    turns, calls, final_text, error, last_error = 0, 0, "", None, ""
    usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    while True:
        if control is not None and (control.stopped.is_set() or (
                getattr(control, "skip", None) is not None
                and control.skip.is_set())):
            proc.terminate()
            error = error or "stopped by operator"
            break
        if time.time() - started > timeout:
            proc.terminate()
            error = "timed out after %ds" % timeout
            break
        try:
            line = lines.get(timeout=0.5)
        except queue.Empty:
            continue
        if line is None:
            break
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        item = event.get("item") or {}
        itype = item.get("type")
        if kind == "turn.started":
            turns += 1
        elif kind == "item.started" and itype == "mcp_tool_call":
            calls += 1
            on_event({"type": "page_tool", "name": item.get("tool", ""),
                      "input": item.get("arguments")})
            if calls > max_calls:
                proc.terminate()
                error = "hit the step limit (%d tool calls)" % max_calls
                break
        elif kind == "item.completed" and itype == "mcp_tool_call":
            on_tool(item)
        elif kind == "item.completed" and itype == "agent_message":
            text = (item.get("text") or "").strip()
            if text:
                final_text = text
                on_event({"type": "assistant_text", "text": text})
        elif kind == "item.completed" and itype == "command_execution":
            # The shell is disabled; if one ever runs, say so loudly.
            log.warning("codex ran a command: %r", item.get("command"))
        elif kind == "turn.completed":
            for key, value in (event.get("usage") or {}).items():
                if isinstance(value, int):
                    usage[key] = usage.get(key, 0) + value
        elif kind == "turn.failed":
            error = str(((event.get("error") or {}).get("message"))
                        or "codex turn failed")
        elif kind == "error":
            # Mostly transient ("Reconnecting... 2/5"); only turn.failed or a
            # bad exit is fatal. Keep the latest for the failure message.
            last_error = str(event.get("message") or "")

    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    stderr = "".join(errors)
    if proc.returncode not in (0, None) and not error:
        error = (last_error or stderr.strip()
                 or "codex exited %s" % proc.returncode)[-300:]
    if not final_text and os.path.exists(last_message):
        try:
            with open(last_message) as fh:
                final_text = fh.read().strip()
        except OSError:
            pass
    shutil.rmtree(workdir, ignore_errors=True)
    return {"ok": error is None, "error": error, "turns": turns,
            "tool_calls": calls, "usage": usage, "text": final_text,
            "seconds": round(time.time() - started, 1)}


# --------------------------------------------------------------- the engine

class CodexAgent:
    """Same shape as ApplicationAgent: .apply(listing) -> AgentResult."""

    #: Billed to the ChatGPT plan, not per token: no dollar cost to record.
    metered = False

    def __init__(self, store, cfg, bridge, executor=None, control=None,
                 on_event=None, runner=None, login=None):
        self.store = store
        self.cfg = cfg
        self.bridge = bridge
        self.executor = executor
        self.control = control
        self.on_event = on_event or (lambda e: None)
        self.runner = runner or run_application
        self.login = login or login_status
        self.usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        self._listing_id = ""
        self._deferred = []

    def wait_for_page(self, seconds: float = 45.0):
        """The form, once the extension answers on this tab (None if never).

        Starting the model before the tab's content script is live made
        read_form fail and the model decide its tools were missing.
        """
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.control is not None and self.control.stopped.is_set():
                return None
            result = self.bridge.run_command("read_form", {}, timeout=8.0)
            if result and result.get("fields"):
                return result
            time.sleep(1.0)
        return None

    def _pointer_hook(self):
        takeover = getattr(self.executor, "takeover", None)
        return getattr(takeover, "agent_acting", None)

    def _on_tool(self, item: dict):
        """Mirror what the api engine records as it goes."""
        tool = item.get("tool") or ""
        args = item.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        text = _tool_text(item)
        if tool == "ajap_ask_user":
            question = args.get("question", "")
            if text.startswith("DEFERRED"):
                self._deferred.append(question)
                if self._listing_id and question:
                    self.store.add_review_item(self._listing_id, question,
                                               args.get("context", ""),
                                               kind="question")
                self.on_event({"type": "qa_deferred", "question": question})
            else:
                self.on_event({"type": "qa_hit", "question": question,
                               "answer": text})
        elif tool == "ajap_get_credentials":
            self.on_event({"type": "credentials", "site": args.get("site", "")})

    def apply(self, listing: dict, resume: bool = False):
        from .agent import AgentResult
        self._listing_id = listing.get("id", "")
        self._deferred = []
        if self.bridge is None:
            return AgentResult("needs_review",
                               "the Codex engine needs the extension bridge")
        # Raised, not returned: every listing would fail the same way, so the
        # controller puts this one back and stops the run (see _HALT_MARKERS).
        if not available(self.cfg):
            raise RuntimeError("the codex CLI is not installed "
                               "(brew install --cask codex)")
        state_name, detail = self.login(self.cfg)
        if state_name != "chatgpt":
            raise RuntimeError(
                "codex authentication_error: not signed in with ChatGPT (%s) "
                "— run `codex login` and choose Sign in with ChatGPT" % detail)
        state = getattr(self.bridge, "state", None)
        if state is not None:
            # A path, not a connection: the bridge's handlers run on other
            # threads and sqlite objects are thread-bound.
            state.db_path = getattr(self.store, "db_path", None) or \
                _default_db_path(self.cfg)
        self.bridge.set_agent_context(
            {"listing": listing, "site": _domain(listing.get("url", ""))},
            control=self.control, pointer_hook=self._pointer_hook())

        form = self.wait_for_page()
        if form is None:
            self.on_event({"type": "assistant_text",
                           "text": "extension did not answer on this tab; "
                                   "working from screenshots"})
        prompt = build_prompt(self.store, self.cfg, listing, resume=resume,
                              form=form)
        result = self.runner(prompt, self.cfg, on_event=self.on_event,
                             control=self.control, on_tool=self._on_tool)

        usage = result.get("usage") or {}
        cached = usage.get("cached_input_tokens", 0)
        self.usage = {"input": max(0, usage.get("input_tokens", 0) - cached),
                      "output": usage.get("output_tokens", 0),
                      "cache_read": cached, "cache_write": 0}
        turns = result.get("tool_calls", 0) or result.get("turns", 0)

        if self.control is not None and self.control.stopped.is_set():
            return AgentResult("failed", "stopped by operator", turns=turns)
        skip = getattr(self.control, "skip", None) if self.control else None
        if skip is not None and skip.is_set():
            return AgentResult("skipped", "skipped by operator", turns=turns)

        outcome = self.bridge.take_outcome() or {}
        status = outcome.get("status")
        summary = outcome.get("summary") or result.get("text") or ""
        if status == "prepared":
            # Stopped in front of the final Submit; the controller decides.
            confident = bool(outcome.get("confident")) and not self._deferred
            return AgentResult("prepared", summary, turns=turns,
                               at_submit=True, confident=confident)
        if status == "needs_review":
            for blocker in outcome.get("blockers") or []:
                if self._listing_id and isinstance(blocker, dict):
                    self.store.add_review_item(
                        self._listing_id,
                        "%s: %s" % (blocker.get("kind", "blocker"),
                                    blocker.get("detail", "")),
                        kind=blocker.get("kind", "blocker"))
            return AgentResult("needs_review", summary, turns=turns)
        if status == "skipped":
            return AgentResult("skipped", summary, turns=turns)
        if not result.get("ok"):
            from .controller import _is_halting
            problem = RuntimeError("codex: %s" % (result.get("error") or ""))
            if _is_halting(problem):     # a plan usage limit, a lost login
                raise problem
            return AgentResult("needs_review",
                               "codex: %s" % (result.get("error") or "failed"),
                               turns=turns)
        # Finished without declaring an outcome: whatever it filled, nobody
        # said the form is ready, so it is a review case, not a success.
        return AgentResult("needs_review",
                           summary or "finished without recording an outcome",
                           turns=turns)


def _default_db_path(cfg=None) -> str:
    from . import config
    return config.db_path_for(cfg)


def _domain(url: str) -> str:
    from urllib.parse import urlsplit
    return urlsplit(url or "").netloc


TOOLING = """
YOUR TOOLS. You act on the page ONLY through AJAP's MCP tools (server "ajap").
The rules above name them without the prefix; they are:
  ajap_read_form, ajap_fill_field    talk to the page directly — reach for these
                                     first. read_form returns the whole form as
                                     text, including closed dropdowns' options.
  ajap_screenshot                    see the screen. {screenshot_note}
  ajap_click(x, y), ajap_type(text), ajap_key(keys), ajap_scroll
                                     the fallback for what is not in the DOM
                                     (file dialogs, CAPTCHAs, custom widgets).
                                     Coordinates are pixels of the latest
                                     screenshot.
  ajap_ask_user, ajap_get_credentials, ajap_mark_prepared,
  ajap_request_review, ajap_skip_application
There is no open_app tool and no wait tool here: if a step needs the Mail app
(a reset link or verification code), fill everything else and call
ajap_request_review naming that blocker. To wait for a page to load, take
another ajap_screenshot or call ajap_read_form again.
You have no shell and must not try to run commands, read or write files, or
browse on your own. Every ajap_ tool is already available — call it directly.
If one returns an error, that is a real error from the page: fall back to the
screenshot and click/type tools rather than giving up.

End the application by calling exactly one of ajap_mark_prepared,
ajap_request_review or ajap_skip_application, then reply with one short line.
Never press the final Submit — AJAP does that after review.
"""

SCREENSHOT_NOTES = {
    "image": "It returns the screenshot image.",
    "file": "It saves a PNG and returns its path: open that path with "
            "view_image to look at it.",
    "both": "It returns the image, and also saves a PNG whose path you can "
            "open with view_image.",
}


def build_prompt(store, cfg, listing: dict, resume: bool = False,
                 form=None) -> str:
    """The task prompt: the api engine's rules, then this engine's tooling."""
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
            ("{terms}", ", ".join(getattr(cfg, "terms", []) or []) or "any"),
            ("{roles}", getattr(cfg, "wanted_roles", "any technical role")),
            ("{page_tools}", agent_mod.PAGE_TOOLS_NOTE),
            ("{resume_note}", agent_mod.RESUME_NOTE if resume else "")):
        rules = rules.replace(token, value)
    mode = getattr(cfg, "codex_screenshots", "image") or "image"
    tooling = TOOLING.replace("{screenshot_note}",
                              SCREENSHOT_NOTES.get(mode, SCREENSHOT_NOTES["image"]))
    if form is not None:
        opening = ("\n\nThe form as it stands right now (already read for you "
                   "with ajap_read_form, so you need not call it before you "
                   "start):\n\n" + agent_mod._render_form(form))
    else:
        opening = ("\n\nThe page tools did not answer on this tab, so work "
                   "from ajap_screenshot and the click/type tools. Do NOT "
                   "conclude your tools are missing.")
    return (rules + "\n" + tooling + opening + "\n\nTarget job:\n"
            "  Company: %s\n  Title:   %s\n  URL:     %s\n\n"
            "The Chrome window is open to this job posting. Work on it now."
            % (listing.get("company", ""), listing.get("title", ""),
               listing.get("url", "")))
