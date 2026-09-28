"""The review page serving two people from one server.

The promise under test: each person signs in as themselves, sees only their
own applications, and nothing a session for one person can reach — no page,
no form, no link — ever reads or changes the other person's data.
"""
import os
import re
import time

import pytest

from ajap import config, people, webreview
from ajap.config import AppConfig
from ajap.db import Store

from .test_webreview import Client, no_tailscale  # noqa: F401

ME_PW = "sam's own password"
ALEX_PW = "alex has another one"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fresh data and asset folder for one test."""
    data, asset = tmp_path / "data", tmp_path / "asset"
    data.mkdir()
    asset.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", str(data))
    monkeypatch.setattr(config, "DB_PATH", str(data / "ajap.db"))
    monkeypatch.setattr(config, "DOCS_DIR", str(data / "docs"))
    monkeypatch.setattr(config, "CONFIG_PATH", str(data / "config.json"))
    monkeypatch.setenv("AJAP_ASSET_DIR", str(asset))
    return tmp_path


def seed(person, company: str) -> str:
    """One application waiting on `person` (a CAPTCHA and an emailed code).
    Returns its review token."""
    store = person.store()
    try:
        store.upsert_listing({"id": "L1", "source": "test", "company": company,
                              "title": "Intern", "location": "Boston, MA",
                              "url": f"https://jobs.example.com/{company}"},
                             "awaiting_approval")
        store.save_application("L1", review_state="pending",
                               cover_letter=f"Dear {company},")
        store.set_answers("L1", [{"label": "Why us?", "value": company,
                                  "source": "model", "flagged": True,
                                  "required": True}])
        store.add_review_item("L1", "The site sent a code", kind="verify")
        return store.application("L1")["review_token"]
    finally:
        store.close()


@pytest.fixture
def household(home):
    AppConfig(review_password_hash=webreview.hash_password(ME_PW)).save()
    hh = people.Household.load()
    hh.add("Alex Kim")
    hh.update("me", name="Sam")
    hh.update("alex-kim", review_password_hash=webreview.hash_password(ALEX_PW))
    return people.Household.load()


@pytest.fixture
def tokens(household):
    return {"me": seed(household.get("me"), "MeCorp"),
            "alex-kim": seed(household.get("alex-kim"), "AlexCorp")}


@pytest.fixture
def server(household, tokens):
    srv = webreview.ReviewServer(household, port=0,
                                 bind_tailscale=False).start()
    yield srv
    srv.stop()


def login(client, person, password, next_path="/"):
    return client.post("/login", {"person": person, "password": password,
                                  "next": next_path})


def app_of(household, pid):
    store = household.get(pid).store()
    try:
        return store.application("L1")
    finally:
        store.close()


def csrf_of(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


# ------------------------------------------------------------------ URLs


def test_urls_stay_unprefixed_without_people_json(home):
    shared = AppConfig(review_port=38766)
    cfg = people.Household.load(shared=shared).primary.config(shared)
    assert cfg.person_id == "me"
    assert webreview.review_url(cfg, "T") == "http://127.0.0.1:38766/app/T"
    assert webreview.home_url(cfg) == "http://127.0.0.1:38766/"
    assert webreview.presence_url(cfg, "T", "later") == \
        "http://127.0.0.1:38766/app/T/later"
    assert webreview.review_url(AppConfig(), "T").endswith(":38766/app/T")


def test_urls_carry_the_person(household):
    cfgs = household.configs()
    assert webreview.review_url(cfgs["alex-kim"], "T") == \
        "http://127.0.0.1:38766/p/alex-kim/app/T"
    assert webreview.review_url(cfgs["me"], "T") == \
        "http://127.0.0.1:38766/p/me/app/T"
    assert webreview.auth_url(cfgs["alex-kim"], "T", 7) == \
        "http://127.0.0.1:38766/p/alex-kim/app/T#auth-7"
    assert webreview.presence_url(cfgs["alex-kim"], "T", "at_mac") == \
        "http://127.0.0.1:38766/p/alex-kim/app/T/at-mac"
    assert webreview.home_url(cfgs["alex-kim"]) == \
        "http://127.0.0.1:38766/p/alex-kim/"


def test_store_factory_is_only_for_a_single_config(household):
    with pytest.raises(TypeError):
        webreview.ReviewServer(household, store_factory=Store)


# ------------------------------------------------------------------ login


def test_login_page_lists_people_and_disables_those_without_a_password(
        home):
    AppConfig(review_password_hash=webreview.hash_password(ME_PW)).save()
    hh = people.Household.load()
    hh.add("Alex Kim")
    hh.update("me", name="Sam")
    srv = webreview.ReviewServer(people.Household.load(), port=0,
                                 bind_tailscale=False).start()
    try:
        client = Client(srv)
        page = client.get("/login").text
        assert re.search(r'value="me" required checked> Sam', page)
        assert re.search(r'value="alex-kim" disabled> Alex Kim', page)
        assert "set a password in the app" in page
        response = login(client, "alex-kim", "anything at all")
        assert response.status == 401 and "no review password" in response.text
        assert client.cookie == ""
        assert login(client, "me", ME_PW).status == 303
    finally:
        srv.stop()


def test_each_person_signs_in_to_their_own_index(server, tokens):
    for pid, password, mine, theirs, name in (
            ("me", ME_PW, "MeCorp", "AlexCorp", "Sam"),
            ("alex-kim", ALEX_PW, "AlexCorp", "MeCorp", "Alex Kim")):
        client = Client(server)
        response = login(client, pid, password)
        assert response.getheader("Location") == f"/p/{pid}/"
        assert client.get("/").getheader("Location") == f"/p/{pid}/"
        page = client.get(f"/p/{pid}/").text
        assert mine in page and theirs not in page
        assert f'href="/p/{pid}/app/{tokens[pid]}"' in page
        assert f'<b class="who">{webreview.esc(name)}</b>' in page
        assert "Switch person" in page


def test_wrong_person_or_no_choice_is_refused(server):
    client = Client(server)
    assert login(client, "alex-kim", ME_PW).status == 401
    response = client.post("/login", {"password": ME_PW, "next": "/"})
    assert response.status == 401 and "Choose your name" in response.text
    assert login(client, "nobody", ME_PW).status == 401
    assert client.cookie == ""


def test_deep_link_signs_in_that_person(server, tokens):
    client = Client(server)
    link = f"/p/alex-kim/app/{tokens['alex-kim']}"
    response = client.get(link)
    assert response.status == 303
    login_path = response.getheader("Location")
    assert login_path == "/login?next=" + link.replace("/", "%2F")
    page = client.get(login_path).text
    assert re.search(r'value="alex-kim" required checked>', page)
    assert re.search(r'value="me" required>', page)
    response = login(client, "alex-kim", ALEX_PW, next_path=link)
    assert response.getheader("Location") == link
    assert "AlexCorp" in client.get(link).text


def test_login_never_lands_in_someone_elses_page(server, tokens):
    client = Client(server)
    response = login(client, "me", ME_PW,
                     next_path=f"/p/alex-kim/app/{tokens['alex-kim']}")
    assert response.getheader("Location") == "/p/me/"


def test_old_links_still_open_person_ones_pages(server, tokens):
    client = Client(server)
    link = f"/app/{tokens['me']}"
    page = client.get(client.get(link).getheader("Location")).text
    assert re.search(r'value="me" required checked>', page)
    assert login(client, "me", ME_PW, link).getheader("Location") == link
    page = client.get(link).text
    assert "MeCorp" in page
    assert f'action="/p/me/app/{tokens["me"]}"' in page


def test_rate_limit_is_per_person(server):
    client = Client(server)
    for _ in range(webreview.LOGIN_FAILS_PER_MIN):
        assert login(client, "alex-kim", "wrong wrong").status == 401
    assert login(client, "alex-kim", ALEX_PW).status == 429
    assert login(client, "me", ME_PW).status == 303


def test_switch_person_signs_out(server):
    client = Client(server)
    login(client, "me", ME_PW)
    old = client.cookie
    response = client.post("/logout", {"csrf": client.csrf("/p/me/")})
    assert response.getheader("Location") == "/login"
    client.cookie = old
    assert client.get("/p/me/").status == 303


# ------------------------------------------------------------ isolation


def test_a_session_never_reaches_the_other_persons_data(server, household,
                                                        tokens):
    """Signed in as Sam, every route of Alex's — and Alex's token under
    Sam's own paths — is a login redirect or a 404, and no POST changes
    anything of Alex's."""
    client = Client(server)
    login(client, "me", ME_PW)
    csrf = csrf_of(client.get("/p/me/").text)
    alex = tokens["alex-kim"]
    before = app_of(household, "alex-kim")

    for path in ("/p/alex-kim/", "/p/alex-kim", f"/p/alex-kim/app/{alex}",
                 f"/p/alex-kim/app/{alex}/at-mac",
                 f"/p/alex-kim/app/{alex}/later"):
        response = client.get(path)
        assert response.status == 303, path
        assert response.getheader("Location").startswith("/login?next="), path
    for path in (f"/p/me/app/{alex}", f"/app/{alex}",
                 f"/p/me/app/{alex}/at-mac", f"/app/{alex}/later",
                 "/p/nobody/", f"/p/nobody/app/{alex}"):
        response = client.get(path)
        assert response.status in (303, 404), path
        assert "AlexCorp" not in response.text, path

    item = str(_verify_item(household, "alex-kim"))
    actions = [{"action": "at_mac"}, {"action": "later"},
               {"action": "continue"}, {"action": "skip"},
               {"action": "approve", "sig": "x"},
               {"action": "auth_code", "item": item, "code": "123456"},
               {"action": "auth_login", "item": item, "email": "e@x.com",
                "password": "pw"},
               {"action": "auth_resend", "item": item}]
    for form in actions:
        for path in (f"/p/alex-kim/app/{alex}", f"/p/me/app/{alex}",
                     f"/app/{alex}"):
            response = client.post(path, dict(form, csrf=csrf))
            assert response.status in (303, 404), (path, form)
            assert alex not in (response.getheader("Location") or ""), path

    after = app_of(household, "alex-kim")
    assert after == before
    store = household.get("alex-kim").store()
    try:
        assert store.get_listing("L1")["status"] == "awaiting_approval"
        verify = [i for i in store.review_items("L1") if i["kind"] == "verify"]
        assert not verify[0]["resolved"] and not verify[0].get("auth_state")
        assert store.get_credentials("jobs.example.com") is None
    finally:
        store.close()


def _verify_item(household, pid) -> int:
    store = household.get(pid).store()
    try:
        return [i["id"] for i in store.review_items("L1")
                if i["kind"] == "verify"][0]
    finally:
        store.close()


def test_a_cookie_cannot_be_moved_to_the_other_person(server):
    client = Client(server)
    login(client, "me", ME_PW)
    value = client.cookie.split("=", 1)[1]
    signed, sig = value.rsplit(".", 1)
    assert signed.startswith("me:")
    # Same session token and signature, claimed for Alex.
    client.cookie = f"{webreview.COOKIE}=alex-kim:{signed[3:]}.{sig}"
    assert client.get("/p/alex-kim/").status == 303
    assert client.get("/p/me/").status == 303


def test_csrf_token_is_per_person(server):
    me, alex = Client(server), Client(server)
    login(me, "me", ME_PW)
    login(alex, "alex-kim", ALEX_PW)
    alex_csrf = alex.csrf("/p/alex-kim/")
    response = me.post("/logout", {"csrf": alex_csrf})
    assert response.status == 403


def test_actions_change_only_the_signed_in_persons_data(server, household,
                                                        tokens):
    client = Client(server)
    login(client, "alex-kim", ALEX_PW)
    path = f"/p/alex-kim/app/{tokens['alex-kim']}"
    page = client.get(path).text
    assert f'action="{path}"' in page
    response = client.post(path, {"csrf": csrf_of(page), "action": "later"})
    assert response.getheader("Location") == f"{path}?msg=later"
    assert app_of(household, "alex-kim")["presence"] == "later"
    assert app_of(household, "me")["presence"] == ""


def test_code_form_goes_to_the_persons_own_store(server, household, tokens):
    client = Client(server)
    login(client, "alex-kim", ALEX_PW)
    path = f"/p/alex-kim/app/{tokens['alex-kim']}"
    page = client.get(path).text
    item = _verify_item(household, "alex-kim")
    assert f'id="auth-{item}"' in page
    response = client.post(path, {"csrf": csrf_of(page), "action": "auth_code",
                                  "item": str(item), "code": "ABC123"})
    assert response.getheader("Location") == \
        f"{path}?msg=code_sent#auth-{item}"
    store = household.get("alex-kim").store()
    try:
        state = [i for i in store.review_items("L1") if i["id"] == item][0]
        assert state["auth_state"]
    finally:
        store.close()


# ------------------------------------------------------------ passwords


def test_new_password_in_people_json_applies_without_restart(server,
                                                             household):
    client = Client(server)
    login(client, "alex-kim", ALEX_PW)
    assert client.get("/p/alex-kim/").status == 200
    time.sleep(0.01)          # a distinct modification time
    people.Household.load().update(
        "alex-kim", review_password_hash=webreview.hash_password("brand new pw"))
    assert client.get("/p/alex-kim/").status == 303     # signed out
    assert login(client, "alex-kim", ALEX_PW).status == 401
    assert login(client, "alex-kim", "brand new pw").status == 303


def test_set_password_on_a_person_config_is_theirs_alone(household):
    cfg = household.configs()["alex-kim"]
    webreview.set_password(cfg, "alex secret 2")
    again = people.Household.load()
    assert webreview.verify_password("alex secret 2",
                                     again.get("alex-kim").review_password_hash)
    assert webreview.verify_password(ME_PW, again.get("me").review_password_hash)
    assert webreview.verify_password(ME_PW,
                                     AppConfig.load().review_password_hash)


def test_nobody_with_a_password_locks_the_server(home):
    AppConfig().save()
    hh = people.Household.load()
    hh.add("Alex")
    srv = webreview.ReviewServer(people.Household.load(), port=0,
                                 bind_tailscale=False).start()
    try:
        assert Client(srv).get("/login").status == 503
    finally:
        srv.stop()


# ------------------------------------------------------------ unchanged


def test_security_headers_and_host_check_unchanged(server):
    client = Client(server)
    response = client.get("/login")
    assert response.getheader("X-Frame-Options") == "DENY"
    assert "default-src 'none'" in response.getheader("Content-Security-Policy")
    assert response.getheader("Cache-Control") == "no-store"
    assert client.get("/login", headers={"Host": "evil.example.com"}).status \
        == 400
    login(client, "me", ME_PW)
    response = client.post("/logout", {"csrf": client.csrf("/p/me/")},
                           headers={"Origin": "http://evil.example.com"})
    assert response.status == 403


def test_single_person_household_keeps_the_old_pages(home):
    AppConfig(review_password_hash=webreview.hash_password(ME_PW)).save()
    hh = people.Household.load()
    assert not hh.explicit
    token = seed(hh.primary, "SoloCorp")
    srv = webreview.ReviewServer(hh, port=0, bind_tailscale=False).start()
    try:
        client = Client(srv)
        page = client.get("/login").text
        assert 'name="person"' not in page
        response = client.post("/login", {"password": ME_PW, "next": "/"})
        assert response.getheader("Location") == "/"
        page = client.get("/").text
        assert f'href="/app/{token}"' in page and "Sign out" in page
        assert "Switch person" not in page
        assert os.path.exists(os.path.join(config.DATA_DIR, "ajap.db"))
    finally:
        srv.stop()
