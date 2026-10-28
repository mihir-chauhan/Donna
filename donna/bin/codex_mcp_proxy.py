"""The stdio MCP server Codex spawns for one of Donna's tool servers.

A dumb pipe: every JSON-RPC line Codex writes on stdin goes to Donna's tool
bridge (codex_engine.py) over a unix socket, and the bridge's answer comes
back on stdout. The tools themselves, and the hooks that guard them
(approvals, private paths, task isolation), run inside Donna, exactly as
they do for Claude. Standard library only, so it starts in milliseconds.

    python codex_mcp_proxy.py <socket path> <server name>
"""
import json
import socket
import sys
import threading

_out = threading.Lock()


def _write(obj) -> None:
    line = json.dumps(obj, separators=(",", ":")) + "\n"
    with _out:
        sys.stdout.write(line)
        sys.stdout.flush()


def _forward(path: str, server: str, msg: dict) -> None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(path)
            s.sendall((json.dumps({"server": server, "msg": msg}) + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        reply = json.loads(buf.decode() or "null") if buf.strip() else None
    except Exception as e:      # Donna went away: fail this one request
        reply = None
        if "id" in msg and msg.get("method"):
            reply = {"jsonrpc": "2.0", "id": msg["id"],
                     "error": {"code": -32603, "message": f"Donna's tool bridge: {e}"}}
    if reply is not None:
        _write(reply)


def main(argv) -> int:
    path, server = argv[1], argv[2]
    threads = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        # Requests run side by side (a long ask_person must not block a
        # quick read); the handshake goes first, in order.
        if msg.get("method") in ("initialize", "notifications/initialized"):
            _forward(path, server, msg)
            continue
        t = threading.Thread(target=_forward, args=(path, server, msg), daemon=True)
        t.start()
        threads.append(t)
        threads = [x for x in threads if x.is_alive()]
    for t in threads:
        t.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
