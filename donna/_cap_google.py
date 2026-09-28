"""Google Calendar, for people whose people.json "calendar" is "google".

Primary: Google Calendar API v3 with an OAuth "Desktop app" client.
One-time setup (on any machine with a browser):
  1. console.cloud.google.com -> new project -> enable "Google Calendar API"
  2. OAuth consent screen: External, add yourself as a test user, then
     PUBLISH the app ("In production") - in "Testing" Google expires refresh
     tokens after 7 days. Unverified is fine for personal use.
  3. Credentials -> Create OAuth client ID -> Desktop app -> download JSON to
     data/donna/google_client.json
  4. python -m donna login google --person <id>
     Prints a URL; open it on any device, approve, then paste the final
     (possibly "can't connect") localhost URL back into the terminal - or, if
     the browser is on this Mac, the local listener catches it by itself.
Tokens: data/donna/<person>/tokens/google.json (refreshed automatically).

Read-only fallback without OAuth: put the calendar's "Secret address in iCal
format" in data/donna/config.json as {"google_ics_url": {"<id>": "https://..."}}.
"""

from __future__ import annotations

import datetime as dt
import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse

import requests

from ._cap_browser import data_root

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/calendar.readonly"


class GoogleAuthError(RuntimeError):
    pass


def client_path():
    return os.environ.get("DONNA_GOOGLE_CLIENT") or os.path.join(data_root(), "google_client.json")


def token_path(person_id):
    d = os.path.join(data_root(), person_id, "tokens")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "google.json")


def load_client() -> dict:
    p = client_path()
    if not os.path.exists(p):
        raise GoogleAuthError(f"Google OAuth client missing: save the Desktop-app client JSON to {p}")
    with open(p) as f:
        j = json.load(f)
    return j.get("installed") or j.get("web") or j


def ics_url(person_id) -> str | None:
    try:
        with open(os.path.join(data_root(), "config.json")) as f:
            v = json.load(f).get("google_ics_url")
    except (OSError, ValueError):
        return None
    if isinstance(v, dict):
        return v.get(person_id)
    return v or None


def has_token(person_id):
    return os.path.exists(token_path(person_id))


# ------------------------------------------------------------------ login
def login(person_id: str, printer=print, reader=input, port: int = 0) -> dict:
    c = load_client()
    state = secrets.token_urlsafe(16)
    got: dict = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state and "code" in q:
                got["code"] = q["code"][0]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Donna: Google Calendar connected. You can close this tab.")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", port), H)
    redirect = f"http://127.0.0.1:{srv.server_port}/"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state})
    printer("Open this URL, sign in as the calendar owner and approve:\n" + url)
    printer("If the last page fails to load (phone), copy its full address and paste it here.")

    def _stdin():
        try:
            line = reader("Pasted URL (or wait): ").strip()
            q = urllib.parse.parse_qs(urllib.parse.urlparse(line).query)
            if q.get("state", [""])[0] == state and "code" in q:
                got["code"] = q["code"][0]
        except Exception:
            pass
    threading.Thread(target=_stdin, daemon=True).start()
    end = time.time() + 900
    while "code" not in got and time.time() < end:
        time.sleep(0.5)
    srv.shutdown()
    if "code" not in got:
        raise GoogleAuthError("No authorization code received.")
    t = requests.post(TOKEN_URL, data={"code": got["code"], "client_id": c["client_id"],
                                       "client_secret": c.get("client_secret", ""), "redirect_uri": redirect,
                                       "grant_type": "authorization_code"}, timeout=30).json()
    if "access_token" not in t:
        raise GoogleAuthError(str(t))
    _save(person_id, t)
    return t


# ------------------------------------------------------- phone-friendly login
# Google's device flow doesn't allow Calendar scopes, so by text it's the
# desktop-app loopback flow: the person opens the link on their phone, approves,
# and lands on http://127.0.0.1:<port>/?code=... which can't load there — they
# paste that address (or just the code) back. PKCE protects the code.
PHONE_REDIRECT = "http://127.0.0.1:8765/"


def phone_auth_start(redirect: str = PHONE_REDIRECT) -> dict:
    """{url, state, verifier, redirect} for a sign-in finished by pasting."""
    import base64
    import hashlib
    c = load_client()
    state = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    return {"url": url, "state": state, "verifier": verifier, "redirect": redirect}


def code_from_reply(text: str, state: str) -> str | None:
    """The authorization code from a pasted redirect URL (state must match) or
    a bare pasted code."""
    import re
    text = (text or "").strip()
    m = re.search(r"https?://\S+", text)
    if m or "code=" in text:
        raw = m.group(0) if m else text
        q = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query or raw.split("?", 1)[-1])
        if "code" not in q:
            return None
        if q.get("state", [state])[0] != state:
            return None
        return q["code"][0]
    m = re.fullmatch(r"(4/[0-9A-Za-z_\-]{10,})", text)
    return m.group(1) if m else None


def phone_auth_finish(person_id: str, start: dict, code: str, http=requests) -> dict:
    c = load_client()
    t = http.post(TOKEN_URL, data={"code": code, "client_id": c["client_id"],
                                   "client_secret": c.get("client_secret", ""),
                                   "redirect_uri": start["redirect"], "grant_type": "authorization_code",
                                   "code_verifier": start["verifier"]}, timeout=30).json()
    if "access_token" not in t:
        raise GoogleAuthError(t.get("error_description") or t.get("error") or str(t))
    _save(person_id, t)
    return t


def _save(person_id, t, old=None):
    data = {"access_token": t["access_token"],
            "refresh_token": t.get("refresh_token") or (old or {}).get("refresh_token"),
            "expires_at": time.time() + int(t.get("expires_in", 3600)) - 120}
    p = token_path(person_id)
    with open(p, "w") as f:
        json.dump(data, f)
    os.chmod(p, 0o600)


def access_token(person_id, http=requests) -> str:
    p = token_path(person_id)
    if not os.path.exists(p):
        raise GoogleAuthError(f"Google Calendar isn't connected for {person_id}. Run once: "
                              f"python -m donna login google --person {person_id}")
    with open(p) as f:
        tok = json.load(f)
    if tok.get("expires_at", 0) > time.time():
        return tok["access_token"]
    c = load_client()
    t = http.post(TOKEN_URL, data={"client_id": c["client_id"], "client_secret": c.get("client_secret", ""),
                                   "refresh_token": tok.get("refresh_token"), "grant_type": "refresh_token"},
                  timeout=30).json()
    if "access_token" not in t:
        raise GoogleAuthError(f"Google sign-in expired ({t.get('error')}); run the login again.")
    _save(person_id, t, tok)
    return t["access_token"]


# ------------------------------------------------------------------ client
class GoogleCalendar:
    def __init__(self, person_id, http=requests, token=None):
        self.person_id, self.http, self._token = person_id, http, token

    def _h(self):
        return {"Authorization": f"Bearer {self._token or access_token(self.person_id, self.http)}"}

    def events(self, start: dt.datetime, end: dt.datetime, calendar="primary", top=50) -> list[dict]:
        r = self.http.get(f"{API}/calendars/{urllib.parse.quote(calendar)}/events", headers=self._h(), params={
            "timeMin": start.astimezone().isoformat(), "timeMax": end.astimezone().isoformat(),
            "singleEvents": "true", "orderBy": "startTime", "maxResults": top}, timeout=30)
        if r.status_code == 401:
            raise GoogleAuthError("Google Calendar sign-in expired (401).")
        if r.status_code >= 400:
            raise RuntimeError(f"Google Calendar {r.status_code}: {r.text[:200]}")
        return r.json().get("items", [])

    def create_event(self, title, start: dt.datetime, end: dt.datetime, location="", body="",
                     attendees=None, all_day=False, calendar="primary") -> dict:
        tz = _tz()
        if all_day:
            ev = {"start": {"date": start.date().isoformat()},
                  "end": {"date": (end.date() if end.date() > start.date() else start.date() + dt.timedelta(days=1)).isoformat()}}
        else:
            ev = {"start": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz},
                  "end": {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz}}
        ev["summary"] = title
        if location:
            ev["location"] = location
        if body:
            ev["description"] = body
        if attendees:
            ev["attendees"] = [{"email": a} for a in attendees]
        r = self.http.post(f"{API}/calendars/{urllib.parse.quote(calendar)}/events", headers=self._h(), json=ev,
                           params={"sendUpdates": "all" if attendees else "none"}, timeout=30)
        if r.status_code == 401:
            raise GoogleAuthError("Google Calendar sign-in expired (401).")
        if r.status_code >= 400:
            raise RuntimeError(f"Google Calendar {r.status_code}: {r.text[:200]}")
        return r.json()

    def _send(self, method, event_id, calendar="primary", notify=False, **kw):
        r = self.http.request(method, f"{API}/calendars/{urllib.parse.quote(calendar)}/events/"
                              f"{urllib.parse.quote(event_id)}", headers=self._h(),
                              params={"sendUpdates": "all" if notify else "none"}, timeout=30, **kw)
        if r.status_code == 401:
            raise GoogleAuthError("Google Calendar sign-in expired (401).")
        if r.status_code >= 400 and not (method == "DELETE" and r.status_code == 410):
            raise RuntimeError(f"Google Calendar {r.status_code}: {r.text[:200]}")
        return r.json() if r.content else {}

    def update_event(self, event_id, title=None, start: dt.datetime | None = None,
                     end: dt.datetime | None = None, location=None, body=None,
                     notify=False, calendar="primary") -> dict:
        tz, ev = _tz(), {}
        if title:
            ev["summary"] = title
        if start:
            ev["start"] = {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz}
        if end:
            ev["end"] = {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz}
        if location is not None:
            ev["location"] = location
        if body is not None:
            ev["description"] = body
        return self._send("PATCH", event_id, calendar, notify, json=ev)

    def delete_event(self, event_id, notify=False, calendar="primary") -> None:
        self._send("DELETE", event_id, calendar, notify)


def _tz():
    try:
        return os.path.realpath("/etc/localtime").split("zoneinfo/")[1]
    except Exception:
        return "UTC"


def norm_events(items: list[dict]) -> list[dict]:
    out = []
    for e in items:
        s, en = e.get("start") or {}, e.get("end") or {}
        all_day = "date" in s and "dateTime" not in s

        def p(x):
            v = x.get("dateTime") or x.get("date")
            if not v:
                return None
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
            return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
        out.append({"title": e.get("summary") or "(no title)", "start": p(s), "end": p(en), "all_day": all_day,
                    "location": e.get("location") or "", "id": e.get("id", ""),
                    "attendees": [a.get("email", "") for a in e.get("attendees") or []
                                  if a.get("email") and not a.get("self")]})
    return out


# ------------------------------------------------------------- ICS fallback
def _unfold(text):
    return text.replace("\r\n ", "").replace("\n ", "").replace("\r\n\t", "").replace("\n\t", "")


def _ics_dt(val: str, params: str) -> tuple[dt.datetime, bool]:
    if "VALUE=DATE" in params or len(val) == 8:
        return dt.datetime.strptime(val[:8], "%Y%m%d"), True
    if val.endswith("Z"):
        d = dt.datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
        return d.astimezone().replace(tzinfo=None), False
    d = dt.datetime.strptime(val[:15], "%Y%m%dT%H%M%S")
    tzid = next((p.split("=", 1)[1] for p in params.split(";") if p.startswith("TZID=")), None)
    if tzid:
        try:
            from zoneinfo import ZoneInfo
            d = d.replace(tzinfo=ZoneInfo(tzid)).astimezone().replace(tzinfo=None)
        except Exception:
            pass
    return d, False


_BYDAY = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def parse_ics(text: str, start: dt.datetime, end: dt.datetime) -> list[dict]:
    """VEVENTs in [start, end); expands simple DAILY/WEEKLY RRULEs (COUNT/UNTIL/BYDAY/INTERVAL)."""
    out = []
    for block in _unfold(text).split("BEGIN:VEVENT")[1:]:
        block = block.split("END:VEVENT")[0]
        props: dict = {}
        exdates = set()
        for line in block.splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            name, _, params = k.partition(";")
            if name == "EXDATE":
                for x in v.split(","):
                    try:
                        exdates.add(_ics_dt(x, params)[0])
                    except ValueError:
                        pass
            else:
                props[name] = (v, params)
        if "DTSTART" not in props or props.get("STATUS", ("",))[0] == "CANCELLED":
            continue
        s, all_day = _ics_dt(*props["DTSTART"])
        e = _ics_dt(*props["DTEND"])[0] if "DTEND" in props else s + (dt.timedelta(days=1) if all_day else dt.timedelta(hours=1))
        dur = e - s
        title = props.get("SUMMARY", ("(no title)",))[0].replace("\\,", ",").replace("\\n", " ")
        loc = props.get("LOCATION", ("",))[0].replace("\\,", ",")
        starts = [s]
        if "RRULE" in props:
            rr = dict(p.split("=", 1) for p in props["RRULE"][0].split(";") if "=" in p)
            freq, interval = rr.get("FREQ"), int(rr.get("INTERVAL", 1))
            count = int(rr["COUNT"]) if "COUNT" in rr else None
            until = _ics_dt(rr["UNTIL"], "")[0] if "UNTIL" in rr else None
            days = sorted(_BYDAY[d[-2:]] for d in rr.get("BYDAY", "").split(",") if d[-2:] in _BYDAY)
            if freq in ("DAILY", "WEEKLY"):
                starts, cur, n = [], s, 0
                while cur < end and (until is None or cur <= until) and (count is None or n < count) and n < 2000:
                    if freq == "DAILY":
                        starts.append(cur)
                        n += 1
                        cur += dt.timedelta(days=interval)
                    else:
                        week0 = (cur - dt.timedelta(days=cur.weekday())).replace(hour=0, minute=0, second=0)
                        for wd in (days or [s.weekday()]):
                            c = week0 + dt.timedelta(days=wd)
                            c = c.replace(hour=s.hour, minute=s.minute)
                            if c < s or (until and c > until) or (count is not None and n >= count):
                                continue
                            starts.append(c)
                            n += 1
                        cur = week0 + dt.timedelta(weeks=interval)
        for st in starts:
            if st in exdates:
                continue
            if st < end and st + dur > start:
                out.append({"title": title, "start": st, "end": st + dur, "all_day": all_day,
                            "location": loc, "id": props.get("UID", ("",))[0]})
    out.sort(key=lambda x: x["start"])
    return out


def ics_events(person_id, start, end, http=requests) -> list[dict]:
    url = ics_url(person_id)
    if not url:
        raise GoogleAuthError(f"Google Calendar isn't connected for {person_id}. Run once: "
                              f"python -m donna login google --person {person_id} "
                              f"(or set google_ics_url in data/donna/config.json for read-only)")
    r = http.get(url, timeout=30)
    r.raise_for_status()
    return parse_ics(r.text, start, end)
