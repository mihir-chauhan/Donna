"""donna.capabilities: notes/reminders files, parsing of Brightspace / Graph /
Google / ICS / search fixtures, per-person routing. Network and browsers mocked."""

import asyncio
import datetime as dt
import json

import pytest

from donna import _cap_brightspace as bs
from donna import _cap_google as gc
from donna import _cap_msgraph as ms
from donna import _cap_notes as notes
from donna import _cap_web as web
from donna import capabilities as caps

NOW = dt.datetime(2026, 9, 28, 10, 0)   # a Monday


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DONNA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    yield


# ------------------------------------------------------------ time parsing
@pytest.mark.parametrize("text,expect", [
    ("2026-09-29 14:00", dt.datetime(2026, 9, 29, 14, 0)),
    ("2026-09-29T14:30", dt.datetime(2026, 9, 29, 14, 30)),
    ("2026-10-02", dt.datetime(2026, 10, 2, 9, 0)),
    ("tomorrow 9am", dt.datetime(2026, 9, 29, 9, 0)),
    ("tomorrow at 3:30pm", dt.datetime(2026, 9, 29, 15, 30)),
    ("tomorrow", dt.datetime(2026, 9, 29, 9, 0)),
    ("tonight", dt.datetime(2026, 9, 28, 19, 0)),
    ("in 2 hours", dt.datetime(2026, 9, 28, 12, 0)),
    ("in 30 minutes", dt.datetime(2026, 9, 28, 10, 30)),
    ("in an hour", dt.datetime(2026, 9, 28, 11, 0)),
    ("friday 3pm", dt.datetime(2026, 10, 2, 15, 0)),
    ("next monday", dt.datetime(2026, 10, 5, 9, 0)),
    ("5pm", dt.datetime(2026, 9, 28, 17, 0)),
    ("8am", dt.datetime(2026, 9, 29, 8, 0)),      # already past today -> tomorrow
    ("noon", dt.datetime(2026, 9, 28, 12, 0)),
])
def test_parse_when(text, expect):
    assert notes.parse_when(text, NOW) == expect


def test_parse_when_garbage():
    assert notes.parse_when("whenever you feel like it", NOW) is None


# ---------------------------------------------------------- reminders/notes
def test_reminders_file_roundtrip_and_due(tmp_path):
    r1 = notes.add_reminder("me", "Submit ENGR 270 lab", "2026-09-28 09:30", now=NOW)
    r2 = notes.add_reminder("me", "Call the registrar", "tomorrow 2pm", now=NOW)
    r3 = notes.add_reminder("me", "Buy printer paper")
    path = tmp_path / "ws" / "Sam" / "reminders.txt"
    text = path.read_text()
    assert "[ ] r1 | due 2026-09-28 09:30 | Submit ENGR 270 lab" in text
    assert "[ ] r3 | Buy printer paper" in text
    assert [r["id"] for r in notes.list_reminders("me")] == ["r1", "r2", "r3"]
    due = notes.due_reminders("me", NOW)
    assert [r["id"] for r in due] == ["r1"]
    assert notes.due_reminders("me", NOW) == []            # surfaced only once
    assert "[!] r1" in path.read_text()
    assert notes.complete_reminder("me", "registrar", now=NOW)["id"] == "r2"
    assert "[x] r2 | done 2026-09-28 10:00" in path.read_text()
    assert [r["id"] for r in notes.list_reminders("me")] == ["r1", "r3"]
    s = notes.snooze_reminder("me", "r1", "tomorrow 8am", now=NOW)
    assert s["due"] == dt.datetime(2026, 9, 29, 8, 0) and not s["surfaced"]
    assert [r["id"] for r in notes.due_reminders("me", dt.datetime(2026, 9, 29, 8, 1))] == ["r1"]
    # hand-edited lines survive
    path.write_text(path.read_text() + "\nrandom line the person typed\n[ ] r9 | Water plants\n")
    assert "r9" in [r["id"] for r in notes.list_reminders("me")]
    assert notes.add_reminder("me", "x")["id"] == "r10"
    assert notes.list_reminders("alex") == []            # per-person files


def test_bad_due_time_raises():
    with pytest.raises(ValueError):
        notes.add_reminder("me", "x", "someday maybe")


def test_notes_add_search(tmp_path):
    notes.add_note("alex", "Wifi password for the apartment is on the fridge #home", ["wifi"], now=NOW)
    notes.add_note("alex", "Idea: app that splits grocery bills", now=NOW)
    notes.add_reminder("alex", "Renew parking permit", "2026-10-01 09:00", now=NOW)
    assert (tmp_path / "ws" / "Alex" / "notes.txt").read_text().startswith("## n1 · 2026-09-28 10:00 · #wifi #home")
    hits = notes.search("alex", "what's the wifi password")
    assert hits[0]["type"] == "note" and "fridge" in hits[0]["body"]
    hits = notes.search("alex", "parking")
    assert hits[0]["type"] == "reminder"
    assert notes.search("alex", "groceries")[0]["id"] == "n2"     # stem/prefix match
    assert notes.search("me", "wifi") == []
    assert notes.delete_note("alex", "n2")
    assert [n["id"] for n in notes.list_notes("alex")] == ["n1"]


def test_capability_text_outputs():
    out = caps.call("me", "add_reminder", {"text": "Pay rent", "due": "2026-10-01 09:00"})
    assert out.startswith("Saved reminder r1: Pay rent (due")
    assert "r1: Pay rent" in caps.call("me", "list_reminders", {})
    assert caps.call("me", "complete_reminder", {"ref": "rent"}) == "Done: Pay rent"
    assert caps.call("me", "list_reminders", {}) == "No open reminders."
    assert caps.call("me", "add_note", {"text": "Locker 214 code 3-17-29", "tags": ["gym"]}).startswith("Saved note n1")
    assert "3-17-29" in caps.call("me", "search_notes", {"query": "locker code"})
    assert "Couldn't understand" in caps.call("me", "add_reminder", {"text": "x", "due": "blorp"})
    assert caps.reminder_files("me")[0].endswith("Sam/reminders.txt")


def test_due_reminders_api():
    notes.add_reminder("alex", "Standup", "2026-09-28 09:55", now=NOW)
    d = caps.due_reminders("alex", NOW)
    assert len(d) == 1 and d[0]["text"] == "Standup" and d[0]["due"] == dt.datetime(2026, 9, 28, 9, 55)


# ------------------------------------------------------------------- web
DDG_HTML = """
<div class="result results_links results_links_deep web-result ">
  <h2 class="result__title"><a rel="nofollow" class="result__a"
   href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.yelp.com%2Fsearch%3Ffind_desc%3Dlunch&amp;rut=abc">Best Lunch near Science Hall - Yelp</a></h2>
  <a class="result__snippet" href="#">Top 10 Best <b>Lunch</b> Near Springfield, Illinois</a>
</div>
<div class="result results_links results_links_deep web-result ">
  <h2 class="result__title"><a class="result__a" href="https://dining.example.edu/">University Dining</a></h2>
  <div class="result__snippet">Campus Cafe Science Hall &amp; more</div>
</div>"""


def test_parse_ddg():
    r = web.parse_ddg(DDG_HTML)
    assert r[0] == {"title": "Best Lunch near Science Hall - Yelp",
                    "url": "https://www.yelp.com/search?find_desc=lunch",
                    "snippet": "Top 10 Best Lunch Near Springfield, Illinois"}
    assert r[1]["url"] == "https://dining.example.edu/" and "Science Hall & more" in r[1]["snippet"]


def test_web_search_near_me_uses_saved_location(monkeypatch):
    seen = []
    monkeypatch.setattr(web, "search", lambda q, limit=6: seen.append(q) or "1. X - http://x")
    assert "No saved location" in caps.call("me", "web_search", {"query": "lunch near me"})
    caps.call("me", "set_location", {"location": "Science Hall, University"})
    out = caps.call("me", "web_search", {"query": "lunch near me"})
    assert seen == ["lunch near Science Hall, University"] and "1. X" in out
    caps.call("me", "web_search", {"query": "tacos", "near": "Oak Hill"})
    assert seen[-1] == "tacos near Oak Hill"


def test_html_to_text():
    title, text, links = web.html_to_text(
        "<html><title>Menu</title><script>x()</script><body><h1>Lunch</h1><p>Soup &amp; salad</p>"
        "<a href='/hours'>Hours today</a></body></html>", "https://cafe.example/")
    assert title == "Menu" and "Soup & salad" in text and "x()" not in text
    assert ("Hours today", "https://cafe.example/hours") in links


# ------------------------------------------------------------ brightspace
VERSIONS = [{"ProductCode": "lp", "LatestVersion": "1.49"}, {"ProductCode": "le", "LatestVersion": "1.82"}]
ENROLL = {"PagingInfo": {"Bookmark": "", "HasMoreItems": False}, "Items": [
    {"OrgUnit": {"Id": 101, "Type": {"Id": 3, "Code": "Course Offering"}, "Name": "ENGR 210 - Intro to Digital Design - Fall 2026", "Code": "ECE210-FA26"},
     "Access": {"IsActive": True, "StartDate": "2026-08-24T04:00:00.000Z", "EndDate": "2026-12-20T04:00:00.000Z", "CanAccess": True}},
    {"OrgUnit": {"Id": 102, "Type": {"Id": 3, "Code": "Course Offering"}, "Name": "MATH 221 Multivariate Calculus Fall 2026", "Code": "MA221"},
     "Access": {"IsActive": True, "StartDate": None, "EndDate": None, "CanAccess": True}},
    {"OrgUnit": {"Id": 90, "Type": {"Id": 3, "Code": "Course Offering"}, "Name": "CS 180 Spring 2025", "Code": "CS180"},
     "Access": {"IsActive": True, "EndDate": "2025-05-10T04:00:00.000Z", "CanAccess": True}},
    {"OrgUnit": {"Id": 5, "Type": {"Id": 2, "Code": "Organization"}, "Name": "State University", "Code": ""},
     "Access": {"IsActive": True}},
]}
EVENTS = {"Objects": [
    {"CalendarEventId": 1, "OrgUnitId": 102, "Title": "HW 5 - Due", "StartDateTime": "2026-09-30T03:59:00.000Z",
     "EndDateTime": "2026-09-30T03:59:00.000Z", "IsAllDayEvent": False,
     "AssociatedEntity": {"AssociatedEntityType": "D2L.LE.Dropbox.Dropbox", "AssociatedEntityId": 7}},
    {"CalendarEventId": 2, "OrgUnitId": 101, "Title": "Quiz 3", "StartDateTime": "2026-09-29T14:00:00.000Z",
     "EndDateTime": "2026-09-29T15:00:00.000Z", "IsAllDayEvent": False,
     "AssociatedEntity": {"AssociatedEntityType": "D2L.LE.Quizzing.Quiz"}},
], "Next": None}
NEWS = [{"Id": 1, "Title": "Exam 1 room change", "Body": {"Text": "Exam 1 is now in  Room 129.", "Html": ""},
         "StartDate": "2026-09-26T15:00:00.000Z", "IsHidden": False},
        {"Id": 2, "Title": "Hidden", "Body": {"Text": "x"}, "StartDate": "2026-09-27T15:00:00.000Z", "IsHidden": True},
        {"Id": 3, "Title": "Welcome", "Body": {"Html": "<p>Hello <b>class</b></p>"}, "StartDate": "2026-08-24T15:00:00.000Z"}]
GRADES = [{"GradeObjectName": "Lab 1", "DisplayedGradeString": "9 / 10", "GradeObjectTypeName": "Numeric"},
          {"GradeObjectName": "Quiz 1", "PointsNumerator": 18, "PointsDenominator": 20, "DisplayedGradeString": ""},
          {"GradeObjectName": "Participation", "DisplayedGradeString": ""}]
FINAL = {"PointsNumerator": 87.5, "PointsDenominator": 100, "DisplayedGradeString": ""}


def fake_fetcher(calls):
    def f(paths):
        calls.append(list(paths))
        out = {}
        for p in paths:
            if p.endswith("/versions/"):
                b = VERSIONS
            elif "myenrollments" in p:
                b = ENROLL
            elif "myEvents" in p:
                b = EVENTS
            elif p.endswith("/news/"):
                b = NEWS if "/101/" in p else []
            elif "myGradeValues" in p:
                b = GRADES if "/101/" in p else []
            elif "myGradeValue" in p:
                b = FINAL if "/101/" in p else None
            else:
                b = None
            out[p] = {"status": 200 if b is not None else 404, "body": b}
        return out
    return f


def test_brightspace_parsing_and_flow():
    calls = []
    b = bs.Brightspace("me", fetcher=fake_fetcher(calls))
    assert b.versions() == ("1.49", "1.82")
    cs = b.courses()
    assert [c["id"] for c in cs] == [101, 102]
    assert bs.short_course(cs[0]["name"]) == "ENGR 210"
    up = b.upcoming(7, now=dt.datetime(2026, 9, 28, 10, 0))
    assert [u["title"] for u in up] == ["Quiz 3", "HW 5 - Due"]
    assert up[1]["course"] == "MATH 221" and up[0]["kind"] == "Quiz"
    txt = bs.fmt_upcoming(up, now=dt.datetime(2026, 9, 28, 10, 0))
    assert "ENGR 210: Quiz 3 - due tomorrow" in txt and "MATH 221: HW 5 - Due - due" in txt
    ann = b.announcements()
    assert [a["title"] for a in ann] == ["Exam 1 room change", "Welcome"]
    assert ann[0]["text"] == "Exam 1 is now in Room 129." and ann[1]["text"] == "Hello class"
    g = b.grades("engr 210")
    assert g == [{"course": "ENGR 210", "final": "87.5%",
                  "items": [{"name": "Lab 1", "grade": "9 / 10", "type": "Numeric"},
                            {"name": "Quiz 1", "grade": "18/20", "type": ""}]}]
    assert "ENGR 210: final 87.5% | Lab 1 9 / 10; Quiz 1 18/20" == bs.fmt_grades(g)
    n = len(calls)
    b.courses()                       # cached: no new browser trip
    assert len(calls) == n


def test_brightspace_dropbox_fallback():
    def f(paths):
        out = {}
        for p in paths:
            if p.endswith("/versions/"):
                out[p] = {"status": 200, "body": VERSIONS}
            elif "myenrollments" in p:
                out[p] = {"status": 200, "body": ENROLL}
            elif "myEvents" in p:
                out[p] = {"status": 404, "body": None}
            elif "/101/dropbox" in p:
                out[p] = {"status": 200, "body": [{"Id": 1, "Name": "Lab 4 report", "DueDate": "2026-09-30T04:00:00.000Z"},
                                                  {"Id": 2, "Name": "Old lab", "DueDate": "2026-09-01T04:00:00.000Z"}]}
            else:
                out[p] = {"status": 200, "body": []}
        return out
    up = bs.Brightspace("me", fetcher=f).upcoming(7, now=dt.datetime(2026, 9, 28, 10, 0))
    assert [(u["course"], u["title"]) for u in up] == [("ENGR 210", "Lab 4 report")]


def test_brightspace_needs_login_message():
    out = caps.call("alex", "brightspace_upcoming", {})
    assert "python -m donna login brightspace --person alex" in out


def test_brightspace_401_is_login():
    def f(paths):
        return {p: {"status": 403, "body": None} for p in paths}
    b = bs.Brightspace("me", fetcher=f)
    with pytest.raises(bs.NeedsLogin):
        b.courses()


# --------------------------------------------------------- Microsoft Graph
class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code, self._b = status, body
        self.content = b"x" if body is not None else b""
        self.text = json.dumps(body)

    def json(self):
        return self._b


class FakeHTTP:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        for (m, frag), resp in self.routes.items():
            if m == method and frag in url:
                return resp(kw) if callable(resp) else resp
        return FakeResp(404, {"error": {"message": "nope"}})

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


MSGS = {"value": [
    {"id": "AAMkAD" + "x" * 60 + "111111111111", "subject": "Lab 4 regrade", "isRead": False,
     "from": {"emailAddress": {"name": "Prof. Kim", "address": "kim@example.edu"}},
     "receivedDateTime": "2026-09-28T13:05:00Z", "bodyPreview": "Hi Alex,\r\nI looked at your lab and..."},
    {"id": "AAMkAD" + "y" * 60 + "222222222222", "subject": "Club meeting", "isRead": True,
     "from": {"emailAddress": {"name": "", "address": "club@example.edu"}},
     "receivedDateTime": "2026-09-27T20:00:00Z", "bodyPreview": "Thursday 7pm"}]}


def test_graph_mail_and_calendar(monkeypatch):
    http = FakeHTTP({
        ("GET", "/me/mailFolders/inbox/messages"): FakeResp(200, MSGS),
        ("GET", "/me/messages/AAMk"): FakeResp(200, {"id": "x", "subject": "Lab 4 regrade",
                                                    "from": MSGS["value"][0]["from"],
                                                    "toRecipients": [{"emailAddress": {"address": "alex@example.edu"}}],
                                                    "receivedDateTime": "2026-09-28T13:05:00Z",
                                                    "body": {"contentType": "text", "content": "Full body here"}}),
        ("POST", "/me/messages"): FakeResp(201, {"id": "DRAFT" + "z" * 40 + "abcdefabcdef", "subject": "Re: Lab"}),
        ("GET", "/me/calendarView"): FakeResp(200, {"value": [
            {"subject": "ENGR 270 lecture", "start": {"dateTime": "2026-09-28T09:30:00.0000000"},
             "end": {"dateTime": "2026-09-28T10:20:00.0000000"}, "isAllDay": False,
             "location": {"displayName": "Hall 1055"}},
            {"subject": "Career fair", "start": {"dateTime": "2026-09-28T00:00:00.0000000"},
             "end": {"dateTime": "2026-09-29T00:00:00.0000000"}, "isAllDay": True, "location": {}}]}),
        ("POST", "/me/events"): lambda kw: FakeResp(201, {"id": "ev1", "webLink": "https://outlook/ev1", **kw["json"]}),
    })
    real = ms.Graph
    monkeypatch.setattr(ms, "Graph", lambda pid, http_=None, token=None: real(pid, http=http, token="tok"))
    monkeypatch.setattr(ms, "has_token", lambda pid: True)

    out = caps.call("alex", "email_list", {"unread_only": True})
    assert "[unread] Prof. Kim: Lab 4 regrade" in out and "id=111111111111" in out
    assert "club@example.edu: Club meeting" in out
    m, url, kw = http.calls[-1]
    assert kw["params"]["$filter"] == "isRead eq false"
    assert kw["headers"]["Authorization"] == "Bearer tok"
    read = caps.call("alex", "email_read", {"id": "111111111111"})
    assert "Full body here" in read and "To: alex@example.edu" in read
    assert http.calls[-1][1].endswith("AAMkAD" + "x" * 60 + "111111111111")   # short id -> full id
    d = caps.call("alex", "email_draft", {"to": ["kim@example.edu"], "subject": "Re: Lab", "body": "Thanks!"})
    assert "Draft saved" in d and "not sent" in d and "draft_id=abcdefabcdef" in d
    body = http.calls[-1][2]["json"]
    assert body["toRecipients"] == [{"emailAddress": {"address": "kim@example.edu"}}]
    assert not any("/send" in c[1] for c in http.calls)

    cal = caps.call("alex", "calendar_events", {"day": "2026-09-28"})
    assert cal.startswith("Outlook calendar")
    assert "- 9:30am-10:20am ENGR 270 lecture @ Hall 1055" in cal and "- all day Career fair" in cal
    ev = caps.call("alex", "create_event", {"title": "Study group", "start": "2026-09-30 18:00",
                                             "duration_minutes": 90, "location": "HAAS 111"})
    assert ev.startswith("Added 'Study group' Wed Sep 30 6pm-7:30pm @ HAAS 111")
    sent = http.calls[-1][2]["json"]
    assert sent["start"]["dateTime"] == "2026-09-30T18:00:00" and "attendees" not in sent


def test_graph_refresh_token(monkeypatch, tmp_path):
    p = ms.token_path("alex")
    with open(p, "w") as f:
        json.dump({"access_token": "old", "refresh_token": "r1", "expires_at": 0,
                   "client_id": "cid", "tenant": "organizations"}, f)
    http = FakeHTTP({("POST", "/oauth2/v2.0/token"): FakeResp(200, {"access_token": "new", "expires_in": 3600})})
    assert ms.access_token("alex", http=http) == "new"
    saved = json.load(open(p))
    assert saved["refresh_token"] == "r1" and saved["access_token"] == "new"
    assert http.calls[0][2]["data"]["grant_type"] == "refresh_token"


def test_graph_device_login(monkeypatch):
    monkeypatch.setattr(ms.time, "sleep", lambda s: None)
    seq = iter([FakeResp(200, {"error": "authorization_pending"}),
                FakeResp(200, {"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": "Mail.ReadWrite"})])
    http = FakeHTTP({("POST", "/devicecode"): FakeResp(200, {"device_code": "dc", "user_code": "ABCD",
                                                             "verification_uri": "https://microsoft.com/devicelogin",
                                                             "interval": 1, "expires_in": 60,
                                                             "message": "Enter ABCD"}),
                     ("POST", "/token"): lambda kw: next(seq)})
    printed = []
    t = ms.device_login("alex", printer=printed.append, http=http)
    assert t["access_token"] == "at" and printed == ["Enter ABCD"]
    assert ms.has_token("alex")


def test_outlook_not_connected_message():
    out = caps.call("alex", "email_list", {})
    assert "python -m donna login outlook --person alex" in out
    assert "python -m donna login outlook --person alex" in caps.call("alex", "calendar_events", {})


# ------------------------------------------------------------------ Google
def test_google_calendar_routing(monkeypatch):
    http = FakeHTTP({
        ("GET", "/calendars/primary/events"): FakeResp(200, {"items": [
            {"summary": "Gym", "start": {"dateTime": "2026-09-28T07:00:00-04:00"},
             "end": {"dateTime": "2026-09-28T08:00:00-04:00"}, "location": "Rec Center"},
            {"summary": "Mom's birthday", "start": {"date": "2026-09-28"}, "end": {"date": "2026-09-29"}}]}),
        ("POST", "/calendars/primary/events"): lambda kw: FakeResp(200, {"id": "g1", "htmlLink": "https://cal/g1",
                                                                         **kw["json"]}),
    })
    real = gc.GoogleCalendar
    monkeypatch.setattr(gc, "GoogleCalendar", lambda pid: real(pid, http=http, token="gt"))
    monkeypatch.setattr(gc, "has_token", lambda pid: True)
    out = caps.call("me", "calendar_events", {"day": "2026-09-28"})
    assert out.startswith("Google Calendar")
    assert "Rec Center" in out and "all day Mom's birthday" in out
    params = http.calls[0][2]["params"]
    assert params["singleEvents"] == "true" and params["orderBy"] == "startTime"
    ev = caps.call("me", "create_event", {"title": "Dinner", "start": "2026-09-29 19:00"})
    assert ev.startswith("Added 'Dinner' Tue Sep 29 7pm-8pm")
    method, url, kw = http.calls[-1]
    assert kw["params"]["sendUpdates"] == "none" and "attendees" not in kw["json"]
    caps.call("me", "create_event", {"title": "Sync", "start": "2026-09-29 19:00", "attendees": ["a@b.com"]})
    assert http.calls[-1][2]["params"]["sendUpdates"] == "all"
    assert caps.calendar_backend("me") == "google" and caps.calendar_backend("alex") == "outlook"


def test_google_not_connected_message():
    out = caps.call("me", "calendar_events", {})
    assert "google" in out.lower() and "--person me" in out


ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:1
DTSTART:20260928T140000Z
DTEND:20260928T150000Z
SUMMARY:Coffee with Alex
LOCATION:Corner Cafe\\, Main St
END:VEVENT
BEGIN:VEVENT
UID:2
DTSTART;TZID=America/New_York:20260901T093000
DTEND;TZID=America/New_York:20260901T102000
RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;UNTIL=20261211T235959Z
EXDATE;TZID=America/New_York:20260930T093000
SUMMARY:ENGR 270
END:VEVENT
BEGIN:VEVENT
UID:3
DTSTART;VALUE=DATE:20260929
DTEND;VALUE=DATE:20260930
SUMMARY:Career fair
END:VEVENT
BEGIN:VEVENT
UID:4
DTSTART:20260101T100000Z
SUMMARY:Old
STATUS:CANCELLED
END:VEVENT
END:VCALENDAR
"""


def test_parse_ics():
    start = dt.datetime(2026, 9, 28)
    evs = gc.parse_ics(ICS, start, start + dt.timedelta(days=3))
    titles = [(e["title"], e["start"].strftime("%a %H:%M")) for e in evs]
    assert ("ENGR 270", "Mon 09:30") in [(t, s) for t, s in titles]
    assert not any(t == "ENGR 270" and s.startswith("Wed") for t, s in titles)   # EXDATE
    assert any(t == "Career fair" for t, _ in titles)
    assert any(t == "Coffee with Alex" for t, _ in titles)
    loc = next(e for e in evs if e["title"] == "Coffee with Alex")["location"]
    assert loc == "Corner Cafe, Main St"
    week = gc.parse_ics(ICS, start, start + dt.timedelta(days=7))
    assert sum(1 for e in week if e["title"] == "ENGR 270") == 2      # Mon + Fri (Wed excluded)


# ------------------------------------------------------------ SDK wiring
def test_tools_build_and_gate():
    ts = caps.tools("me")
    names = {t.name for t in ts}
    assert {"web_search", "calendar_events", "add_reminder", "email_draft", "send_email_draft",
            "brightspace_upcoming", "search_notes", "connections"} <= names
    assert caps.tool_names()[0].startswith("mcp__donna__")
    # approve callback gates sending
    asked = []

    async def approve(pid, kind, summary):
        asked.append((pid, kind))
        return False
    t = {x.name: x for x in caps.tools("me", approve=approve)}
    r = asyncio.run(t["send_email_draft"].handler({"draft_id": "abc"}))
    assert "Not approved" in r["content"][0]["text"] and asked == [("me", "send")]
    r = asyncio.run(t["add_reminder"].handler({"text": "stretch"}))
    assert r["content"][0]["text"].startswith("Saved reminder")
    srv = caps.server("alex")
    assert srv["type"] == "sdk" and srv["name"] == "donna"


def test_connections_status():
    out = caps.call("me", "connections", {})
    assert "Outlook mail: not connected" in out and "Calendar (Google)" in out and "Brightspace" in out
    assert "Calendar (Outlook)" in caps.call("alex", "connections", {})


# ------------------------------------------------------ delete / update events
DAY_EVS = {"value": [
    {"id": "evDate", "subject": "Date night", "start": {"dateTime": "2026-10-02T19:00:00.0000000"},
     "end": {"dateTime": "2026-10-02T21:00:00.0000000"}, "isAllDay": False, "location": {}},
    {"id": "evMtg", "subject": "Lab sync", "start": {"dateTime": "2026-10-02T10:00:00.0000000"},
     "end": {"dateTime": "2026-10-02T11:00:00.0000000"}, "isAllDay": False, "location": {},
     "attendees": [{"emailAddress": {"address": "kim@example.edu"}}]},
    {"id": "evG1", "subject": "Gym", "start": {"dateTime": "2026-10-02T07:00:00.0000000"},
     "end": {"dateTime": "2026-10-02T08:00:00.0000000"}, "isAllDay": False, "location": {}},
    {"id": "evG2", "subject": "Gym", "start": {"dateTime": "2026-10-02T18:00:00.0000000"},
     "end": {"dateTime": "2026-10-02T19:00:00.0000000"}, "isAllDay": False, "location": {}}]}


def _graph(monkeypatch, routes):
    http = FakeHTTP({("GET", "/me/calendarView"): FakeResp(200, DAY_EVS), **routes})
    real = ms.Graph
    monkeypatch.setattr(ms, "Graph", lambda pid, http_=None, token=None: real(pid, http=http, token="tok"))
    monkeypatch.setattr(ms, "has_token", lambda pid: True)
    return http


def test_outlook_delete_event(monkeypatch):
    http = _graph(monkeypatch, {("DELETE", "/me/events/"): FakeResp(204, None)})
    out = caps.call("alex", "delete_event", {"title": "date night", "day": "2026-10-02"})
    assert out == "Deleted 'Date night' Fri Oct 2 7pm-9pm."
    assert http.calls[-1][0] == "DELETE" and http.calls[-1][1].endswith("/me/events/evDate")


def test_outlook_delete_event_ambiguous_missing_and_start_time(monkeypatch):
    http = _graph(monkeypatch, {("DELETE", "/me/events/"): FakeResp(204, None)})
    out = caps.call("alex", "delete_event", {"title": "gym", "day": "2026-10-02"})
    assert "2 events match" in out and "7am-8am Gym" in out and "6pm-7pm Gym" in out
    assert not any(c[0] == "DELETE" for c in http.calls)
    out = caps.call("alex", "delete_event", {"title": "gym", "day": "2026-10-02", "start_time": "6pm"})
    assert out.startswith("Deleted 'Gym' Fri Oct 2 6pm-7pm") and http.calls[-1][1].endswith("/evG2")
    out = caps.call("alex", "delete_event", {"title": "dentist", "day": "2026-10-02"})
    assert out.startswith("No event matching 'dentist' on Fri Oct 2") and "Date night" in out


def test_delete_shared_event_needs_ok(monkeypatch):
    http = _graph(monkeypatch, {("DELETE", "/me/events/"): FakeResp(204, None)})
    out = caps.call("alex", "delete_event", {"title": "lab sync", "day": "2026-10-02"})
    assert out.startswith("Not deleted") and "kim@example.edu" in out
    assert not any(c[0] == "DELETE" for c in http.calls)
    assert not caps.needs_approval("delete_event", {"title": "x"})
    assert caps.needs_approval("delete_event", {"title": "x", "notify_attendees": True})
    assert caps.needs_approval("update_event", {"title": "x", "notify_attendees": True})
    out = caps.call("alex", "delete_event", {"title": "lab sync", "day": "2026-10-02", "notify_attendees": True})
    assert "cancellation sent to kim@example.edu" in out and http.calls[-1][1].endswith("/evMtg")


def test_outlook_update_event(monkeypatch):
    http = _graph(monkeypatch, {("PATCH", "/me/events/"): lambda kw: FakeResp(200, {"id": "evDate", **kw["json"]})})
    out = caps.call("alex", "update_event", {"title": "Date night", "day": "2026-10-02",
                                              "new_start": "2026-10-03 20:00", "location": "Riverside Cinema"})
    assert out == ("Updated 'Date night' Fri Oct 2 7pm-9pm -> 'Date night' Sat Oct 3 8pm-10pm "
                   "@ Riverside Cinema.")
    m, url, kw = http.calls[-1]
    assert m == "PATCH" and url.endswith("/me/events/evDate")
    assert kw["json"]["start"]["dateTime"] == "2026-10-03T20:00:00"
    assert kw["json"]["end"]["dateTime"] == "2026-10-03T22:00:00"          # kept the 2h length
    assert kw["json"]["location"] == {"displayName": "Riverside Cinema"} and "subject" not in kw["json"]
    out = caps.call("alex", "update_event", {"title": "Date night", "day": "2026-10-02", "new_title": "Movie night"})
    assert out.startswith("Updated 'Date night' Fri Oct 2 7pm-9pm -> 'Movie night' Fri Oct 2 7pm-9pm")
    assert http.calls[-1][2]["json"] == {"subject": "Movie night"}
    assert "Nothing to change" in caps.call("alex", "update_event", {"title": "Date night", "day": "2026-10-02"})


# --------------------------------- Outlook: every calendar, merged by time
def _ev(id_, subject, start, end, all_day=False, loc="", **kw):
    return {"id": id_, "subject": subject, "start": {"dateTime": start + ":00.0000000"},
            "end": {"dateTime": end + ":00.0000000"}, "isAllDay": all_day,
            "location": {"displayName": loc} if loc else {}, **kw}


CALS = {"value": [      # Graph's own order: the main calendar isn't first
    {"id": "CLS", "name": "Spring 2025", "isDefaultCalendar": False, "canEdit": False},
    {"id": "MAIN", "name": "Calendar", "isDefaultCalendar": True, "canEdit": True},
    {"id": "HOL", "name": "United States holidays", "isDefaultCalendar": False, "canEdit": False},
    {"id": "IRON", "name": "Training Plan", "isDefaultCalendar": False, "canEdit": True}]}
SWIM = _ev("i1", "Swim: 0.6 mi endurance", "2026-10-02T06:45", "2026-10-02T08:00")
WEIGHTS = _ev("i2", "Weights B: chest + triceps", "2026-10-02T18:00", "2026-10-02T19:15")


def _cal_evs():
    return {
        "MAIN": [_ev("m0", "Due: yesterday's HW", "2026-10-01T00:00", "2026-10-02T00:00", True),
                 _ev("m1", "Due: MATH 450 HW4", "2026-10-02T00:00", "2026-10-03T00:00", True),
                 _ev("m2", "Grant training", "2026-10-02T10:00", "2026-10-02T11:00", loc="ROOM121"),
                 _ev("m3", "Dropped sync", "2026-10-02T12:00", "2026-10-02T13:00", isCancelled=True)],
        "CLS": [_ev("c1", "CS 370", "2026-10-02T09:30", "2026-10-02T10:20", loc="BLDG 108")],
        "HOL": [],
        "IRON": [dict(SWIM), dict(WEIGHTS)]}


def _all_cals(monkeypatch, routes=None):
    """Fake Graph with four calendars; `routes` override (they are matched first)."""
    r = dict(routes or {})
    for cid, evs in _cal_evs().items():
        r.setdefault(("GET", f"/me/calendars/{cid}/calendarView"), FakeResp(200, {"value": evs}))
    r[("GET", "/me/calendars")] = FakeResp(200, CALS)      # last: it is a prefix of the views above
    http = FakeHTTP(r)
    real = ms.Graph
    monkeypatch.setattr(ms, "Graph", lambda pid, http_=None, token=None: real(pid, http=http, token="tok"))
    monkeypatch.setattr(ms, "has_token", lambda pid: True)
    monkeypatch.setattr(ms.time, "sleep", lambda s: None)
    return http


def _views(http, cid):
    return [c for c in http.calls if f"/me/calendars/{cid}/calendarView" in c[1]]


def test_outlook_reads_every_calendar_merged_and_labeled(monkeypatch):
    http = _all_cals(monkeypatch)
    out = caps.call("alex", "calendar_events", {"day": "2026-10-02"})
    assert out == (
        "Outlook calendars (Calendar, Spring 2025, United States holidays, Training Plan), Fri Oct 2:\n"
        "Fri Oct 2:\n"
        "- all day Due: MATH 450 HW4 [Calendar]\n"
        "- 6:45am-8am Swim: 0.6 mi endurance [Training Plan]\n"
        "- 9:30am-10:20am CS 370 @ BLDG 108 [Spring 2025]\n"
        "- 10am-11am Grant training @ ROOM121 [Calendar]\n"
        "- 6pm-7:15pm Weights B: chest + triceps [Training Plan]")
    # one view per calendar, never the main-calendar-only /me/calendarView
    assert all(len(_views(http, cid)) == 1 for cid in ("MAIN", "CLS", "HOL", "IRON"))
    assert not any(c[1].endswith("/me/calendarView") for c in http.calls)
    p = _views(http, "IRON")[0][2]["params"]
    assert p["startDateTime"].startswith("2026-10-02T00:00:00") and p["endDateTime"].startswith("2026-10-03T00:00:00")


def test_outlook_calendar_that_fails_is_named_not_dropped(monkeypatch):
    http = _all_cals(monkeypatch, {("GET", "/me/calendars/IRON/calendarView"):
                                   FakeResp(503, {"error": {"message": "busy"}})})
    out = caps.call("alex", "calendar_events", {"day": "2026-10-02"})
    assert out.startswith("Outlook calendars (Calendar, Spring 2025, United States holidays), Fri Oct 2:")
    assert "CS 370" in out and "Grant training" in out and "Swim" not in out
    assert "NOT READ" in out and "Training Plan. Events on those calendars are missing" in out
    assert len(_views(http, "IRON")) == 2                    # tried twice before giving up
    out = caps.call("alex", "delete_event", {"title": "swim", "day": "2026-10-02"})
    assert out.startswith("No event matching 'swim'") and "NOT READ" in out


def test_outlook_calendar_retry_recovers(monkeypatch):
    seq = iter([FakeResp(429, {"error": {"message": "MailboxConcurrency"}}),
                FakeResp(200, {"value": [dict(SWIM), dict(WEIGHTS)]})])
    _all_cals(monkeypatch, {("GET", "/me/calendars/IRON/calendarView"): lambda kw: next(seq)})
    out = caps.call("alex", "calendar_events", {"day": "2026-10-02"})
    assert "6:45am-8am Swim" in out and "6pm-7:15pm Weights B" in out and "NOT READ" not in out


def test_outlook_calendar_list_failure_falls_back_to_main_and_says_so(monkeypatch):
    http = _graph(monkeypatch, {})                           # no /me/calendars route: 404
    out = caps.call("alex", "calendar_events", {"day": "2026-10-02"})
    assert out.startswith("Outlook calendar, Fri Oct 2:") and "- 7pm-9pm Date night" in out
    assert "NOT READ" in out and "every calendar except the main one" in out
    assert http.calls[-1][1].endswith("/me/calendarView")


def test_outlook_calendar_view_follows_next_link(monkeypatch):
    nxt = ms.GRAPH + "/me/calendars/IRON/calendarView?$skip=1"
    page = lambda kw: (FakeResp(200, {"value": [dict(SWIM)], "@odata.nextLink": nxt}) if kw.get("params")
                       else FakeResp(200, {"value": [dict(WEIGHTS)]}))
    http = _all_cals(monkeypatch, {("GET", "/me/calendars/IRON/calendarView"): page})
    out = caps.call("alex", "calendar_events", {"day": "2026-10-02"})
    assert "6:45am-8am Swim" in out and "6pm-7:15pm Weights B" in out
    assert [c[1] for c in _views(http, "IRON")][-1] == nxt


def test_outlook_calendar_paging_is_bounded_and_keeps_mail_read(monkeypatch):
    nxt = ms.GRAPH + "/me/calendars/IRON/calendarView?$skip=1"
    http = _all_cals(monkeypatch, {("GET", "/me/calendars/IRON/calendarView"):
                                   FakeResp(200, {"value": [], "@odata.nextLink": nxt})})   # never ends
    g = ms.Graph("alex")
    g.events(dt.datetime(2026, 10, 2), dt.datetime(2026, 10, 3))
    assert len(_views(http, "IRON")) == g.MAX_PAGES == 20
    assert g.calendars_read[0] == "Calendar" and g.calendars_missed == []
    assert callable(g.read)                                 # the mail method isn't shadowed


def test_outlook_signed_out_on_one_calendar_is_a_sign_in_problem(monkeypatch):
    _all_cals(monkeypatch, {("GET", "/me/calendars/IRON/calendarView"): FakeResp(401, {})})
    out = caps.call("alex", "calendar_events", {"day": "2026-10-02"})
    assert "token rejected" in out and "CS 370" not in out


def test_outlook_edits_reach_other_calendars_but_not_read_only_ones(monkeypatch):
    http = _all_cals(monkeypatch, {("DELETE", "/me/events/"): FakeResp(204, None)})
    out = caps.call("alex", "delete_event", {"title": "CS 370", "day": "2026-10-02"})
    assert out.startswith("Not deleted: 'CS 370' Fri Oct 2 9:30am-10:20am is on the read-only 'Spring 2025'")
    out = caps.call("alex", "update_event", {"title": "CS 370", "day": "2026-10-02", "new_title": "x"})
    assert out.startswith("Not changed") and not any(c[0] in ("DELETE", "PATCH") for c in http.calls)
    out = caps.call("alex", "delete_event", {"title": "swim", "day": "2026-10-02"})
    assert out == "Deleted 'Swim: 0.6 mi endurance' Fri Oct 2 6:45am-8am."
    assert http.calls[-1][0] == "DELETE" and http.calls[-1][1].endswith("/me/events/i1")


def test_google_delete_and_update(monkeypatch):
    http = FakeHTTP({
        ("GET", "/calendars/primary/events"): FakeResp(200, {"items": [
            {"id": "g9", "summary": "Dinner", "start": {"dateTime": "2026-10-02T19:00:00-04:00"},
             "end": {"dateTime": "2026-10-02T20:00:00-04:00"}}]}),
        ("DELETE", "/calendars/primary/events/g9"): FakeResp(204, None),
        ("PATCH", "/calendars/primary/events/g9"): lambda kw: FakeResp(200, {"id": "g9", **kw["json"]}),
    })
    real = gc.GoogleCalendar
    monkeypatch.setattr(gc, "GoogleCalendar", lambda pid: real(pid, http=http, token="gt"))
    monkeypatch.setattr(gc, "has_token", lambda pid: True)
    out = caps.call("me", "update_event", {"title": "dinner", "day": "2026-10-02", "duration_minutes": 90})
    assert out.startswith("Updated 'Dinner' Fri Oct 2 7pm-8pm -> 'Dinner' Fri Oct 2 7pm-8:30pm")
    assert http.calls[-1][0] == "PATCH" and http.calls[-1][2]["params"]["sendUpdates"] == "none"
    out = caps.call("me", "delete_event", {"title": "dinner", "day": "2026-10-02"})
    assert out == "Deleted 'Dinner' Fri Oct 2 7pm-8pm." and http.calls[-1][0] == "DELETE"


def test_update_event_day_only_keeps_time(monkeypatch):
    http = _graph(monkeypatch, {("PATCH", "/me/events/"): lambda kw: FakeResp(200, {"id": "evDate", **kw["json"]})})
    out = caps.call("alex", "update_event", {"title": "Date night", "day": "2026-10-02", "new_start": "2026-10-03"})
    assert "-> 'Date night' Sat Oct 3 7pm-9pm" in out
    assert http.calls[-1][2]["json"]["start"]["dateTime"] == "2026-10-03T19:00:00"
