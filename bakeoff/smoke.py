"""Drive cdp_mcp.py by hand: JSON-RPC over stdio against a headless tab."""
import json, os, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE); sys.path.insert(0, REPO)
import run as R, profile as P
from tests.mock_ats import MockATS
P.make_resume_pdf()
ats = MockATS().start()
flavor, mode = sys.argv[1], sys.argv[2]
rd = os.path.join(HERE, "smoke", flavor + "-" + mode); os.makedirs(rd, exist_ok=True)
open(os.path.join(rd, "tools.jsonl"), "w").close()
ch = R.Chrome("smoke-" + flavor, rd)
url = ats.listing(flavor, 42)["url"] + ("/application" if flavor == "ashby" else "")
ch.navigate(url)
env = dict(os.environ, BAKEOFF_WS=ch.ws, BAKEOFF_RUN_DIR=rd, BAKEOFF_MODE=mode,
           BAKEOFF_CONTENT_JS=os.path.join(REPO, "extension", "content.js"), PYTHONPATH=R.LIB)
p = subprocess.Popen([R.PY, os.path.join(HERE, "cdp_mcp.py")], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, text=True, env=env)
n = [0]
def rpc(method, params=None):
    n[0] += 1
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params or {}}) + "\n"); p.stdin.flush()
    return json.loads(p.stdout.readline())
def tool(name, **a):
    r = rpc("tools/call", {"name": name, "arguments": a})["result"]
    txt = " ".join(c.get("text", "") for c in r["content"] if c["type"] == "text")
    print(">>", name, a, "->", ("ERR " if r["isError"] else "") + txt[:1500]); return r
rpc("initialize", {"protocolVersion": "2024-11-05"})
print([t["name"] for t in rpc("tools/list")["result"]["tools"]])
try:
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        if line == "VALUES":
            print(json.dumps(json.loads(ch.evaluate(R.READBACK_JS))["values"])[:3000]); continue
        if line.startswith("EVAL "):
            print("EVAL", ch.evaluate(line[5:])); continue
        if line.startswith("CLICKSEL "):
            r = json.loads(ch.evaluate("(()=>{const e=document.querySelector(%s);e.scrollIntoView({block:'center'});const r=e.getBoundingClientRect();return JSON.stringify([Math.round(r.x+r.width/2),Math.round(r.y+r.height/2)])})()" % json.dumps(line[9:])))
            tool("ajap_click", x=r[0], y=r[1]); continue
        name, _, arg = line.partition(" ")
        tool(name, **(json.loads(arg) if arg else {}))
finally:
    p.kill(); ch.stop(); ats.stop()
