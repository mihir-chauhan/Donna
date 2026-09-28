"""The review page, end to end over real HTTP on an ephemeral loopback port."""
import http.client
import re
import time
from urllib.parse import urlencode

import pytest

from ajap import tailscale, webreview
from ajap.config import AppConfig
from ajap.db import Store

PASSWORD = "correct horse battery"
LISTING = {"id": "L1", "source": "test", "company": "Acme <Robotics>",
           "title": "Robotics Intern", "url": "https://jobs.example.com/1",
           "location": "Boston, MA"}
ANSWERS = [
    {"label": "Email", "value": "ada@example.com", "source": "profile",
     "flagged": False, "required": True},
    {"label": "Why robots?", "value": "I built one.", "source": "model",
     "flagged": True, "required": True},
    {"label": "Cover letter", "value": "Dear Hiring Team,\n\nOld letter.",
     "source": "cover_letter", "flagged": False, "required": False},
    {"label": "Pronouns", "value": "<b>she</b>", "source": "closest",
     "flagged": True, "required": False},
]


@pytest.fixture(autouse=True)
def no_tailscale(monkeypatch):
    monkeypatch.setattr(tailscale, "status",
                        lambda refresh=False: {"ip": None, "dns_name": None})


@pytest.fixture
def db_path(tmp_path):
    path = str(tmp_path / "review.db")
    store = Store(db_path=path)
    store.upsert_listing(LISTING, "awaiting_approval")
    store.save_application("L1", cover_letter="Dear Hiring Team,\n\nOld letter.",
                           review_state="pending")
    store.set_answers("L1", ANSWERS)
    store.add_review_item("L1", "Solve the CAPTCHA", kind="captcha")
    store.add_review_item("L1", "Years of ROS experience?", kind="question")
    store.close()
    return path


@pytest.fixture
def review_cfg():
    return AppConfig(review_password_hash=webreview.hash_password(PASSWORD))


@pytest.fixture
def server(review_cfg, db_path):
    srv = webreview.ReviewServer(review_cfg,
                                 store_factory=lambda: Store(db_path=db_path),
                                 port=0, bind_tailscale=False).start()
    yield srv
    srv.stop()


def read(db_path, fn):
    store = Store(db_path=db_path)
    try:
        return fn(store)
    finally:
        store.close()


def token(db_path) -> str:
    return read(db_path, lambda s: s.application("L1")["review_token"])


class Client:
    """A tiny cookie-keeping HTTP client, like a browser minus JavaScript."""

    def __init__(self, server):
        self.port = server.port
        self.cookie = ""

    def request(self, method, path, form=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        sent = {"Host": f"127.0.0.1:{self.port}"}
        if self.cookie:
            sent["Cookie"] = self.cookie
        body = None
        if form is not None:
            body = urlencode(form, doseq=True)
            sent["Content-Type"] = "application/x-www-form-urlencoded"
            sent["Origin"] = f"http://127.0.0.1:{self.port}"
        sent.update(headers or {})
        sent = {k: v for k, v in sent.items() if v is not None}
        conn.request(method, path, body=body, headers=sent)
        response = conn.getresponse()
        text = response.read().decode()
        set_cookie = response.getheader("Set-Cookie")
        if set_cookie:
            self.cookie = set_cookie.split(";", 1)[0]
        response.text = text
        conn.close()
        return response

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, form, **kw):
        return self.request("POST", path, form=form, **kw)

    def login(self, password=PASSWORD, next_path="/"):
        return self.post("/login", {"password": password, "next": next_path})

    def csrf(self, path="/"):
        page = self.get(path).text
        return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def app_form(client, db_path, **fields):
    page = client.get(f"/app/{token(db_path)}").text
    form = {"csrf": re.search(r'name="csrf" value="([^"]+)"', page).group(1),
            "sig": re.search(r'name="sig" value="([^"]+)"', page).group(1)}
    for match in re.finditer(r'name="(a\d+)" value="([^"]*)"', page):
        form[match.group(1)] = match.group(2).replace("&lt;", "<").replace(
            "&gt;", ">").replace("&quot;", '"').replace("&#x27;", "'").replace(
            "&amp;", "&")
    for match in re.finditer(r'name="(a\d+)"[^>]*>([^<]*)</textarea>', page):
        form[match.group(1)] = match.group(2).replace("&amp;", "&")
    form["cover_letter"] = read(db_path, lambda s: s.application("L1")
                                ["cover_letter"])
    form.update(fields)
    return form


# ------------------------------------------------------------------ passwords

def test_password_hash_roundtrip():
    stored = webreview.hash_password("hunter22")
    assert stored.startswith(("scrypt$", "pbkdf2_sha256$"))
    assert "hunter22" not in stored
    assert webreview.verify_password("hunter22", stored)
    assert not webreview.verify_password("hunter23", stored)
    assert not webreview.verify_password("x", "")
    assert not webreview.verify_password("x", "scrypt$bad")


def test_set_password(monkeypatch):
    cfg = AppConfig()
    saved = []
    monkeypatch.setattr(cfg, "save", lambda path=None: saved.append(True))
    with pytest.raises(ValueError):
        webreview.set_password(cfg, "short")
    webreview.set_password(cfg, "long enough pw")
    assert saved and webreview.verify_password("long enough pw",
                                               cfg.review_password_hash)


def test_base_and_review_url(monkeypatch):
    cfg = AppConfig(review_port=38766)
    assert webreview.base_url(cfg) == "http://127.0.0.1:38766"
    monkeypatch.setattr(tailscale, "status",
                        lambda refresh=False: {"ip": "100.1.2.3", "dns_name": None})
    assert webreview.base_url(cfg) == "http://100.1.2.3:38766"
    monkeypatch.setattr(tailscale, "status", lambda refresh=False: {
        "ip": "100.1.2.3", "dns_name": "mac.tail.ts.net"})
    assert webreview.review_url(cfg, "T") == "http://mac.tail.ts.net:38766/app/T"
    cfg.review_base_url = "https://mac.tail.ts.net/"
    assert webreview.review_url(cfg, "T") == "https://mac.tail.ts.net/app/T"


# ------------------------------------------------------------------ access

def test_no_password_locks_everything(db_path):
    srv = webreview.ReviewServer(AppConfig(), port=0, bind_tailscale=False,
                                 store_factory=lambda: Store(db_path=db_path))
    srv.start()
    try:
        client = Client(srv)
        for path in ("/", "/login", f"/app/{token(db_path)}"):
            response = client.get(path)
            assert response.status == 503
            assert "Set a password in the AJAP app first" in response.text
        assert client.login().status == 503
    finally:
        srv.stop()


def test_token_alone_is_not_enough(server, db_path):
    client = Client(server)
    response = client.get(f"/app/{token(db_path)}")
    assert response.status == 303
    assert response.getheader("Location").startswith("/login?next=%2Fapp%2F")
    assert client.get("/").status == 303


def test_login_flow_and_cookie_flags(server, db_path):
    client = Client(server)
    path = f"/app/{token(db_path)}"
    response = client.login(next_path=path)
    assert response.status == 303 and response.getheader("Location") == path
    cookie = response.getheader("Set-Cookie")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert "Secure" not in cookie
    page = client.get(path)
    assert page.status == 200 and "Robotics Intern" in page.text


def test_wrong_password(server):
    client = Client(server)
    response = client.login("nope nope nope")
    assert response.status == 401 and "Wrong password" in response.text
    assert client.cookie == ""


def test_open_redirect_blocked(server):
    client = Client(server)
    response = client.login(next_path="//evil.example.com/")
    assert response.getheader("Location") == "/"


def test_login_rate_limited(server):
    client = Client(server)
    for _ in range(webreview.LOGIN_FAILS_PER_MIN):
        assert client.login("wrong password").status == 401
    response = client.login()          # even the right one, for a minute
    assert response.status == 429 and client.cookie == ""


def test_forged_or_stale_cookie_rejected(server, review_cfg):
    client = Client(server)
    client.login()
    session_value = client.cookie.split("=", 1)[1]
    tok, sig = session_value.rsplit(".", 1)
    client.cookie = f"{webreview.COOKIE}={tok}.{'0' * len(sig)}"
    assert client.get("/").status == 303
    # A new password signs every existing session out.
    client.cookie = f"{webreview.COOKIE}={session_value}"
    assert client.get("/").status == 200
    review_cfg.review_password_hash = webreview.hash_password("another one!")
    assert client.get("/").status == 303


def test_logout(server):
    client = Client(server)
    client.login()
    old = client.cookie
    response = client.post("/logout", {"csrf": client.csrf()})
    assert response.status == 303
    client.cookie = old                  # replaying the old cookie fails
    assert client.get("/").status == 303


def test_bad_host_rejected(server):
    client = Client(server)
    response = client.get("/login", headers={"Host": "evil.example.com"})
    assert response.status == 400


def test_security_headers(server):
    response = Client(server).get("/login")
    csp = response.getheader("Content-Security-Policy")
    assert "default-src 'none'" in csp and "script-src" not in csp
    assert "frame-ancestors 'none'" in csp
    assert response.getheader("X-Frame-Options") == "DENY"
    assert response.getheader("Referrer-Policy") == "no-referrer"
    assert response.getheader("Cache-Control") == "no-store"
    assert "<script" not in response.text


# ------------------------------------------------------------------ pages

def test_index_lists_pending(server, db_path):
    client = Client(server)
    client.login()
    page = client.get("/").text
    # A CAPTCHA outranks approval: the job waits for you at the Mac.
    assert "Needs you at the Mac" in page and "CAPTCHA" in page
    assert f"/app/{token(db_path)}" in page
    assert "Acme &lt;Robotics&gt;" in page and "<Robotics>" not in page
    assert "Needs your review" in page


def test_app_page_shows_recap(server, db_path):
    client = Client(server)
    client.login()
    page = client.get(f"/app/{token(db_path)}").text
    assert "Needs you at the Mac" in page and "Solve the CAPTCHA" in page
    assert "Years of ROS experience?" in page
    assert "AI-written" in page and "Closest match" in page
    assert page.count('class="answer flagged"') >= 2
    assert 'class="req"' in page
    assert "&lt;b&gt;she&lt;/b&gt;" in page and "<b>she</b>" not in page
    assert "Approve &amp; submit" in page and "Request changes" in page
    assert "Old letter." in page


def test_unknown_token_is_404(server):
    client = Client(server)
    client.login()
    assert client.get("/app/" + "x" * 32).status == 404


# ------------------------------------------------------------------ actions

def test_post_requires_csrf_and_origin(server, db_path):
    client = Client(server)
    client.login()
    path = f"/app/{token(db_path)}"
    form = app_form(client, db_path, action="approve")
    bad = dict(form, csrf="nope")
    assert client.post(path, bad).status == 403
    assert client.post(path, form,
                       headers={"Origin": "http://evil.example.com"}).status == 403
    assert client.post(path, form, headers={"Origin": "null"}).status == 403
    state = read(db_path, lambda s: s.application("L1")["review_state"])
    assert state == "pending"


def test_unauthenticated_post_refused(server, db_path):
    client = Client(server)
    response = client.post(f"/app/{token(db_path)}", {"action": "approve"})
    assert response.status == 303 and response.getheader("Location") == "/login"
    assert read(db_path, lambda s: s.application("L1")["review_state"]) == "pending"


def test_save_edits(server, db_path):
    client = Client(server)
    client.login()
    path = f"/app/{token(db_path)}"
    form = app_form(client, db_path, action="save", a1="I built three robots.",
                    q2="")
    ros = read(db_path, lambda s: [i for i in s.review_items("L1")
                                   if i["kind"] == "question"][0]["id"])
    form[f"q{ros}"] = "Two years"
    response = client.post(path, form)
    assert response.status == 303 and "msg=saved" in response.getheader("Location")

    app = read(db_path, lambda s: s.application("L1"))
    edited = app["answers"][1]
    assert edited == {**ANSWERS[1], "value": "I built three robots.",
                      "source": "user", "flagged": False, "remember": True}
    assert app["answers"][0] == ANSWERS[0]      # untouched stays as it was
    assert app["answers"][3] == ANSWERS[3]
    assert app["review_state"] == "pending"
    # Every edit is saved under its question, for refills and later forms.
    assert read(db_path, lambda s: s.qa_lookup("Why robots?")) == \
        "I built three robots."
    assert read(db_path, lambda s: s.qa_lookup("Years of ROS experience?")) == \
        "Two years"


def test_profile_edits_are_remembered_as_qa_too(server, db_path):
    client = Client(server)
    client.login()
    form = app_form(client, db_path, action="save", a0="new@example.com")
    client.post(f"/app/{token(db_path)}", form)
    app = read(db_path, lambda s: s.application("L1"))
    assert app["answers"][0]["value"] == "new@example.com"
    assert app["answers"][0]["source"] == "user"
    assert read(db_path, lambda s: s.qa_lookup("Email")) == "new@example.com"


def test_approve_with_letter_edit(server, db_path):
    from ajap import coverletter
    client = Client(server)
    client.login()
    new_letter = "Dear Hiring Team,\n\nNew letter about robots.\n\nSincerely,\nAda"
    form = app_form(client, db_path, action="approve", cover_letter=new_letter)
    form.pop("a2")          # the letter's own box was not touched by hand
    response = client.post(f"/app/{token(db_path)}", form)
    assert "msg=approved" in response.getheader("Location")

    app = read(db_path, lambda s: s.application("L1"))
    assert app["review_state"] == "approved" and app["approved_at"]
    assert app["cover_letter"] == new_letter
    assert app["answers"][2]["value"] == new_letter  # pasted copy follows
    pdf = coverletter.file_path("L1")
    assert pdf and pdf.endswith(".pdf")

    # Approved is final: the page turns read-only and further posts are refused.
    page = client.get(f"/app/{token(db_path)}").text
    assert "Approve &amp; submit" not in page and "disabled" in page
    form = app_form(client, db_path, action="changes", note="again")
    assert "msg=locked" in client.post(f"/app/{token(db_path)}",
                                       form).getheader("Location")


def test_request_changes_needs_a_note(server, db_path):
    client = Client(server)
    client.login()
    path = f"/app/{token(db_path)}"
    response = client.post(path, app_form(client, db_path, action="changes",
                                          note="  "))
    assert "msg=need_note" in response.getheader("Location")
    assert read(db_path, lambda s: s.application("L1")["review_state"]) == "pending"

    response = client.post(path, app_form(client, db_path, action="changes",
                                          note="More about robotics"))
    assert "msg=changes" in response.getheader("Location")
    app = read(db_path, lambda s: s.application("L1"))
    assert app["review_state"] == "changes_requested"
    assert app["review_note"] == "More about robotics"
    page = client.get(path).text
    assert "changes requested" in page and "More about robotics" in page


def test_stale_form_is_refused(server, db_path):
    client = Client(server)
    client.login()
    form = app_form(client, db_path, action="approve", a1="edited")
    # The controller rewrites the answers while the page is open.
    read(db_path, lambda s: s.set_answers("L1", ANSWERS[:2]))
    response = client.post(f"/app/{token(db_path)}", form)
    assert "msg=stale" in response.getheader("Location")
    app = read(db_path, lambda s: s.application("L1"))
    assert app["review_state"] == "pending"
    assert app["answers"] == ANSWERS[:2]


def test_skip(server, db_path):
    client = Client(server)
    client.login()
    response = client.post(f"/app/{token(db_path)}",
                           app_form(client, db_path, action="skip"))
    assert "msg=skipped" in response.getheader("Location")
    assert read(db_path, lambda s: s.get_listing("L1")["status"]) == "skipped"
    assert read(db_path, lambda s: s.application("L1")["review_state"]) == "none"


def test_oversized_body_refused(server, db_path):
    client = Client(server)
    client.login()
    response = client.request(
        "POST", f"/app/{token(db_path)}",
        headers={"Content-Length": str(webreview.MAX_BODY + 1),
                 "Origin": f"http://127.0.0.1:{server.port}"})
    assert response.status == 413


def test_server_binds_loopback_only(server):
    assert server.addresses == [f"http://127.0.0.1:{server.port}"]
    assert server.url == f"http://127.0.0.1:{server.port}"


def test_notes_are_listed_not_asked(server, db_path):
    """A note ("Agreed on your behalf: ...") is information. Rendered as a
    question it got an answer box, and an answer to it was saved as Q&A."""
    store = Store(db_path=db_path)
    store.add_review_item("L1", "Agreed on your behalf: I accept the terms",
                          "ticked automatically", kind="note")
    note_id = [i["id"] for i in store.review_items("L1") if i["kind"] == "note"][0]
    store.close()
    client = Client(server)
    client.login()
    page = client.get(f"/app/{token(db_path)}").text
    assert "<b>Notes</b>" in page and "I accept the terms" in page
    assert f'name="q{note_id}"' not in page
    assert "Years of ROS experience?" in page, "questions still get a box"


# ------------------------------------------------------------ wave 2

def test_remembered_answers_are_saved_to_qa_on_approve(server, db_path):
    client = Client(server)
    client.login()
    page = client.get(f"/app/{token(db_path)}").text
    # Flagged answers get the toggle; profile facts and the letter do not.
    assert 'name="r1"' in page and 'name="r3"' in page
    assert 'name="r0"' not in page and 'name="r2"' not in page
    assert "Remember for future questions like this" in page
    form = app_form(client, db_path, action="approve", r1="1",
                    a3="she/her")
    client.post(f"/app/{token(db_path)}", form)
    app = read(db_path, lambda s: s.application("L1"))
    assert app["review_state"] == "approved"
    assert app["answers"][1]["remember"] is True
    assert app["answers"][3]["remember"] is True
    assert read(db_path, lambda s: s.qa_lookup("Why robots?")) == "I built one."
    # Edited, box not ticked: saved all the same (every edit is).
    assert read(db_path, lambda s: s.qa_lookup("Pronouns")) == "she/her"


def test_unticking_remember_is_saved(server, db_path):
    read(db_path, lambda s: s.set_answers(
        "L1", [dict(ANSWERS[1], remember=True)] + ANSWERS[2:]))
    client = Client(server)
    client.login()
    page = client.get(f"/app/{token(db_path)}").text
    assert re.search(r'name="r0" value="1" checked', page)
    form = app_form(client, db_path, action="save")
    client.post(f"/app/{token(db_path)}", form)
    app = read(db_path, lambda s: s.application("L1"))
    assert app["answers"][0]["remember"] is False
    assert read(db_path, lambda s: s.qa_lookup("Why robots?")) is None


def test_answer_page_and_badge_legend_are_shown(server, db_path):
    read(db_path, lambda s: s.set_answers(
        "L1", [dict(ANSWERS[1], field={"index": 4, "page": 2})]))
    client = Client(server)
    client.login()
    page = client.get(f"/app/{token(db_path)}").text
    assert "Page 2" in page
    assert "What the badges mean" in page and "Saved answer" in page


def test_emailed_presence_link_confirms_before_changing_anything(
        server, db_path):
    client = Client(server)
    link = f"/app/{token(db_path)}/at-mac"
    response = client.get(link)                 # signed out: log in first
    assert response.status == 303
    assert "next=" in response.getheader("Location")
    client.login(next_path=link)
    page = client.get(link).text
    assert "I&#x27;m at the Mac now" in page and 'value="at_mac"' in page
    assert read(db_path, lambda s: s.application("L1")["presence"]) == ""
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    response = client.post(f"/app/{token(db_path)}",
                           {"csrf": csrf, "action": "at_mac"})
    assert "msg=at_mac" in response.getheader("Location")
    assert read(db_path, lambda s: s.application("L1")["presence"]) == "at_mac"
    page = client.get(f"/app/{token(db_path)}").text
    assert 'value="continue"' in page


def test_later_then_pick_it_up(server, db_path):
    client = Client(server)
    client.login()
    csrf = client.csrf(f"/app/{token(db_path)}/later")
    client.post(f"/app/{token(db_path)}", {"csrf": csrf, "action": "later"})
    assert read(db_path, lambda s: s.application("L1")["presence"]) == "later"
    index = client.get("/").text
    later = index.split("<h2>Later")[1]
    assert "Acme &lt;Robotics&gt;" in later
    page = client.get(f"/app/{token(db_path)}").text
    assert 'value="pickup"' in page
    client.post(f"/app/{token(db_path)}", {"csrf": csrf, "action": "pickup"})
    listing = read(db_path, lambda s: s.get_listing("L1"))
    assert listing["status"] == "queued"
    assert read(db_path, lambda s: s.application("L1")["presence"]) == ""
    assert read(db_path, lambda s: s.queued_in_order()[0]["id"]) == "L1"


def test_continue_resolves_the_blockers(server, db_path):
    client = Client(server)
    client.login()
    csrf = client.csrf()
    client.post(f"/app/{token(db_path)}", {"csrf": csrf, "action": "continue"})
    items = read(db_path, lambda s: s.review_items("L1", unresolved_only=True))
    assert [i["kind"] for i in items] == ["question"]


def test_presence_is_locked_once_submitted(server, db_path):
    read(db_path, lambda s: s.mark_submitted("L1"))
    client = Client(server)
    client.login()
    csrf = client.csrf()
    response = client.post(f"/app/{token(db_path)}",
                           {"csrf": csrf, "action": "later"})
    assert "msg=locked" in response.getheader("Location")


def test_index_groups_every_state(server, db_path):
    store = Store(db_path=db_path)
    for lid, state in (("P", "pending"), ("C", "changes_requested"),
                       ("A", "approved"), ("S", "submitted"),
                       ("OLD", "submitted")):
        store.upsert_listing(dict(LISTING, id=lid, company="Co" + lid,
                                  url="https://jobs.example.com/" + lid),
                             "awaiting_approval")
        store.save_application(lid, review_state=state)
    store.save_application("S", submitted_at=time.time() - 86400)
    store.save_application("OLD", submitted_at=time.time() - 30 * 86400)
    store.upsert_listing(dict(LISTING, id="N", company="CoN",
                              url="https://jobs.example.com/N"),
                         "needs_review", reason="Sign-in failed")
    store.save_application("L1", presence="later")      # its CAPTCHA waits
    store.close()
    client = Client(server)
    client.login()
    page = client.get("/").text
    order = [title for _k, title in webreview.GROUPS]
    positions = [page.find(html_title(t)) for t in order]
    assert all(p >= 0 for p in positions) and positions == sorted(positions)

    def section(title):
        start = page.find(html_title(title))
        rest = [p for p in (page.find(html_title(t)) for t in order)
                if p > start]
        return page[start:min(rest) if rest else len(page)]
    assert "CoP" in section("Needs your review")
    assert "CoN" in section("Needs you at the Mac")
    assert "Sign-in failed" in section("Needs you at the Mac")
    assert "CoC" in section("Changes being made")
    assert "CoA" in section("Approved — submitting")
    assert "CoS" in section("Submitted (recent)") and "yesterday" in page
    assert "Acme &lt;Robotics&gt;" in section("Later")
    assert "CoOLD" not in page          # past the retention window


def html_title(title):
    return "<h2>" + webreview.esc(title)


def test_submitted_recap_is_read_only(server, db_path):
    read(db_path, lambda s: s.mark_submitted("L1"))
    client = Client(server)
    client.login()
    page = client.get(f"/app/{token(db_path)}").text
    assert "read-only" in page
    assert 'value="approve"' not in page and 'value="skip"' not in page
    assert 'value="at_mac"' not in page
