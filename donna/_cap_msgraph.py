"""Outlook mail + calendar through Microsoft Graph (a school or work Microsoft 365, or a personal Outlook.com account).

Auth: OAuth 2.0 device-code flow, run once per person with
    python -m donna login outlook --person <id>
It prints a short code; the person enters it at microsoft.com/devicelogin on
ANY device (their phone is fine - nothing has to happen on this Mac's screen)
and completes university SSO + Duo. The refresh token is stored in
data/donna/<person>/tokens/msgraph.json and renewed automatically (rolling
~90 days of inactivity).

Client ID: configurable (DONNA_MS_CLIENT_ID or data/donna/config.json
"ms_client_id"). The default is Microsoft's own first-party "Microsoft Office"
public client, which is pre-consented for Mail/Calendar in most tenants and
supports device code; if the university's conditional access blocks device-code sign-in
the login prints the error and the browser (OWA) profile is the fallback.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from ._cap_browser import data_root

GRAPH = "https://graph.microsoft.com/v1.0"
DEFAULT_CLIENT_ID = "d3590ed6-52b3-4102-aeff-aad2292ab01c"   # Microsoft Office (public client)
DEFAULT_TENANT = "organizations"
SCOPES = "https://graph.microsoft.com/.default offline_access"


log = logging.getLogger("donna.msgraph")


class GraphAuthError(RuntimeError):
    pass


def _cfg(key, default):
    env = os.environ.get("DONNA_" + key.upper())
    if env:
        return env
    try:
        with open(os.path.join(data_root(), "config.json")) as f:
            return json.load(f).get(key) or default
    except (OSError, ValueError):
        return default


def token_path(person_id):
    d = os.path.join(data_root(), person_id, "tokens")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "msgraph.json")


def local_tz_name() -> str:
    try:
        p = os.path.realpath("/etc/localtime")
        return p.split("zoneinfo/")[1]
    except Exception:
        return "UTC"


# ------------------------------------------------------------------- auth
def device_start(person_id: str, http=requests) -> dict:
    """Begin a device-code sign-in: {verification_uri, user_code, device_code,
    interval, expires_in, message, client_id, tenant}."""
    client_id = _cfg("ms_client_id", DEFAULT_CLIENT_ID)
    tenant = _cfg("ms_tenant", DEFAULT_TENANT)
    base = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"
    r = http.post(f"{base}/devicecode", data={"client_id": client_id, "scope": SCOPES}, timeout=30)
    j = r.json()
    if "device_code" not in j:
        raise GraphAuthError(j.get("error_description") or str(j))
    j.setdefault("verification_uri", "https://microsoft.com/devicelogin")
    j["client_id"], j["tenant"] = client_id, tenant
    return j


def device_poll(person_id: str, j: dict, http=requests, sleep=time.sleep, clock=time.time,
                should_stop=lambda: False) -> dict:
    """Poll until the person finished the device-code sign-in; saves the token."""
    base = f"https://login.microsoftonline.com/{j['tenant']}/oauth2/v2.0"
    interval = int(j.get("interval", 5))
    end = clock() + int(j.get("expires_in", 900))
    while clock() < end:
        if should_stop():
            raise GraphAuthError("Sign-in cancelled.")
        sleep(interval)
        t = http.post(f"{base}/token", data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": j["client_id"], "device_code": j["device_code"]}, timeout=30).json()
        if "access_token" in t:
            _save_token(person_id, t, j["client_id"], j["tenant"])
            return t
        err = t.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise GraphAuthError(t.get("error_description") or err or str(t))
    raise GraphAuthError("Device code expired before sign-in finished.")


def device_login(person_id: str, printer=print, http=requests) -> dict:
    j = device_start(person_id, http)
    printer(j.get("message") or f"Go to {j['verification_uri']} and enter {j['user_code']}")
    return device_poll(person_id, j, http)


def _save_token(person_id, t, client_id, tenant):
    data = {"access_token": t["access_token"], "refresh_token": t.get("refresh_token"),
            "expires_at": time.time() + int(t.get("expires_in", 3600)) - 120,
            "client_id": client_id, "tenant": tenant, "scope": t.get("scope", "")}
    p = token_path(person_id)
    with open(p, "w") as f:
        json.dump(data, f)
    os.chmod(p, 0o600)


def has_token(person_id) -> bool:
    return os.path.exists(token_path(person_id))


def access_token(person_id, http=requests) -> str:
    p = token_path(person_id)
    if not os.path.exists(p):
        raise GraphAuthError(f"Outlook isn't connected for {person_id}. Run once: "
                             f"python -m donna login outlook --person {person_id}")
    with open(p) as f:
        tok = json.load(f)
    if tok.get("expires_at", 0) > time.time():
        return tok["access_token"]
    if not tok.get("refresh_token"):
        raise GraphAuthError("Outlook sign-in expired; run the login again.")
    base = f"https://login.microsoftonline.com/{tok.get('tenant', DEFAULT_TENANT)}/oauth2/v2.0"
    t = http.post(f"{base}/token", data={"grant_type": "refresh_token", "client_id": tok["client_id"],
                                         "refresh_token": tok["refresh_token"], "scope": SCOPES},
                  timeout=30).json()
    if "access_token" not in t:
        raise GraphAuthError("Outlook sign-in expired (" + (t.get("error") or "?") +
                             f"); run: python -m donna login outlook --person {person_id}")
    t.setdefault("refresh_token", tok["refresh_token"])
    _save_token(person_id, t, tok["client_id"], tok.get("tenant", DEFAULT_TENANT))
    return t["access_token"]


# ------------------------------------------------------------------ client
class Graph:
    def __init__(self, person_id: str, http=requests, token: str | None = None):
        self.person_id = person_id
        self.http = http
        self._token = token

    def _headers(self, extra=None):
        tok = self._token or access_token(self.person_id, self.http)
        h = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json",
             "Prefer": f'outlook.timezone="{local_tz_name()}", outlook.body-content-type="text"'}
        h.update(extra or {})
        return h

    def req(self, method, path, **kw):
        url = path if path.startswith("http") else GRAPH + path
        r = self.http.request(method, url, headers=self._headers(kw.pop("headers", None)), timeout=30, **kw)
        if r.status_code == 401:
            raise GraphAuthError("Outlook token rejected; run the login again.")
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", {}).get("message")
            except ValueError:
                msg = r.text[:200]
            raise RuntimeError(f"Graph {method} {path} -> {r.status_code}: {msg}")
        return r.json() if r.content else {}

    # mail -------------------------------------------------------------------
    _SEL = "id,subject,from,receivedDateTime,isRead,bodyPreview,hasAttachments,isDraft"

    def list_messages(self, folder="inbox", top=10, unread_only=False) -> list[dict]:
        params = {"$top": top, "$select": self._SEL, "$orderby": "receivedDateTime desc"}
        if unread_only:
            params["$filter"] = "isRead eq false"
        return self.req("GET", f"/me/mailFolders/{folder}/messages", params=params).get("value", [])

    def search(self, query, top=10) -> list[dict]:
        q = query.replace('"', "")
        return self.req("GET", "/me/messages", params={"$search": f'"{q}"', "$top": top,
                                                        "$select": self._SEL}).get("value", [])

    def read(self, msg_id) -> dict:
        return self.req("GET", f"/me/messages/{msg_id}", params={
            "$select": "id,subject,from,toRecipients,ccRecipients,receivedDateTime,body,webLink"})

    def create_draft(self, to: list[str], subject: str, body: str, cc: list[str] | None = None,
                     reply_to_id: str | None = None) -> dict:
        rec = lambda xs: [{"emailAddress": {"address": a}} for a in xs or []]
        if reply_to_id:
            d = self.req("POST", f"/me/messages/{reply_to_id}/createReply")
            patch = {"body": {"contentType": "Text", "content": body}}
            if to:
                patch["toRecipients"] = rec(to)
            if cc:
                patch["ccRecipients"] = rec(cc)
            return self.req("PATCH", f"/me/messages/{d['id']}", json=patch) or d
        return self.req("POST", "/me/messages", json={
            "subject": subject, "body": {"contentType": "Text", "content": body},
            "toRecipients": rec(to), "ccRecipients": rec(cc)})

    def send_draft(self, draft_id: str) -> None:
        self.req("POST", f"/me/messages/{draft_id}/send")

    # calendar ---------------------------------------------------------------
    _EV_SEL = ("id,subject,start,end,location,isAllDay,isCancelled,isOrganizer,organizer,attendees,"
               "onlineMeeting,webLink")
    MAX_PARALLEL = 3        # Outlook allows 4 concurrent requests per app per mailbox; leave one free
    MAX_PAGES = 20          # per calendar (100 events a page)

    def calendars(self) -> list[dict]:
        """Every calendar in the mailbox (main, classes, a training plan, holidays, ...), main first."""
        cals = self.req("GET", "/me/calendars", params={
            "$select": "id,name,isDefaultCalendar,canEdit", "$top": 100}).get("value", [])
        return sorted(cals, key=lambda c: not c.get("isDefaultCalendar"))

    def _view(self, path, start: dt.datetime, end: dt.datetime, top=100) -> list[dict]:
        r = self.req("GET", path, params={
            "startDateTime": start.astimezone().isoformat(), "endDateTime": end.astimezone().isoformat(),
            "$orderby": "start/dateTime", "$top": top, "$select": self._EV_SEL})
        evs = list(r.get("value", []))
        for _ in range(self.MAX_PAGES - 1):
            if not r.get("@odata.nextLink"):
                break
            r = self.req("GET", r["@odata.nextLink"])
            evs += r.get("value", [])
        return evs

    def events(self, start: dt.datetime, end: dt.datetime, top=100) -> list[dict]:
        """Events in [start, end) from EVERY calendar in the mailbox, merged by start time.
        /me/calendarView alone is the main calendar only: classes or a training plan kept on
        their own calendar would be missed. Each event carries calendarName / calendarCanEdit.
        A calendar that can't be read is never dropped silently: self.calendars_read names the
        calendars that answered, self.calendars_missed the ones that didn't."""
        self.calendars_read, self.calendars_missed = [], []
        lo = start.astimezone().strftime("%Y-%m-%dT%H:%M:%S")

        def keep(e):    # calendarView also returns what ended exactly at `start` (yesterday's all-day)
            s, en = ((e.get(k) or {}).get("dateTime", "")[:19] for k in ("start", "end"))
            return not e.get("isCancelled") and not (s and en and s < lo and en <= lo)

        try:
            cals = self.calendars()
        except GraphAuthError:
            raise
        except Exception as e:
            log.warning("couldn't list calendars for %s (%s); main calendar only", self.person_id, e)
            cals = []
        if not cals:            # the main calendar is better than nothing, but say what's missing
            self.calendars_missed = ["every calendar except the main one (the calendar list didn't load)"]
            return [e for e in self._view("/me/calendarView", start, end, top) if keep(e)]

        def one(cal):
            for attempt in (0, 1):
                try:
                    return self._view(f"/me/calendars/{cal['id']}/calendarView", start, end, top)
                except GraphAuthError:
                    raise
                except Exception as e:
                    log.warning("calendar %r not read (try %d): %s", cal.get("name"), attempt + 1, e)
                    if not attempt:
                        time.sleep(1)
            return None

        with ThreadPoolExecutor(max_workers=min(self.MAX_PARALLEL, len(cals))) as pool:
            got = list(pool.map(one, cals))
        out = []
        for cal, evs in zip(cals, got):
            name = cal.get("name") or "(unnamed calendar)"
            if evs is None:
                self.calendars_missed.append(name)
                continue
            self.calendars_read.append(name)
            for e in filter(keep, evs):
                e["calendarName"], e["calendarCanEdit"] = name, cal.get("canEdit", True)
                out.append(e)
        # times come back in local time (Prefer header), so the ISO strings sort by time
        out.sort(key=lambda e: (((e.get("start") or {}).get("dateTime") or "")[:19], not e.get("isAllDay")))
        return out

    def create_event(self, title, start: dt.datetime, end: dt.datetime, location="", body="",
                     attendees: list[str] | None = None, all_day=False) -> dict:
        tz = local_tz_name()
        if all_day:     # Graph wants both ends at midnight, end exclusive
            first = dt.datetime.combine(start.date(), dt.time())
            last = dt.datetime.combine(end.date(), dt.time())
            start, end = first, max(last, first + dt.timedelta(days=1))
        ev = {"subject": title,
              "start": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz},
              "end": {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz},
              "isAllDay": bool(all_day)}
        if location:
            ev["location"] = {"displayName": location}
        if body:
            ev["body"] = {"contentType": "Text", "content": body}
        if attendees:
            ev["attendees"] = [{"emailAddress": {"address": a}, "type": "required"} for a in attendees]
        return self.req("POST", "/me/events", json=ev)

    def update_event(self, event_id, title=None, start: dt.datetime | None = None,
                     end: dt.datetime | None = None, location=None, body=None) -> dict:
        tz, ev = local_tz_name(), {}
        if title:
            ev["subject"] = title
        if start:
            ev["start"] = {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz}
        if end:
            ev["end"] = {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": tz}
        if location is not None:
            ev["location"] = {"displayName": location}
        if body is not None:
            ev["body"] = {"contentType": "Text", "content": body}
        return self.req("PATCH", f"/me/events/{event_id}", json=ev)

    def delete_event(self, event_id) -> None:
        # Graph sends attendees a cancellation when the organizer deletes a meeting.
        self.req("DELETE", f"/me/events/{event_id}")


# ------------------------------------------------------------- formatting
def _who(m):
    f = (m.get("from") or {}).get("emailAddress") or {}
    return f.get("name") or f.get("address") or "?"


def _when(s):
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo:
            d = d.astimezone().replace(tzinfo=None)
        return d.strftime("%b %-d %-I:%M%p").lower().replace(":00", "")
    except Exception:
        return s or ""


def fmt_messages(ms: list[dict]) -> str:
    if not ms:
        return "No messages."
    out = []
    for m in ms:
        flag = "" if m.get("isRead", True) else "[unread] "
        prev = " ".join((m.get("bodyPreview") or "").split())[:120]
        out.append(f"- {flag}{_who(m)}: {m.get('subject') or '(no subject)'} ({_when(m.get('receivedDateTime', ''))})"
                   f" id={m['id'][-12:]}\n  {prev}")
    return "\n".join(out)


def fmt_message(m: dict, max_chars=3000) -> str:
    to = ", ".join((r.get("emailAddress") or {}).get("address", "") for r in m.get("toRecipients") or [])
    body = (m.get("body") or {}).get("content") or ""
    if (m.get("body") or {}).get("contentType", "").lower() == "html":
        body = re.sub(r"<[^>]+>", " ", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if len(body) > max_chars:
        body = body[:max_chars] + "…"
    return (f"From: {_who(m)}\nTo: {to}\nDate: {_when(m.get('receivedDateTime', ''))}\n"
            f"Subject: {m.get('subject')}\n\n{body}")


def fmt_events(evs: list[dict]) -> list[dict]:
    """Normalize Graph events to the shared calendar shape."""
    out = []
    for e in evs:
        s, en = (e.get("start") or {}).get("dateTime"), (e.get("end") or {}).get("dateTime")
        parse = lambda x: dt.datetime.fromisoformat(x[:19]) if x else None
        out.append({"title": e.get("subject") or "(no title)", "start": parse(s), "end": parse(en),
                    "all_day": bool(e.get("isAllDay")),
                    "location": (e.get("location") or {}).get("displayName") or "",
                    "id": e.get("id", ""),
                    "calendar": e.get("calendarName") or "",
                    "read_only": e.get("calendarCanEdit") is False,
                    "attendees": [a for a in ((x.get("emailAddress") or {}).get("address", "")
                                              for x in e.get("attendees") or []) if a]})
    return out
