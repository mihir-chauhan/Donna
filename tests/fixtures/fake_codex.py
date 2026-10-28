#!/usr/bin/env python3
"""A stand-in for `codex exec --json` (tests of donna/codex_engine.py).

It reads the mcp_servers.* -c overrides like the real CLI, starts each
server's command (Donna's stdio proxy), does the MCP handshake, and for
every line `CALL <server>.<tool> <json args>` in the prompt makes that tool
call. It prints the same JSON events Codex does and ends with an
agent_message: "fake codex: <tool results joined by ' | '>".

FAKE_CODEX_FAIL=1 exits 1 with an error event (Codex itself out).
FAKE_CODEX_LOG=<path> appends the argv and prompt there.
"""
import json
import os
import re
import subprocess
import sys
import tomllib
import uuid


def overrides(argv):
    out = {}
    for i, a in enumerate(argv):
        if a == "-c" and i + 1 < len(argv):
            k, _, v = argv[i + 1].partition("=")
            try:
                out[k] = tomllib.loads(f"x = {v}")["x"]
            except Exception:
                out[k] = v
    return out


def servers(over):
    found = {}
    for k, v in over.items():
        m = re.match(r"mcp_servers\.([^.]+)\.(command|args)$", k)
        if m:
            found.setdefault(m.group(1), {})[m.group(2)] = v
    return found


class Server:
    def __init__(self, cfg):
        self.p = subprocess.Popen([cfg["command"], *cfg.get("args", [])], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        self.n = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "fake-codex", "version": "0"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()

    def rpc(self, method, params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method,
                                       "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                return {"error": {"message": "server closed"}}
            msg = json.loads(line)
            if msg.get("id") == self.n:
                return msg

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


def emit(obj):
    print(json.dumps(obj), flush=True)


def main():
    argv = sys.argv[1:]
    prompt = sys.stdin.read()
    if os.environ.get("FAKE_CODEX_LOG"):
        with open(os.environ["FAKE_CODEX_LOG"], "a") as fh:
            fh.write(json.dumps({"argv": argv, "prompt": prompt}) + "\n")
    thread = argv[argv.index("resume") + 1] if "resume" in argv else str(uuid.uuid4())
    emit({"type": "thread.started", "thread_id": thread})
    emit({"type": "turn.started"})
    if os.environ.get("FAKE_CODEX_FAIL"):
        emit({"type": "error", "message": "You've hit your usage limit (fake)"})
        emit({"type": "turn.failed", "error": {"message": "You've hit your usage limit (fake)"}})
        return 1
    over = overrides(argv)
    live = {name: Server(cfg) for name, cfg in servers(over).items()}
    listed = {name: [t["name"] for t in (s.rpc("tools/list", {}).get("result") or {}).get("tools", [])]
              for name, s in live.items()}
    got = []
    for m in re.finditer(r"^CALL (\w+)\.(\w+) (\{.*\})\s*$", prompt, re.M):
        server, tool, args = m.group(1), m.group(2), json.loads(m.group(3))
        item = {"id": f"item_{len(got)}", "type": "mcp_tool_call", "server": server, "tool": tool,
                "arguments": args, "status": "in_progress"}
        emit({"type": "item.started", "item": item})
        if server not in live:
            got.append(f"{server}.{tool}: no such server")
            continue
        r = live[server].rpc("tools/call", {"name": tool, "arguments": args})
        res = r.get("result") or {}
        text = " ".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if r.get("error"):
            text = "ERROR " + str(r["error"].get("message"))
        got.append(("DENIED " if res.get("isError") else "") + text.strip())
        emit({"type": "item.completed", "item": dict(item, status="completed", result=res)})
    for s in live.values():
        s.close()
    has_dev = "developer_instructions" in over
    reply = "fake codex: " + (" | ".join(got) if got else "hello") + \
        f" [servers={','.join(sorted(listed))}; tools={sum(len(v) for v in listed.values())}; dev={has_dev}]"
    emit({"type": "item.completed", "item": {"id": "item_x", "type": "agent_message", "text": reply}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
