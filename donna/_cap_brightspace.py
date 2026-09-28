"""Brightspace (settings.brightspace_url) via the person's signed-in headless profile.

The D2L Valence REST API (/d2l/api/...) accepts the browser session cookie
for same-origin GETs, so we open the saved profile headlessly, land on
/d2l/home, and run fetch() calls inside the page. Parsing is pure and tested
against fixtures. Results are cached for a few minutes to avoid relaunching
the browser for every question.
"""

from __future__ import annotations

import datetime as dt
import html as _html
import json
import os
import re
import time

from ._cap_browser import (NeedsLogin, SERVICES, brightspace_url, data_root,
                           has_profile, open_context)
CACHE_SECS = 600
DEFAULT_LP, DEFAULT_LE = "1.46", "1.75"


# ------------------------------------------------------------------ parsing
def parse_time(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo:
        d = d.astimezone().replace(tzinfo=None)
    return d


def pick_versions(versions_json) -> tuple[str, str]:
    lp, le = DEFAULT_LP, DEFAULT_LE
    for p in versions_json or []:
        code = (p.get("ProductCode") or "").lower()
        latest = p.get("LatestVersion") or ""
        if code == "lp" and latest:
            lp = latest
        elif code == "le" and latest:
            le = latest
    return lp, le


def parse_enrollments(j, now: dt.datetime | None = None) -> list[dict]:
    """myenrollments -> [{id, name, code}] for active course offerings."""
    now = now or dt.datetime.now()
    out = []
    for it in (j or {}).get("Items", []):
        ou = it.get("OrgUnit") or {}
        acc = it.get("Access") or {}
        typ = (ou.get("Type") or {})
        if typ.get("Id") not in (3, None) and (typ.get("Code") or "").lower() != "course offering":
            continue
        if acc.get("IsActive") is False or acc.get("CanAccess") is False:
            continue
        end = parse_time(acc.get("EndDate"))
        if end and end < now - dt.timedelta(days=14):
            continue
        start = parse_time(acc.get("StartDate"))
        if start and start > now + dt.timedelta(days=30):
            continue
        out.append({"id": ou.get("Id"), "name": ou.get("Name") or "", "code": ou.get("Code") or ""})
    return out


def short_course(name: str, code: str = "") -> str:
    m = re.search(r"\b([A-Z]{2,5})\s?(\d{3,5})\b", name or "") or re.search(r"\b([A-Z]{2,5})\s?(\d{3,5})", code or "")
    return f"{m.group(1)} {m.group(2)}" if m else (name or code)[:30]


def parse_events(j, courses: dict | None = None) -> list[dict]:
    """calendar/events/myEvents ObjectListPage (or plain list) -> sorted upcoming items."""
    items = j.get("Objects", []) if isinstance(j, dict) else (j or [])
    out = []
    for e in items:
        due = parse_time(e.get("EndDateTime") or e.get("StartDateTime"))
        ent = e.get("AssociatedEntity") or {}
        kind = (ent.get("AssociatedEntityType") or "").split(".")[-1] or "Event"
        ou = e.get("OrgUnitId")
        course = (courses or {}).get(ou) or e.get("OrgUnitName") or ""
        out.append({"title": e.get("Title") or "", "due": due, "course": short_course(course) if course else "",
                    "kind": kind, "all_day": bool(e.get("IsAllDayEvent")), "org_unit": ou})
    out.sort(key=lambda x: x["due"] or dt.datetime.max)
    return out


def parse_dropbox(j, course: str = "") -> list[dict]:
    out = []
    for f in j or []:
        due = parse_time(f.get("DueDate")) or parse_time((f.get("Availability") or {}).get("EndDate"))
        if f.get("IsHidden"):
            continue
        out.append({"title": f.get("Name") or "", "due": due, "course": course, "kind": "Assignment",
                    "all_day": False, "org_unit": None})
    return out


def parse_news(j, course: str = "") -> list[dict]:
    out = []
    for n in j or []:
        if n.get("IsHidden"):
            continue
        body = (n.get("Body") or {})
        text = body.get("Text") or re.sub(r"<[^>]+>", " ", body.get("Html") or "")
        out.append({"course": course, "title": n.get("Title") or "", "date": parse_time(n.get("StartDate")),
                    "text": " ".join(_html.unescape(text).split())})
    out.sort(key=lambda x: x["date"] or dt.datetime.min, reverse=True)
    return out


def parse_grades(values, final=None, course: str = "") -> dict:
    items = []
    for g in values or []:
        name = g.get("GradeObjectName") or ""
        disp = (g.get("DisplayedGradeString") or "").strip()
        num, den = g.get("PointsNumerator"), g.get("PointsDenominator")
        if not disp and num is not None and den:
            disp = f"{num:g}/{den:g}"
        if disp:
            items.append({"name": name, "grade": disp,
                          "type": g.get("GradeObjectTypeName") or ""})
    fin = None
    if final:
        fin = (final.get("DisplayedGradeString") or "").strip()
        if not fin and final.get("PointsNumerator") is not None and final.get("PointsDenominator"):
            fin = f"{100 * final['PointsNumerator'] / final['PointsDenominator']:.1f}%"
    return {"course": course, "final": fin, "items": items}


# --------------------------------------------------------------- formatting
def fmt_due(d: dt.datetime | None, now=None) -> str:
    if not d:
        return "no due date"
    now = now or dt.datetime.now()
    days = (d.date() - now.date()).days
    t = d.strftime("%-I:%M%p").lower().replace(":00", "")
    if days == 0:
        return f"today {t}"
    if days == 1:
        return f"tomorrow {t}"
    if 1 < days < 7:
        return d.strftime("%a ") + t
    return d.strftime("%b %-d ") + t


def fmt_upcoming(items: list[dict], now=None, limit=15) -> str:
    if not items:
        return "Nothing due in that window."
    lines = []
    for it in items[:limit]:
        c = f"{it['course']}: " if it["course"] else ""
        lines.append(f"- {c}{it['title']} - due {fmt_due(it['due'], now)}")
    if len(items) > limit:
        lines.append(f"(+{len(items) - limit} more)")
    return "\n".join(lines)


# ------------------------------------------------------------------- client
_FETCH_JS = """async (paths) => {
  const out = {};
  await Promise.all(paths.map(async (p) => {
    try {
      const r = await fetch(p, {credentials: 'include', headers: {'Accept': 'application/json'}});
      const t = await r.text();
      let body = null; try { body = JSON.parse(t); } catch (e) { body = null; }
      out[p] = {status: r.status, body};
    } catch (e) { out[p] = {status: 0, body: null, error: String(e)}; }
  }));
  return out;
}"""


class Brightspace:
    def __init__(self, person_id: str, fetcher=None):
        """fetcher(paths) -> {path: {status, body}} (tests inject one)."""
        self.person_id = person_id
        self._fetcher = fetcher or self._browser_fetch
        self._cache_path = os.path.join(data_root(), person_id, "brightspace_cache.json")
        self._versions = None

    def _browser_fetch(self, paths: list[str]) -> dict:
        if not has_profile(self.person_id, "brightspace"):
            raise NeedsLogin("brightspace", self.person_id)
        with open_context(self.person_id, "brightspace") as ctx:
            page = ctx.new_page()
            host = brightspace_url()
            if not host:
                raise RuntimeError("Brightspace isn't set up: set brightspace_url in "
                                   "data/donna/config.json (or DONNA_BRIGHTSPACE_URL)")
            page.goto(host + "/d2l/home", wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_url(re.compile(re.escape(host) + r"/d2l/"), timeout=30000)
            except Exception:
                pass
            if not SERVICES["brightspace"]["ok"](page.url):
                raise NeedsLogin("brightspace", self.person_id)
            return page.evaluate(_FETCH_JS, paths)

    # tiny json cache ------------------------------------------------------
    def _cache(self) -> dict:
        try:
            with open(self._cache_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_cache(self, c):
        try:
            os.makedirs(os.path.dirname(self._cache_path), exist_ok=True)
            with open(self._cache_path, "w") as f:
                json.dump(c, f)
        except OSError:
            pass

    def get(self, paths: list[str], fresh: bool = False) -> dict:
        cache = self._cache()
        now = time.time()
        need = [p for p in paths if fresh or p not in cache or now - cache[p]["t"] > CACHE_SECS]
        if need:
            res = self._fetcher(need)
            for p, r in res.items():
                if r.get("status") in (401, 403) and "/versions/" not in p:
                    raise NeedsLogin("brightspace", self.person_id)
                cache[p] = {"t": now, "status": r.get("status"), "body": r.get("body")}
            self._save_cache(cache)
        return {p: cache.get(p, {}).get("body") for p in paths}

    def versions(self) -> tuple[str, str]:
        if not self._versions:
            v = self.get(["/d2l/api/versions/"])["/d2l/api/versions/"]
            self._versions = pick_versions(v)
        return self._versions

    def courses(self) -> list[dict]:
        lp, _ = self.versions()
        p = f"/d2l/api/lp/{lp}/enrollments/myenrollments/?orgUnitTypeId=3"
        return parse_enrollments(self.get([p])[p])

    def upcoming(self, days: int = 7, now: dt.datetime | None = None) -> list[dict]:
        _, le = self.versions()
        now = now or dt.datetime.now()
        cs = self.courses()
        names = {c["id"]: c["name"] for c in cs}
        start = (now - dt.timedelta(hours=12)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        end = (now + dt.timedelta(days=days)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        p = f"/d2l/api/le/{le}/calendar/events/myEvents/?startDateTime={start}&endDateTime={end}"
        body = self.get([p])[p]
        items = parse_events(body, names) if body is not None else []
        if not items:   # fall back to assignment folders per course
            paths = {f"/d2l/api/le/{le}/{c['id']}/dropbox/folders/": c for c in cs}
            res = self.get(list(paths))
            for path, c in paths.items():
                items += parse_dropbox(res.get(path), short_course(c["name"], c["code"]))
        items = [i for i in items if i["due"] and now - dt.timedelta(hours=12) <= i["due"] <= now + dt.timedelta(days=days)]
        items.sort(key=lambda x: x["due"])
        return items

    def announcements(self, course_query: str = "", limit: int = 8) -> list[dict]:
        _, le = self.versions()
        cs = _filter_courses(self.courses(), course_query)
        paths = {f"/d2l/api/le/{le}/{c['id']}/news/": c for c in cs}
        res = self.get(list(paths))
        out = []
        for p, c in paths.items():
            out += parse_news(res.get(p), short_course(c["name"], c["code"]))
        out.sort(key=lambda x: x["date"] or dt.datetime.min, reverse=True)
        return out[:limit]

    def grades(self, course_query: str = "") -> list[dict]:
        _, le = self.versions()
        cs = _filter_courses(self.courses(), course_query)
        paths = []
        for c in cs:
            paths += [f"/d2l/api/le/{le}/{c['id']}/grades/values/myGradeValues/",
                      f"/d2l/api/le/{le}/{c['id']}/grades/final/values/myGradeValue"]
        res = self.get(paths)
        out = []
        for c in cs:
            v = res.get(f"/d2l/api/le/{le}/{c['id']}/grades/values/myGradeValues/")
            f = res.get(f"/d2l/api/le/{le}/{c['id']}/grades/final/values/myGradeValue")
            out.append(parse_grades(v, f if isinstance(f, dict) else None, short_course(c["name"], c["code"])))
        return out


def _filter_courses(cs, q):
    if not q:
        return cs
    ql = q.lower().replace(" ", "")
    hit = [c for c in cs if ql in (c["name"] + c["code"]).lower().replace(" ", "")]
    return hit or cs


def fmt_announcements(items, n_chars=220) -> str:
    if not items:
        return "No announcements."
    out = []
    for a in items:
        d = a["date"].strftime("%b %-d") if a["date"] else ""
        t = a["text"] if len(a["text"]) <= n_chars else a["text"][: n_chars - 1] + "…"
        out.append(f"- {a['course']} ({d}): {a['title']} - {t}")
    return "\n".join(out)


def fmt_grades(gs, per_course=6) -> str:
    if not gs:
        return "No courses found."
    out = []
    for g in gs:
        head = f"{g['course']}: " + (f"final {g['final']}" if g["final"] else "no final grade shown")
        items = [i for i in g["items"] if i["type"].lower() != "category"][-per_course:]
        body = "; ".join(f"{i['name']} {i['grade']}" for i in items)
        out.append(head + (f" | {body}" if body else ""))
    return "\n".join(out)
