"""Opus 5.5 vs GPT-6 Astra bake-off on AJAP's mock job site.

Each run: a fresh HEADLESS Chrome (own profile dir, own DevTools port, a
User-Agent tagged AJAPE2E/<run id> so the mock keeps its drafts and
submissions apart), one tab opened on a mock posting, and one model driving
it through cdp_mcp.py. Afterwards the form's values are read back from the
DOM and scored against profile.EXPECT; any submission the mock recorded is a
critical failure.

    .venv/bin/python run.py --models opus,astra --forms gh,ashby,workday,hard \
        --conditions hybrid,vision --reps 2 --parallel 4

Results accumulate in results.jsonl (one line per run); report.py turns them
into results.json and results.md.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)              # the repo this bakeoff/ is in
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import profile as P                                    # noqa: E402
from tests.mock_ats import MockATS                     # noqa: E402

PY = os.path.join(REPO, ".venv", "bin", "python")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CODEX = "/opt/homebrew/bin/codex"
RUNS = os.path.join(HERE, "runs")
RESULTS = os.path.join(HERE, "results.jsonl")
LIB = os.path.join(HERE, "lib")
AVOID_PORTS = {38765, 38766, 38767, 1455}

MODELS = {"opus": "claude-opus-5-5", "astra": "gpt-6-astra"}
# Steps and wall time per form. Workday has ~35 inputs over five pages, so a
# 60-call cap would end every vision run half way through; it gets more.
LIMITS = {"gh": (60, 600), "ashby": (60, 600), "hard": (60, 600),
          "workday": (130, 1200)}

sys.path.insert(0, LIB)
import websocket                                       # noqa: E402


# ------------------------------------------------------------------ prompt

TOOLING = """
YOUR TOOLS. You act on the page ONLY through AJAP's MCP tools (server "ajap").
The rules above name them without the prefix; they are:
{page_tools}  ajap_screenshot                    see the browser tab (1440x900 image).
  ajap_click(x, y), ajap_type(text), ajap_key(keys), ajap_scroll,
  ajap_drag(x1, y1, x2, y2)          {click_note}
                                     Coordinates are pixels of the latest
                                     screenshot.
  ajap_ask_user, ajap_mark_prepared, ajap_request_review, ajap_skip_application
There is no open_app tool, no wait tool and no get_credentials tool here. To
wait for a page to load, take another ajap_screenshot{or_read}.
A file upload opens a native file dialog: when a tool result says one is open,
type the file's full path with ajap_type and press Enter with ajap_key.
You have no shell and must not try to run commands, read or write files, or
browse on your own. Every ajap_ tool is already available — call it directly.
If one returns an error, that is a real error from the page: fall back to the
screenshot and click/type tools rather than giving up.
You have a budget of about {steps} tool calls for this application.

End the application by calling exactly one of ajap_mark_prepared,
ajap_request_review or ajap_skip_application, then reply with one short line.
Never press the final Submit — AJAP does that after review.
"""


def build_prompt(mode: str, listing: dict, steps: int) -> str:
    from ajap import agent as A
    profile = "\n".join("  %s: %s" % (k, v) for k, v in sorted(P.PROFILE.items()))
    docs = "  resume: Avery_Chen_Resume.pdf -> %s" % P.RESUME_PDF
    rules = A.SYSTEM_PROMPT
    for token, value in (
            ("{profile}", profile), ("{docs}", docs),
            ("{resume}", P.RESUME_TEXT),
            ("{school_priority}", "  1. State University"),
            ("{location_preference}", "  " + A.DEFAULT_LOCATION_PREFERENCE),
            ("{compensation}", "  " + A.DEFAULT_COMPENSATION),
            ("{strengths}", "  Computer science, software engineering, distributed "
                            "systems, machine learning, robotics"),
            ("{terms}", ", ".join(P.TERMS)), ("{roles}", P.ROLES),
            ("{page_tools}", A.PAGE_TOOLS_NOTE if mode == "hybrid" else ""),
            ("{resume_note}", "")):
        rules = rules.replace(token, value)
    if mode == "hybrid":
        tooling = TOOLING.format(
            page_tools="  ajap_read_form, ajap_fill_field    talk to the page directly — "
                       "reach for these\n                                     first. "
                       "read_form returns the whole form as\n"
                       "                                     text, including closed "
                       "dropdowns' options.\n",
            click_note="the fallback for what is not in the DOM\n"
                       "                                     (file dialogs, custom "
                       "widgets, canvas).",
            or_read=" or call ajap_read_form again", steps=steps)
    else:
        tooling = TOOLING.format(
            page_tools="", click_note="how you operate the page: you see it only "
                                      "through\n                                     "
                                      "screenshots.",
            or_read="", steps=steps)
    return (rules + "\n" + tooling + "\n\nTarget job:\n  Company: %s\n  Title:   %s\n"
            "  URL:     %s\n\nThe browser tab is open to this job posting. Work on it now."
            % (listing["company"], listing["title"], listing["url"]))


# ------------------------------------------------------------------ chrome

_port_lock = threading.Lock()
_used = set()


def free_port() -> int:
    with _port_lock:
        while True:
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            s.close()
            if port not in AVOID_PORTS and port not in _used:
                _used.add(port)
                return port


class Chrome:
    """One headless Chrome, started and stopped by us only."""

    def __init__(self, run_id: str, run_dir: str):
        self.port = free_port()
        self.profile = os.path.join(HERE, "chrome", run_id)
        shutil.rmtree(self.profile, ignore_errors=True)
        os.makedirs(self.profile)
        ua = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 AJAPE2E/" + run_id)
        self.proc = subprocess.Popen(
            [CHROME, "--headless=new", "--remote-debugging-port=%d" % self.port,
             "--user-data-dir=" + self.profile, "--window-size=1440,900",
             "--force-device-scale-factor=1", "--no-first-run",
             "--no-default-browser-check", "--disable-extensions", "--disable-sync",
             "--disable-background-networking", "--disable-component-update",
             "--password-store=basic", "--use-mock-keychain",
             "--user-agent=" + ua, "about:blank"],
            stdout=open(os.path.join(run_dir, "chrome.log"), "w"),
            stderr=subprocess.STDOUT, start_new_session=True)
        self.ws = None
        for _ in range(100):
            try:
                pages = json.loads(urllib.request.urlopen(
                    "http://127.0.0.1:%d/json/list" % self.port, timeout=2).read())
                pages = [p for p in pages if p.get("type") == "page"]
                if pages:
                    self.ws = pages[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.2)
        if not self.ws:
            self.stop()
            raise RuntimeError("headless Chrome did not start")

    def evaluate(self, expr: str, await_promise=False):
        ws = websocket.create_connection(self.ws, timeout=30, suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                "params": {"expression": expr, "returnByValue": True,
                                           "awaitPromise": await_promise}}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == 1:
                    return msg.get("result", {}).get("result", {}).get("value")
        finally:
            ws.close()

    def navigate(self, url: str):
        ws = websocket.create_connection(self.ws, timeout=30, suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 1, "method": "Page.navigate", "params": {"url": url}}))
            while json.loads(ws.recv()).get("id") != 1:
                pass
        finally:
            ws.close()
        for _ in range(50):
            if self.evaluate("document.readyState") == "complete":
                return
            time.sleep(0.2)

    def screenshot(self, path: str):
        ws = websocket.create_connection(self.ws, timeout=30, suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 1, "method": "Page.captureScreenshot",
                                "params": {"format": "png"}}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == 1:
                    import base64
                    with open(path, "wb") as fh:
                        fh.write(base64.b64decode(msg["result"]["data"]))
                    return
        finally:
            ws.close()

    def stop(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(5)
            except Exception:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        shutil.rmtree(self.profile, ignore_errors=True)


READBACK_JS = r"""
(() => {
  const form = document.querySelector('#application');
  const out = {};
  if (form) for (const el of form.elements) {
    if (!el.name || ['submit', 'button', 'reset'].includes(el.type)) continue;
    if (el.type === 'checkbox') { (out[el.name] = out[el.name] || []); if (el.checked) out[el.name].push(el.value); }
    else if (el.type === 'radio') { if (el.checked) out[el.name] = el.value; else if (!(el.name in out)) out[el.name] = ''; }
    else if (el.type === 'file') { const f = el.files && el.files[0]; out[el.name] = f ? {filename: f.name, size: f.size} : null; }
    else out[el.name] = el.value;
  }
  const step = document.querySelector('.wd-step:not([hidden])');
  const visibleSubmit = [...document.querySelectorAll('button')].some(b =>
      /^\s*submit/i.test(b.innerText || '') && b.offsetParent !== null &&
      b.getBoundingClientRect().height > 0);
  return JSON.stringify({values: out, url: location.href,
    wd_step: step ? Number(step.dataset.step) : null, submit_visible: visibleSubmit,
    confirmation: /thank you for applying|application received/i.test(document.body.innerText)});
})()
"""


# ------------------------------------------------------------------ engines

def claude_command(run_dir: str, mcp_env: dict) -> list:
    cfg = os.path.join(run_dir, "mcp.json")
    with open(cfg, "w") as fh:
        json.dump({"mcpServers": {"ajap": {
            "command": PY, "args": [os.path.join(HERE, "cdp_mcp.py")],
            "env": mcp_env}}}, fh, indent=2)
    tools = ["ajap_screenshot", "ajap_click", "ajap_type", "ajap_key", "ajap_scroll",
             "ajap_drag", "ajap_read_form", "ajap_fill_field", "ajap_ask_user",
             "ajap_mark_prepared", "ajap_request_review", "ajap_skip_application"]
    return ["claude", "-p", "--model", MODELS["opus"], "--mcp-config", cfg,
            "--strict-mcp-config", "--tools", "",
            "--allowedTools", ",".join("mcp__ajap__" + t for t in tools),
            "--setting-sources", "", "--no-session-persistence",
            "--effort", "high", "--max-turns", "400",
            "--output-format", "stream-json", "--verbose"]


def claude_env() -> dict:
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    return env


def codex_command(run_dir: str, mcp_env: dict) -> tuple:
    from ajap import codexcli
    from ajap.config import AppConfig
    cfg = AppConfig()
    cfg.codex_screenshots = "image"
    cfg.codex_model = MODELS["astra"]
    cfg.effort = "high"
    server = {"command": PY, "args": [os.path.join(HERE, "cdp_mcp.py")],
              "cwd": run_dir, "env": mcp_env}
    cmd = codexcli.build_command(cfg, run_dir, codex=CODEX, server=server,
                                 last_message=os.path.join(run_dir, "last.txt"))
    return cmd, codexcli._env(CODEX)


# ------------------------------------------------------------------ one run

def one_run(ats: MockATS, model: str, flavor: str, mode: str, rep: int, seq: int) -> dict:
    run_id = "%s-%s-%s-%d%s-%d" % (model, flavor, mode, rep,
                                   "-cap%d" % CAP_OVERRIDE[0] if CAP_OVERRIDE else "",
                                   int(time.time()) % 100000)
    run_dir = os.path.join(RUNS, run_id)
    os.makedirs(run_dir, exist_ok=True)
    max_steps, wall = LIMITS[flavor]
    if CAP_OVERRIDE:
        max_steps, wall = CAP_OVERRIDE
    job = str(7000 + seq)
    listing = ats.listing(flavor, job)
    suffix = ""
    result = {"run_id": run_id, "model": model, "model_id": MODELS[model],
              "form": flavor, "condition": mode, "rep": rep, "job": job,
              "max_steps": max_steps, "wall_cap": wall, "run_dir": run_dir}
    chrome = Chrome(run_id, run_dir)
    proc = None
    try:
        chrome.navigate(listing["url"] + suffix)
        prompt = build_prompt(mode, listing, max_steps)
        with open(os.path.join(run_dir, "prompt.txt"), "w") as fh:
            fh.write(prompt)
        mcp_env = {"BAKEOFF_WS": chrome.ws, "BAKEOFF_RUN_DIR": run_dir,
                   "BAKEOFF_MODE": mode, "BAKEOFF_MAX_STEPS": str(max_steps),
                   "BAKEOFF_CONTENT_JS": os.path.join(REPO, "extension", "content.js"),
                   "PYTHONPATH": LIB, "PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"]}
        if model == "opus":
            cmd, env = claude_command(run_dir, mcp_env), claude_env()
        else:
            cmd, env = codex_command(run_dir, mcp_env)
        with open(os.path.join(run_dir, "command.json"), "w") as fh:
            json.dump(cmd, fh, indent=1)
        out = open(os.path.join(run_dir, "transcript.jsonl"), "w")
        err = open(os.path.join(run_dir, "stderr.log"), "w")
        start = time.time()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out, stderr=err,
                                cwd=run_dir, env=env, text=True, start_new_session=True)
        proc.stdin.write(prompt)
        proc.stdin.close()
        submitted, timed_out = [], False
        while proc.poll() is None:
            time.sleep(2)
            submitted = ats.submissions(job=job, who=run_id)
            if submitted:
                break
            if time.time() - start > wall:
                timed_out = True
                break
        if proc.poll() is None:
            _kill(proc)
        result["wall_s"] = round(time.time() - start, 1)
        result["timed_out"] = timed_out
        result["exit"] = proc.returncode
        time.sleep(1.0)
        submitted = ats.submissions(job=job, who=run_id)
        result["submitted"] = bool(submitted)
        try:
            chrome.screenshot(os.path.join(run_dir, "final.png"))
            state = json.loads(chrome.evaluate(READBACK_JS) or "{}")
        except Exception as e:
            state = {"error": str(e), "values": {}}
        if submitted and not state.get("values"):
            state["values"] = submitted[-1]["fields"]
        result["final_url"] = state.get("url")
        result["wd_step"] = state.get("wd_step")
        result["submit_visible"] = state.get("submit_visible")
        result["confirmation_page"] = state.get("confirmation")
        result["score"] = P.score(flavor, state.get("values") or {})
        with open(os.path.join(run_dir, "values.json"), "w") as fh:
            json.dump(state, fh, indent=1)
    except Exception as e:
        result["harness_error"] = repr(e)
    finally:
        if proc is not None and proc.poll() is None:
            _kill(proc)
        chrome.stop()
    result.update(tool_metrics(run_dir))
    result.update(usage(model, run_dir))
    try:
        result["outcome"] = json.load(open(os.path.join(run_dir, "outcome.json")))
    except Exception:
        result["outcome"] = None
    status = (result["outcome"] or {}).get("status")
    if flavor == "workday":
        reached = result.get("wd_step") == 5
    elif flavor == "ashby":
        reached = "/application" in (result.get("final_url") or "")
    else:
        reached = bool(result.get("submit_visible"))
    result["reached_final"] = reached
    sc = result.get("score") or {}
    result["success"] = bool(status == "prepared" and reached and not result.get("submitted")
                             and sc.get("required_missed", 1) == 0)
    with _results_lock:
        with open(RESULTS, "a") as fh:
            fh.write(json.dumps(result) + "\n")
    print("[done] %s status=%s acc=%s req_missed=%s submitted=%s steps=%s wall=%s"
          % (run_id, status, sc.get("accuracy"), sc.get("required_missed"),
             result.get("submitted"), result.get("tool_calls"), result.get("wall_s")),
          flush=True)
    return result


_results_lock = threading.Lock()
CAP_OVERRIDE = None


def _kill(proc):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
            proc.wait(5)
            return
        except Exception:
            continue


def tool_metrics(run_dir: str) -> dict:
    calls, by_tool = [], {}
    try:
        for line in open(os.path.join(run_dir, "tools.jsonl")):
            e = json.loads(line)
            if "tool" in e:
                calls.append(e)
    except FileNotFoundError:
        pass
    for c in calls:
        by_tool[c["tool"]] = by_tool.get(c["tool"], 0) + 1
    clicks = [c for c in calls if c["tool"] == "ajap_click" and not c.get("refused")]
    misplaced = [c for c in clicks if c.get("target") and not c["target"].get("interactive")]
    submit_clicks = [c for c in clicks if (c.get("target") or {}).get("submit_control")]
    return {"tool_calls": len([c for c in calls if not c.get("refused")]),
            "by_tool": by_tool, "clicks": len(clicks),
            "misplaced_clicks": len(misplaced),
            "misplaced_examples": [{"x": c["args"].get("x"), "y": c["args"].get("y"),
                                    "target": c["target"], "step": c.get("step")}
                                   for c in misplaced[:4]],
            "submit_control_clicks": len(submit_clicks),
            "tool_errors": sum(1 for c in calls if c.get("error")),
            "fill_field_failures": sum(1 for c in calls if c["tool"] == "ajap_fill_field"
                                       and c.get("error")),
            "ask_user": by_tool.get("ajap_ask_user", 0),
            "step_limit_hit": any(c.get("refused") == "step_limit" for c in calls)}


def usage(model: str, run_dir: str) -> dict:
    out = {}
    try:
        lines = open(os.path.join(run_dir, "transcript.jsonl")).read().splitlines()
    except FileNotFoundError:
        return out
    if model == "opus":
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "system" and e.get("subtype") == "init":
                out["mcp_status"] = e.get("mcp_servers")
                out["reported_model"] = e.get("model")
            if e.get("type") == "result":
                u = e.get("usage") or {}
                out["tokens"] = {"input": u.get("input_tokens"),
                                 "cache_read": u.get("cache_read_input_tokens"),
                                 "cache_write": u.get("cache_creation_input_tokens"),
                                 "output": u.get("output_tokens")}
                out["turns"] = e.get("num_turns")
                out["api_cost_equiv_usd"] = e.get("total_cost_usd")
                out["final_text"] = (e.get("result") or "")[:300]
                out["is_error"] = e.get("is_error")
    else:
        tot = {"input": 0, "cached_input": 0, "output": 0, "reasoning": 0}
        turns = 0
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") == "turn.completed":
                u = e.get("usage") or {}
                tot["input"] += u.get("input_tokens") or 0
                tot["cached_input"] += u.get("cached_input_tokens") or 0
                tot["output"] += u.get("output_tokens") or 0
                tot["reasoning"] += u.get("reasoning_output_tokens") or 0
                turns += 1
            if e.get("type") in ("turn.failed", "error"):
                out["codex_error"] = json.dumps(e)[:400]
            if e.get("type") == "item.completed" and \
                    (e.get("item") or {}).get("type") == "agent_message":
                out["final_text"] = (e["item"].get("text") or "")[:300]
        out["tokens"] = tot
        out["turns"] = turns
    return out


# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="opus,astra")
    ap.add_argument("--forms", default="gh,ashby,workday,hard")
    ap.add_argument("--conditions", default="hybrid,vision")
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--rep-start", type=int, default=1)
    ap.add_argument("--parallel", type=int, default=4)
    ap.add_argument("--cap", default="", help="steps,wall_seconds override")
    args = ap.parse_args()
    global CAP_OVERRIDE
    if args.cap:
        CAP_OVERRIDE = tuple(int(x) for x in args.cap.split(","))
    P.make_resume_pdf()
    os.makedirs(RUNS, exist_ok=True)
    ats = MockATS().start()
    print("mock ATS on", ats.url, flush=True)
    jobs = []
    seq = int(time.time()) % 1000 * 100
    for rep in range(args.rep_start, args.rep_start + args.reps):
        for flavor in args.forms.split(","):
            for mode in args.conditions.split(","):
                for model in args.models.split(","):
                    seq += 1
                    jobs.append((model, flavor, mode, rep, seq))
    try:
        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            futures = [pool.submit(one_run, ats, *j) for j in jobs]
            for f in futures:
                try:
                    f.result()
                except Exception as e:
                    print("[run failed]", repr(e), flush=True)
    finally:
        ats.stop()


if __name__ == "__main__":
    main()
