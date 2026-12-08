"""Brightspace via the open-source `brightspace-mcp-server`
(github.com/RohanMuppa/brightspace-mcp-server), wired for Donna.

Donna's newer Brightspace engine. It talks to that MCP server (installed on
this Mac under settings.brightspace_mcp_home / DONNA_BS_HOME) through a tiny
Node bridge (`donna-bridge.mjs` next to it), so Donna rides its real code
path: announcements, grades, upcoming due dates *with direct links*,
syllabus, assignment/quiz links and file downloads.

Sign-in is the school's SSO (e.g. Microsoft Entra) with a verification code
texted to the person's phone. The server is run so an unattended sign-in
picks the "Text a code" method and reads the code from a file Donna fills
after the person texts it: see `run_brightspace_mcp`, the SignInManager
runner.

Turned on with env `DONNA_BS_ENGINE=mcp` (or the word "mcp" in
data/donna/brightspace_engine). With it off, Donna keeps using the built-in
`_cap_brightspace.Brightspace`.

The output shapes mirror `_cap_brightspace` exactly, so the existing
`fmt_upcoming` / `fmt_announcements` / `fmt_grades` formatters and the
`brightspace_*` handlers work unchanged; link-aware formatting is additive.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import threading

from . import _cap_brightspace as base
from ._cap_browser import NeedsLogin, brightspace_url, data_root, sso_user

ENGINE = "mcp"
_ALIASES = {"mcp", "rohan"}        # "rohan": the name older installs used
SESSION_SUBDIR = "brightspace_mcp"
LEGACY_SUBDIR = "brightspace_rohan"


def _base() -> str:
    return brightspace_url()


def engine() -> str:
    """Which Brightspace engine Donna uses: 'mcp' or '' (the built-in one).

    DONNA_BS_ENGINE wins when set; otherwise the setting file
    data/donna/brightspace_engine (one word). Kept in a file so switching needs
    no LaunchAgent/env change -- and switching back is `echo builtin > ...`.
    """
    env = (os.environ.get("DONNA_BS_ENGINE") or "").strip().lower()
    if env:
        return ENGINE if env in _ALIASES else ""
    try:
        with open(os.path.join(data_root(), "brightspace_engine")) as f:
            return ENGINE if f.read().strip().lower() in _ALIASES else ""
    except OSError:
        return ""

# Where the server checkout + bridge live: DONNA_BS_HOME, else
# settings.brightspace_mcp_home, else this default.
DEFAULT_HOME = "~/.local/share/donna/brightspace-mcp"


def _home() -> str:
    home = os.environ.get("DONNA_BS_HOME") or ""
    if not home:
        try:
            from . import settings
            home = settings.Settings.load().brightspace_mcp_home or ""
        except Exception:
            home = ""
    return os.path.expanduser(home or DEFAULT_HOME)


def _server_entry() -> str:
    return os.path.join(_home(), "brightspace-mcp-server", "build", "index.js")


def _bridge_entry() -> str:
    return os.path.join(_home(), "donna-bridge.mjs")


def _refresh_entry() -> str:
    return os.path.join(_home(), "refresh.mjs")


def _auth_cli() -> str:
    return os.path.join(_home(), "brightspace-mcp-server", "build", "auth-cli.js")


def _node() -> str:
    for p in ("/opt/homebrew/bin/node", "/usr/local/bin/node"):
        if os.path.exists(p):
            return p
    return os.environ.get("DONNA_NODE") or "node"


def _session_dir(person_id: str) -> str:
    d = os.path.join(data_root(), person_id, SESSION_SUBDIR)
    legacy = os.path.join(data_root(), person_id, LEGACY_SUBDIR)
    if not os.path.exists(d) and os.path.isdir(legacy):
        return legacy           # a session imported from an older install
    os.makedirs(d, exist_ok=True)
    return d


def _code_file(person_id: str) -> str:
    return os.path.join(_session_dir(person_id), "mfa-code.txt")


def _default_user(person_id: str) -> str:
    return sso_user(person_id)


def _username(person_id: str, creds_get=None) -> str:
    if creds_get:
        try:
            got = creds_get(person_id)
            if got and got[0]:
                return got[0]
        except Exception:
            pass
    return _default_user(person_id)


def _env(person_id: str, username: str | None = None, password: str | None = None) -> dict:
    env = dict(os.environ)
    env["D2L_BASE_URL"] = _base()
    env["D2L_USERNAME"] = username or _default_user(person_id)
    env["D2L_SESSION_DIR"] = _session_dir(person_id)
    env["D2L_HEADLESS"] = "true"
    env["D2L_MFA_METHOD"] = "sms"
    env["D2L_MFA_CODE_FILE"] = _code_file(person_id)
    env.setdefault("D2L_MFA_CODE_WAIT_MS", str(15 * 60 * 1000))
    # Drive the Mac's installed Google Chrome for the sign-in browser, so we
    # don't depend on Playwright's bundled Chromium download.
    env.setdefault("D2L_BROWSER_CHANNEL", os.environ.get("DONNA_BS_BROWSER_CHANNEL", "chrome"))
    env["DONNA_BS_SERVER"] = _server_entry()
    # Every bridge call is a fresh server process, so the server's throttled
    # "Update available" notice rides on every result and has broken parsing
    # before. Donna pins the server version itself; no npm lookup per call.
    env["D2L_NO_UPDATE_CHECK"] = "1"
    env["PATH"] = "/opt/homebrew/bin:" + env.get("PATH", "")
    if password:
        env["D2L_PASSWORD"] = password
    return env


# ----------------------------------------------------------------- bridge
def _bridge(person_id: str, tool: str, args: dict | None = None, timeout: int = 120):
    """Call one of the server's tools through the bridge; return its structured JSON.

    Raises NeedsLogin when the server reports it isn't authenticated (so Donna's
    existing auth handler routes it to the SMS sign-in), or RuntimeError on a
    real tool error.
    """
    cmd = [_node(), _bridge_entry(), tool, json.dumps(args or {})]
    try:
        p = subprocess.run(cmd, env=_env(person_id), capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{tool} timed out")
    lines = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError(f"{tool}: no output ({(p.stderr or '')[:200]})")
    try:
        res = json.loads(lines[-1])
    except ValueError:
        raise RuntimeError(f"{tool}: bad output {lines[-1][:200]}")
    if not res.get("ok"):
        if res.get("kind") == "auth":
            raise NeedsLogin("brightspace", person_id)
        raise RuntimeError(res.get("error") or f"{tool} failed")
    return _structured(tool, res)


def _structured(tool: str, res: dict):
    """The tool's JSON payload. Every tool of the server answers JSON, so a success
    without it is a broken reply (e.g. a notice glued onto the JSON), and it must
    surface as an error rather than read as "no courses"."""
    if res.get("structured") is not None:
        return res["structured"]
    text = (res.get("text") or "").lstrip()
    try:
        return json.JSONDecoder().raw_decode(text)[0]
    except ValueError:
        raise RuntimeError(f"{tool}: unreadable reply {text[:200]!r}")


def available_tools(person_id: str = "me") -> list[str]:
    res = _bridge_raw(person_id, "list")
    return res.get("tools", []) if isinstance(res, dict) else []


def _bridge_raw(person_id: str, tool: str, args: dict | None = None, timeout: int = 120) -> dict:
    cmd = [_node(), _bridge_entry(), tool, json.dumps(args or {})]
    p = subprocess.run(cmd, env=_env(person_id), capture_output=True, text=True, timeout=timeout)
    lines = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
    return json.loads(lines[-1]) if lines else {"ok": False, "error": "no output"}


# ----------------------------------------------------------------- client
class McpBrightspace:
    """Same surface as `_cap_brightspace.Brightspace`, backed by brightspace-mcp-server."""

    def __init__(self, person_id: str, bridge=None):
        self.person_id = person_id
        self._injected = bridge is not None
        self._warm = None
        self._bridge = bridge or self._checked_bridge

    def _checked_bridge(self, tool, args=None):
        # A fast, browser-free session check first, so a signed-out call returns
        # NeedsLogin at once instead of waiting on the server's own 5-minute
        # browser auto-login. Donna then drives the SMS sign-in itself.
        if self._warm is None:
            self._warm = session_state(self.person_id) == "warm"
        if not self._warm:
            raise NeedsLogin("brightspace", self.person_id)
        return _bridge(self.person_id, tool, args)

    # -- courses ---------------------------------------------------------
    def courses(self) -> list[dict]:
        data = self._bridge("get_my_courses") or []
        return [{"id": c.get("id"), "name": c.get("name") or "", "code": c.get("code") or ""}
                for c in data if c.get("id") is not None]

    # -- upcoming (with links) ------------------------------------------
    def upcoming(self, days: int = 7, now: dt.datetime | None = None) -> list[dict]:
        data = self._bridge("get_upcoming_due_dates", {"daysAhead": int(days or 7)}) or []
        out = []
        for it in data:
            out.append({
                "title": it.get("title") or "",
                "due": base.parse_time(it.get("dueDate")),
                "course": base.short_course(it.get("courseName") or ""),
                "kind": (it.get("type") or "").capitalize() or "Event",
                "all_day": False,
                "org_unit": it.get("courseId"),
                "link": it.get("url"),
                "location": it.get("location"),
            })
        out.sort(key=lambda x: x["due"] or dt.datetime.max)
        return out

    # -- announcements ---------------------------------------------------
    def announcements(self, course_query: str = "", limit: int = 8) -> list[dict]:
        data = self._bridge("get_announcements", {"count": int(limit or 8)}) or []
        out = []
        for a in data:
            text = a.get("body") or a.get("text") or ""
            text = " ".join(base._html.unescape(base.re.sub(r"<[^>]+>", " ", text)).split())
            date = base.parse_time(a.get("startDate") or a.get("createdDate")
                                   or a.get("created") or a.get("date"))
            out.append({
                "course": base.short_course(a.get("courseName") or a.get("course") or ""),
                "title": a.get("title") or "",
                "date": date,
                "text": text,
            })
        out = _filter_by_course(out, course_query, key="course")
        out.sort(key=lambda x: x["date"] or dt.datetime.min, reverse=True)
        return out[:limit]

    # -- grades ----------------------------------------------------------
    def grades(self, course_query: str = "") -> list[dict]:
        cs = base._filter_courses(self.courses(), course_query)
        out = []
        for c in cs:
            data = self._bridge("get_my_grades", {"courseId": c["id"]}) or {}
            gvals = data.get("grades") if isinstance(data, dict) else None
            items = []
            for g in gvals or []:
                disp = (g.get("value") or "").strip() if g.get("value") else ""
                num, den = g.get("pointsNumerator"), g.get("pointsDenominator")
                if not disp and num is not None and den:
                    disp = f"{num:g}/{den:g}"
                if disp:
                    items.append({"name": g.get("name") or "", "grade": disp, "type": ""})
            out.append({"course": base.short_course(c["name"], c["code"]),
                        "final": None, "items": items,
                        "link": _gradebook_link(c["id"])})
        return out

    # -- syllabus (new) --------------------------------------------------
    def syllabus(self, course_query: str) -> dict:
        """The course overview syllabus, else the first content file named
        'syllabus' (how most University courses post it), downloaded locally."""
        c = _one_course(self.courses(), course_query)
        if not c:
            return {"course": course_query, "error": "no matching course"}
        name = base.short_course(c["name"], c["code"])
        dest = _download_dir(self.person_id, name)
        data = self._bridge("get_syllabus", {"courseId": c["id"]}) or {}
        if data.get("description") or data.get("hasAttachment"):
            if data.get("hasAttachment"):
                data = self._bridge("get_syllabus", {"courseId": c["id"], "downloadPath": dest}) or data
            return {"course": name, "description": data.get("description") or "",
                    "path": data.get("savedTo") or data.get("filePath") or data.get("path"),
                    "link": f"{_base()}/d2l/le/content/{c['id']}/Home"}
        files = self.find_files(c, "syllabus")
        if not files:
            return {"course": name, "error": "no syllabus posted on Brightspace"}
        f = files[0]
        got = self.download(c, f, dest)
        return {"course": name, "title": f["title"], "path": got.get("path"), "link": f["link"]}

    # -- course files + downloads (new) --------------------------------
    def find_files(self, course: dict, query: str = "") -> list[dict]:
        data = self._bridge("get_course_content", {"courseId": course["id"]}) or {}
        out, q = [], (query or "").lower()

        def walk(nodes, path=""):
            for n in nodes or []:
                title = n.get("title") or ""
                if n.get("type") == "topic":
                    if not q or q in title.lower() or q in path.lower():
                        tid = n.get("topicId") or n.get("id")
                        out.append({"title": title, "topicId": tid, "kind": n.get("topicType") or "",
                                    "module": path,
                                    "link": f"{_base()}/d2l/le/content/{course['id']}/viewContent/{tid}/View"})
                walk(n.get("children"), title if not path else f"{path} / {title}")
        walk(data.get("contentTree"))
        return out

    def download(self, course: dict, f: dict, dest: str) -> dict:
        if f.get("kind") not in ("file", ""):
            return {"path": None}
        data = self._bridge("download_file", {"courseId": course["id"], "topicId": f["topicId"],
                                              "downloadPath": dest}) or {}
        path = data.get("savedTo") or data.get("filePath") or data.get("path")
        if not path and data.get("filename"):
            path = os.path.join(dest, data["filename"])
        return {"path": path, "raw": data}

    def download_matching(self, course_query: str, file_query: str, limit: int = 3) -> list[dict]:
        c = _one_course(self.courses(), course_query)
        if not c:
            return []
        name = base.short_course(c["name"], c["code"])
        dest = _download_dir(self.person_id, name)
        out = []
        for f in [f for f in self.find_files(c, file_query) if f["kind"] == "file"][:limit]:
            got = self.download(c, f, dest)
            out.append({"course": name, "title": f["title"], "path": got.get("path"), "link": f["link"]})
        return out

    # -- assignments (new, with submit links) ---------------------------
    def assignments(self, course_query: str = "") -> list[dict]:
        cs = base._filter_courses(self.courses(), course_query)
        out = []
        for c in cs:
            data = self._bridge("get_assignments", {"courseId": c["id"]}) or []
            items = data if isinstance(data, list) else data.get("assignments", [])
            for a in items or []:
                out.append({
                    "course": base.short_course(c["name"], c["code"]),
                    "title": a.get("name") or a.get("title") or "",
                    "due": base.parse_time(a.get("dueDate")),
                    "link": a.get("url") or a.get("submissionUrl"),
                    "status": a.get("status") or "",
                })
        out.sort(key=lambda x: x["due"] or dt.datetime.max)
        return out


def _download_dir(person_id: str, course: str) -> str:
    """~/Donna/<Name>/Brightspace/<course>/ -- where downloaded course files land."""
    try:
        from . import persons
        root = persons.get(person_id).workspace
    except Exception:
        root = os.path.join(data_root(), person_id)
    d = os.path.join(root, "Brightspace", course.replace("/", "-"))
    os.makedirs(d, exist_ok=True)
    return d


def _gradebook_link(course_id) -> str:
    return f"{_base()}/d2l/lms/grades/my_grades/main.d2l?ou={course_id}"


def _filter_by_course(items, q, key="course"):
    if not q:
        return items
    ql = q.lower().replace(" ", "")
    hit = [i for i in items if ql in (i.get(key) or "").lower().replace(" ", "")]
    return hit or items


def _one_course(cs, q):
    hit = base._filter_courses(cs, q)
    return hit[0] if hit else (cs[0] if cs else None)


# --------------------------------------------------------------- formatting
def fmt_upcoming(items, now=None, limit=15) -> str:
    """Like base.fmt_upcoming, but appends the direct link to each item."""
    if not items:
        return "Nothing due in that window."
    lines = []
    for it in items[:limit]:
        c = f"{it['course']}: " if it.get("course") else ""
        line = f"- {c}{it['title']} - due {base.fmt_due(it.get('due'), now)}"
        if it.get("link"):
            line += f"\n  {it['link']}"
        lines.append(line)
    if len(items) > limit:
        lines.append(f"(+{len(items) - limit} more)")
    return "\n".join(lines)


def fmt_assignments(items, limit=20) -> str:
    if not items:
        return "No assignments found."
    lines = []
    for a in items[:limit]:
        c = f"{a['course']}: " if a.get("course") else ""
        due = f" - due {base.fmt_due(a['due'])}" if a.get("due") else ""
        line = f"- {c}{a['title']}{due}"
        if a.get("link"):
            line += f"\n  {a['link']}"
        lines.append(line)
    return "\n".join(lines)


def fmt_syllabus(res) -> str:
    if not res:
        return "No syllabus."
    if res.get("error"):
        return f"{res.get('course', '')}: {res['error']}."
    parts = [f"Syllabus - {res.get('course', '')}" + (f" ({res['title']})" if res.get("title") else "")]
    if res.get("path"):
        parts.append(f"Saved to: {res['path']}")
    if res.get("link"):
        parts.append(f"Link: {res['link']}")
    if res.get("description"):
        parts.append(res["description"][:1500])
    return "\n".join(parts)


def fmt_downloads(items) -> str:
    if not items:
        return "No matching files found."
    lines = []
    for f in items:
        lines.append(f"- {f['course']}: {f['title']}" + (f"\n  saved: {f['path']}" if f.get("path") else " (couldn't download)")
                     + f"\n  {f['link']}")
    return "\n".join(lines)


# ----------------------------------------------------------- connectivity
def session_state(person_id: str) -> str:
    """'warm' (token good), 'login' (cookie dead), or 'error'. Never prompts."""
    try:
        p = subprocess.run([_node(), _refresh_entry()], env=_env(person_id),
                          capture_output=True, text=True, timeout=60)
    except Exception:
        return "error"
    return {0: "warm", 4: "login"}.get(p.returncode, "error")


def is_connected(person_id: str) -> bool:
    marker = os.path.join(_session_dir(person_id), ".donna_login_ok")
    return os.path.exists(marker)


def _mark_connected(person_id: str) -> None:
    with open(os.path.join(_session_dir(person_id), ".donna_login_ok"), "w") as f:
        f.write(dt.datetime.now().strftime("%Y-%m-%d %H:%M"))


# ----------------------------------------------- SignInManager runner (SMS)
def run_brightspace_mcp(mgr, flow):
    """SignInManager runner: headless university SSO via the server's auth-cli,
    relaying the SMS code the person texts. Returns True on success, or (False, why).

    Mirrors signin.run_browser's contract so it drops into DEFAULT_RUNNERS.
    """
    from .signin import Cancelled, TimeoutWait

    person_id = flow.person_id
    creds = mgr.creds.get(person_id)
    if not creds:
        v = mgr.ask(flow, "creds", "creds")
        if v is None:
            raise TimeoutWait("no login")
        if v == "__cancel__":
            raise Cancelled()
        mgr.creds.set(person_id, v[0], v[1])
        creds = v
    user, pw = creds

    code_file = _code_file(person_id)
    try:
        os.remove(code_file)
    except OSError:
        pass

    env = _env(person_id, username=user, password=pw)
    proc = subprocess.Popen([_node(), _auth_cli(), "--automatic"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    # Drain stderr (progress/logs) so the pipe never blocks the child.
    def _drain():
        for line in iter(proc.stderr.readline, ""):
            if line.strip():
                pass
    threading.Thread(target=_drain, daemon=True).start()

    asked = False
    try:
        for line in iter(proc.stdout.readline, ""):
            line = line.strip()
            if not line:
                continue
            if line == "MFA_CODE_NEEDED" and not asked:
                asked = True
                code = mgr.ask(flow, "code", "code")
                if code is None:
                    proc.kill()
                    raise TimeoutWait("no code")
                if code in ("__cancel__",):
                    proc.kill()
                    raise Cancelled()
                if isinstance(code, str):
                    with open(code_file, "w") as f:
                        f.write("".join(ch for ch in code if ch.isdigit()))
            # MFA_NUMBER / MFA_PENDING: number-match fallback — Duo is gone at
            # University, so this is rarely hit, but relay it just in case.
            elif line.startswith("MFA_NUMBER:") and not asked:
                asked = True
                mgr.say(flow, "number", code=line.split(":", 1)[1])
    finally:
        try:
            rc = proc.wait(timeout=300)
        except Exception:
            proc.kill()
            rc = proc.poll()

    if rc == 0:
        _mark_connected(person_id)
        return True
    reasons = {2: "a sign-in is already in progress", 3: "MFA is cooling down",
               4: "this sign-in method isn't supported", 5: "the Mac keychain is locked",
               6: "Brightspace was unreachable", 7: "the code wasn't approved in time"}
    return False, reasons.get(rc, f"sign-in failed (code {rc})")
