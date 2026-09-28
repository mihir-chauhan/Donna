"""Sign-in recovery by text (donna/signin.py), headless and faked.

The browser is a fake page that behaves like university SSO (username/password,
then a Duo/SMS passcode page, then "trust this browser"); Microsoft Graph and
Google are fake HTTP. Messages is FakeIO, Claude is a fake llm.run. Nothing
real is signed into, texted or opened.
"""
import threading
import time
import types
from contextlib import contextmanager

import pytest

from donna import capabilities, daemon, llm, signin
from donna._cap_browser import NeedsLogin
from donna.messages import FakeIO


# ------------------------------------------------------------------ fakes
@pytest.fixture(autouse=True)
def _live_texts(monkeypatch):
    """These tests cover the texting path (task_updates = "live"); the
    default quiet routing to Donna's inbox is in test_donna_supervise.py."""
    from donna import supervise
    monkeypatch.setattr(supervise, "mode", lambda s=None: "live")


class FakeLLM:
    def __init__(self):
        self.runs = []
        self.reply = "on it"

    def run(self, prompt, system, **kw):
        self.runs.append({"prompt": prompt, "system": system, **kw})
        reply = self.reply(prompt) if callable(self.reply) else self.reply
        return llm.Result(text=reply, cost_usd=0.001)

    def text(self, prompt, system, model="", timeout=0, **kw):
        return "{}"


@pytest.fixture
def fake_llm(monkeypatch):
    f = FakeLLM()
    monkeypatch.setattr(llm, "run", f.run)
    monkeypatch.setattr(llm, "text", f.text)
    return f


@pytest.fixture
def donna(tmp_path, monkeypatch, fake_llm):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "donna"))
    monkeypatch.setenv("DONNA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    d = daemon.Donna(io=FakeIO(), root=str(tmp_path / "donna"),
                     use_ajap=False, capabilities=capabilities)
    for pid in ("me", "alex"):
        d.poll_person(pid)
    yield d
    d.shutdown()


def wait_for(pred, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def texts_now(d, pid):
    return list(d.io.texts(pid))


def new_text(d, pid, before, timeout=10):
    assert wait_for(lambda: len(d.io.texts(pid)) > before, timeout), \
        f"no text to {pid}; so far {d.io.texts(pid)}"
    return d.io.texts(pid)[before]


class FakeSSOPage:
    """University-SSO-like login: login -> passcode -> trust -> home."""
    BASE = "https://sso.example.edu"

    def __init__(self, user="samp", password="hunter2!", code="482913",
                 push=False):
        self.user, self.password, self.code, self.push = \
            user, password, code, push
        self.state = "login"
        self.error = ""
        self.values = {}
        self.clicked = []
        self.trusted = False
        self.codes_tried = []
        self.logins = []
        self.push_approved = False

    @property
    def url(self):
        return {"login": self.BASE + "/idp/login", "code": self.BASE + "/duo",
                "push": self.BASE + "/duo", "trust": self.BASE + "/duo/trust",
                "home": "https://school.brightspace.com/d2l/home"}[self.state]

    def goto(self, url, **kw):
        if self.state == "home":
            return

    def wait_for_timeout(self, ms):
        if self.state == "push" and self.push_approved:
            self.state = "trust"

    def evaluate(self, js, *a):
        if self.state == "push" and self.push_approved:
            self.state = "trust"
        s = self.state
        if s == "login":
            return {"url": self.url, "text": "University Login " + self.error,
                    "inputs": [{"id": "u", "type": "text", "name": "username",
                                "elid": "username", "auto": "",
                                "label": "Career account alias"},
                               {"id": "p", "type": "password",
                                "name": "password", "elid": "password",
                                "auto": "", "label": "Password"}],
                    "buttons": [{"id": "b", "text": "Log In",
                                 "type": "submit", "elid": ""}]}
        if s == "code":
            return {"url": self.url, "text": "We texted a verification code "
                    "to your phone. Enter a passcode. " + self.error,
                    "inputs": [{"id": "c", "type": "text", "name": "passcode",
                                "elid": "passcode", "auto": "",
                                "label": "Passcode"}],
                    "buttons": [{"id": "v", "text": "Verify", "type": "submit",
                                 "elid": ""}]}
        if s == "push":
            return {"url": self.url, "text": "Check for a Duo Push. Verify "
                    "it's you by approving the request.",
                    "inputs": [], "buttons": [{"id": "o", "text":
                                               "Other options", "type":
                                               "button", "elid": ""}]}
        if s == "trust":
            return {"url": self.url, "text": "Is this your device?",
                    "inputs": [], "checks": [],
                    "buttons": [{"id": "y", "text": "Yes, this is my device",
                                 "type": "button", "elid": ""},
                                {"id": "n", "text": "No, other people use "
                                 "this device", "type": "button",
                                 "elid": ""}]}
        return {"url": self.url, "text": "Homepage", "inputs": [],
                "buttons": []}

    def fill(self, sel, value):
        self.values[sel.split('"')[1]] = value

    def press(self, sel, key):
        self.click('[data-donna-id="b"]')

    def click(self, sel):
        bid = sel.split('"')[1]
        self.clicked.append(bid)
        if self.state == "login" and bid == "b":
            self.logins.append((self.values.get("u"), self.values.get("p")))
            if (self.values.get("u"), self.values.get("p")) == \
                    (self.user, self.password):
                self.state, self.error = ("push" if self.push else "code"), ""
            else:
                self.error = "Incorrect username or password."
        elif self.state == "code" and bid == "v":
            self.codes_tried.append(self.values.get("c"))
            if self.values.get("c") == self.code:
                self.state, self.error = "trust", ""
            else:
                self.error = "Incorrect passcode. Try again."
        elif self.state == "push" and bid == "o":
            self.state = "code"
        elif self.state == "trust" and bid == "y":
            self.trusted = True
            self.state = "home"


def browser_runner(page):
    @contextmanager
    def opener(pid, svc):
        yield page

    services = {"brightspace": {
        "url": "https://school.brightspace.com/d2l/home",
        "ok": lambda u: u.startswith("https://school.brightspace.com/d2l/")}}

    def run(mgr, f):
        return signin.run_browser(mgr, f, opener=opener, services=services)
    return run


def fast(d):
    d.signin.waits.update(code=5, creds=5, url=5, push=0.5, ack=5)
    d.signin.remind_after = 999


def brightspace_tool(logged_in):
    def upcoming(person_id, days=7, **_):
        if not logged_in["ok"]:
            raise NeedsLogin("brightspace", person_id)
        return "- ENGR 310: Lab 4 - due Fri 11:59pm\n- MATH 265: HW 6 - due Fri 5pm"
    return upcoming


# ------------------------------------------------------------ matching

@pytest.mark.parametrize("expect,text,value", [
    ("code", "482913", "482913"),
    ("code", "its 482 913", "482913"),
    ("code", "G-123456", "123456"),
    ("code", "ENGR 310 due?", None),
    ("code", "what's for lunch", None),
    ("creds", "samp hunter2!", ("samp", "hunter2!")),
    ("creds", "username: sp1 password: x9", ("sp1", "x9")),
    ("creds", "sounds good", None),
    ("url", "http://127.0.0.1:8765/?state=s&code=4/0AbCd", "http://127.0.0.1:8765/?state=s&code=4/0AbCd"),
    ("url", "ok one sec", None),
    ("push", "done", "__ack__"),
    ("code", "nvm", "__cancel__"),
])
def test_reply_matching(expect, text, value):
    got, masked = signin.match_reply(expect, text)
    assert got == value
    if value not in (None, "__cancel__", "__ack__"):
        assert text not in masked or expect == "url"


def test_voice_mirrors_their_style_without_touching_codes():
    lowercase_emoji = {"n": 6, "all_lower": 6, "emoji_msgs": 5,
                       "emoji_top": {"😭": 4}}
    s = signin.voice(lowercase_emoji, signin.T["device"], label="Outlook",
                     url="https://microsoft.com/devicelogin", code="AB12-CD34")
    assert s.startswith("outlook signed me out. go to")
    assert "AB12-CD34" in s and "https://microsoft.com/devicelogin" in s
    assert s.endswith("🙏")          # a friendly emoji, not their 😭
    plain = signin.voice({"n": 6}, signin.T["code"], label="Brightspace")
    assert plain.startswith("Signing into Brightspace")


def test_classify_pages():
    ok = lambda u: "/d2l/" in u
    user_only = {"url": "https://login.microsoftonline.com/x", "text": "Sign in",
                 "inputs": [{"id": "d0", "type": "email", "name": "loginfmt"}],
                 "buttons": [{"id": "d1", "text": "Next", "type": "submit"}]}
    assert signin.classify(user_only, ok)[0] == "username"
    number = {"url": "https://login.microsoftonline.com/x",
              "text": "Approve sign in request. Open your Authenticator app, "
              "and tap the number shown 47", "inputs": [], "buttons": []}
    push_code = {"url": "https://api-1.duosecurity.com/frame", "text":
                 "Verify it's you. Enter this code in Duo Mobile: 317",
                 "inputs": [], "buttons": []}
    assert signin.classify(push_code, ok) == ("push_code", {"code": "317"})
    kmsi = {"url": "https://login.microsoftonline.com/kmsi",
            "text": "Stay signed in?", "inputs": [], "checks": [],
            "buttons": [{"id": "d0", "text": "Yes", "type": "submit"}]}
    assert signin.classify(kmsi, ok)[0] == "trust"
    assert signin.classify({"url": "https://school.brightspace.com/d2l/home",
                            "text": ""}, ok)[0] == "done"
    assert signin.classify(number, ok)[0] in ("number", "push")


# ------------------------------------------------------------ Brightspace

def test_signed_out_brightspace_asks_by_text_and_finishes_the_request(
        donna, fake_llm, monkeypatch):
    """Expired cookies -> login asked by text -> code asked -> wrong code
    asked again -> right code -> trusted -> original request answered."""
    fast(donna)
    logged = {"ok": False}
    monkeypatch.setitem(capabilities.TOOLS, "brightspace_upcoming",
                        (brightspace_tool(logged), "", {}))
    page = FakeSSOPage()
    donna.signin.runners["brightspace"] = browser_runner(page)
    orig = page.click

    def click(sel):
        orig(sel)
        if page.state == "home":
            logged["ok"] = True
    page.click = click

    def turn(prompt):
        if "signed back in to Brightspace" in prompt:
            return "ok I'm in — " + capabilities.call(
                "me", "brightspace_upcoming", {}).replace("\n", "; ")
        if "what's due" in prompt:
            out = capabilities.call("me", "brightspace_upcoming", {})
            assert out.startswith("SIGNED OUT: Brightspace")
            return "brightspace logged me out, signing back in"
        return "<silent>"
    fake_llm.reply = turn

    donna.io.say("me", "what's due on brightspace this week")
    donna.poll_person("me")
    sent = texts_now(donna, "me")
    assert sent[0] == "brightspace logged me out, signing back in"
    ask = new_text(donna, "me", 1)
    assert "school login" in ask and "username password" in ask

    donna.io.say("me", "samp hunter2!")
    assert donna.poll_person("me") == 0            # went to the login
    ask = new_text(donna, "me", 2)
    assert "verification code" in ask

    donna.io.say("me", "111111")
    donna.poll_person("me")
    again = new_text(donna, "me", 3)
    assert "didn't take" in again

    donna.io.say("me", "482913")
    donna.poll_person("me")
    assert donna.signin.wait("me", "brightspace") == "done"
    done = new_text(donna, "me", 4)
    assert done.startswith("ok I'm in") and "Lab 4" in done
    assert page.trusted and page.codes_tried == ["111111", "482913"]
    assert page.logins == [("samp", "hunter2!")]
    # The password never reaches the brain, the log or a text.
    k = donna.kb("me")
    everything = " ".join(m["text"] for m in k.recent(100))
    assert "hunter2!" not in everything and "482913" not in everything
    assert all("hunter2!" not in r["prompt"] for r in fake_llm.runs)
    assert all("hunter2!" not in t for t in donna.io.texts("me"))
    assert donna.signin.creds.get("me") == ("samp", "hunter2!")
    # One brain turn for the question, one to finish it — none for the codes.
    assert len(fake_llm.runs) == 2


def test_duo_push_is_approved_on_the_phone(donna, fake_llm, monkeypatch):
    fast(donna)
    donna.signin.creds.set("me", "samp", "hunter2!")
    donna.signin.waits["push"] = 10
    page = FakeSSOPage(push=True)
    donna.signin.runners["brightspace"] = browser_runner(page)
    fake_llm.reply = "ok I'm in"
    donna.signin.needed("me", "brightspace", request="grades?")
    ask = new_text(donna, "me", 0)
    assert "approve the Duo push" in ask
    page.push_approved = True
    assert donna.signin.wait("me", "brightspace") == "done"
    assert page.trusted


def test_no_duo_push_falls_back_to_a_passcode(donna, fake_llm):
    fast(donna)
    donna.signin.creds.set("me", "samp", "hunter2!")
    page = FakeSSOPage(push=True)
    donna.signin.runners["brightspace"] = browser_runner(page)
    fake_llm.reply = "ok I'm in"
    donna.signin.needed("me", "brightspace", request="grades?")
    new_text(donna, "me", 0)                    # approve the push …
    ask = new_text(donna, "me", 1, timeout=10)  # … nothing: passcode please
    assert "passcode" in ask
    donna.io.say("me", "482913")
    donna.poll_person("me")
    assert donna.signin.wait("me", "brightspace") == "done"


def test_wrong_password_is_forgotten_and_asked_again(donna, fake_llm):
    fast(donna)
    donna.signin.creds.set("me", "samp", "wrong-1")
    page = FakeSSOPage()
    donna.signin.runners["brightspace"] = browser_runner(page)
    fake_llm.reply = "ok I'm in"
    donna.signin.needed("me", "brightspace", request="grades?")
    ask = new_text(donna, "me", 0)
    assert "didn't take that username/password" in ask
    donna.io.say("me", "samp hunter2!")
    donna.poll_person("me")
    ask = new_text(donna, "me", 1)
    assert "verification code" in ask
    donna.io.say("me", "482913")
    donna.poll_person("me")
    assert donna.signin.wait("me", "brightspace") == "done"


def test_no_answer_gives_up_politely_and_a_later_ask_retries(
        donna, fake_llm, monkeypatch):
    fast(donna)
    donna.signin.waits["code"] = 0.3
    donna.signin.creds.set("me", "samp", "hunter2!")
    page = FakeSSOPage()
    donna.signin.runners["brightspace"] = browser_runner(page)
    donna.signin.needed("me", "brightspace", request="grades?")
    assert donna.signin.wait("me", "brightspace") == "failed"
    texts = donna.io.texts("me")
    assert "verification code" in texts[0]
    assert "timed out" in texts[-1] and "ask me again" in texts[-1].lower()
    assert fake_llm.runs == []                    # nothing to resume
    monkeypatch.setattr(signin, "RETRY_COOLDOWN", 0)
    out = donna.signin.needed("me", "brightspace", request="grades?")
    assert out.startswith("SIGNED OUT")


def test_one_sign_in_per_service_and_requests_queue(donna, fake_llm):
    fast(donna)
    gate = threading.Event()

    def runner(mgr, f):
        gate.wait(5)
        return True
    donna.signin.runners["outlook"] = runner
    fake_llm.reply = "ok I'm in — 2 unread"
    a = donna.signin.needed("alex", "outlook", request="any mail from prof?")
    b = donna.signin.needed("alex", "outlook", request="what's on my cal")
    assert a.startswith("SIGNED OUT") and b.startswith("Still signing in")
    [p] = donna.signin.pending("alex")
    assert p["requests"] == ["any mail from prof?", "what's on my cal"]
    gate.set()
    assert donna.signin.wait("alex", "outlook") == "done"
    assert wait_for(lambda: fake_llm.runs)
    assert "any mail from prof?" in fake_llm.runs[0]["prompt"]
    assert "what's on my cal" in fake_llm.runs[0]["prompt"]


def test_unrelated_text_during_a_sign_in_goes_to_the_brain(donna, fake_llm):
    fast(donna)
    donna.signin.creds.set("me", "samp", "hunter2!")
    page = FakeSSOPage()
    donna.signin.runners["brightspace"] = browser_runner(page)
    donna.signin.needed("me", "brightspace", request="grades?")
    new_text(donna, "me", 0)
    fake_llm.reply = "mozy's, 5 min walk"
    donna.io.say("me", "wait what's a good lunch spot rn")
    assert donna.poll_person("me") == 1
    assert "Brightspace: waiting for their code" in fake_llm.runs[0]["prompt"]
    donna.io.say("me", "nvm")                        # cancels the sign-in
    donna.poll_person("me")
    assert donna.signin.wait("me", "brightspace") == "failed"
    assert "Dropped the Brightspace sign-in" in donna.io.texts("me")[-1]


# ------------------------------------------------------------ Graph + Google

class FakeHTTP:
    def __init__(self, token_replies):
        self.token_replies = list(token_replies)
        self.posts = []

    def post(self, url, data=None, timeout=0, **kw):
        self.posts.append((url, dict(data or {})))
        if url.endswith("/devicecode"):
            body = {"device_code": "DEV", "user_code": "AB12-CD34",
                    "verification_uri": "https://microsoft.com/devicelogin",
                    "interval": 0, "expires_in": 60}
        else:
            body = self.token_replies.pop(0)
        return types.SimpleNamespace(json=lambda: body)


def test_outlook_device_code_by_text(donna, fake_llm, monkeypatch):
    from donna import _cap_msgraph as ms
    fast(donna)
    http = FakeHTTP([{"error": "authorization_pending"},
                     {"access_token": "AT", "refresh_token": "RT",
                      "expires_in": 3600}])
    donna.signin.runners["outlook"] = lambda m, f: signin.run_graph(
        m, f, http=http, sleep=lambda s: None)
    fake_llm.reply = "ok I'm in. 2 unread from Prof. Liu"
    donna.signin.needed("alex", "outlook", request="Mail from prof?")
    ask = new_text(donna, "alex", 0)
    assert "https://microsoft.com/devicelogin" in ask and "AB12-CD34" in ask
    assert donna.signin.wait("alex", "outlook") == "done"
    assert ms.has_token("alex")
    assert new_text(donna, "alex", 1).startswith("ok I'm in")


def test_graph_401_starts_the_sign_in(donna, monkeypatch):
    from donna import _cap_msgraph as ms
    started = []
    monkeypatch.setattr(donna.signin, "needed",
                        lambda pid, svc, request="", detail="":
                        started.append((pid, svc)) or "SIGNED OUT: Outlook")

    def expired(person_id, **_):
        raise ms.GraphAuthError("Outlook token rejected; run the login again.")
    monkeypatch.setitem(capabilities.TOOLS, "email_list", (expired, "", {}))
    assert capabilities.call("alex", "email_list", {}) == "SIGNED OUT: Outlook"
    assert started == [("alex", "outlook")]


def test_google_link_pasted_back(donna, fake_llm, monkeypatch, tmp_path):
    import json
    from donna import _cap_google as g
    fast(donna)
    client = tmp_path / "google_client.json"
    client.write_text(json.dumps({"installed": {"client_id": "cid",
                                                "client_secret": "sec"}}))
    monkeypatch.setenv("DONNA_GOOGLE_CLIENT", str(client))
    http = FakeHTTP([{"access_token": "AT", "refresh_token": "RT",
                      "expires_in": 3600}])
    donna.signin.runners["google"] = lambda m, f: signin.run_google(
        m, f, http=http)
    fake_llm.reply = "ok I'm in — dentist at 3"
    donna.signin.needed("me", "google", request="what's on my cal today")
    ask = new_text(donna, "me", 0)
    assert "accounts.google.com" in ask and "code_challenge" in ask
    state = ask.split("state=")[1].split("&")[0]
    donna.io.say("me", "http://127.0.0.1:8765/?state=WRONG&code=4/0abcdefghijkl")
    donna.poll_person("me")
    assert "didn't work" in new_text(donna, "me", 1)
    donna.io.say("me", f"http://127.0.0.1:8765/?state={state}&code=4/0abcdefghijkl&scope=x")
    donna.poll_person("me")
    assert donna.signin.wait("me", "google") == "done"
    assert g.has_token("me")
    exchange = http.posts[-1][1]
    assert exchange["code"] == "4/0abcdefghijkl" and exchange["code_verifier"]
    assert new_text(donna, "me", 2).startswith("ok I'm in")


def test_google_without_a_client_file_says_it_needs_the_mac(
        donna, monkeypatch, tmp_path):
    fast(donna)
    monkeypatch.setenv("DONNA_GOOGLE_CLIENT", str(tmp_path / "missing.json"))
    donna.signin.needed("me", "google", request="cal?")
    assert donna.signin.wait("me", "google") == "failed"
    assert "needs a minute at the Mac" in donna.io.texts("me")[-1]


def test_proactive_check_only_for_connected_services(donna, monkeypatch):
    from donna import _cap_google as g
    from donna import _cap_msgraph as ms
    monkeypatch.setattr(ms, "has_token", lambda pid: pid == "alex")
    monkeypatch.setattr(g, "has_token", lambda pid: False)

    def refresh_fails(pid, http=None):
        raise ms.GraphAuthError("Outlook sign-in expired (invalid_grant)")
    monkeypatch.setattr(ms, "access_token", refresh_fails)
    started = []
    monkeypatch.setattr(donna.signin, "needed",
                        lambda pid, svc, request="", detail="":
                        started.append((pid, svc)) or "")
    assert donna.signin_tick(now=10 ** 10) == [("alex", "outlook")]
    assert started == [("alex", "outlook")]
    assert donna.signin_tick(now=10 ** 10 + 60) == []       # not again soon


def test_one_reminder_while_waiting_then_give_up(donna, fake_llm):
    fast(donna)
    donna.signin.waits["code"] = 1.2
    donna.signin.remind_after = 0.4
    donna.signin.creds.set("me", "samp", "hunter2!")
    donna.signin.runners["brightspace"] = browser_runner(FakeSSOPage())
    donna.signin.needed("me", "brightspace", request="grades?")
    assert donna.signin.wait("me", "brightspace") == "failed"
    texts = donna.io.texts("me")
    assert len(texts) == 3
    assert "Still need that code" in texts[1] and "timed out" in texts[2]


def test_never_connected_account_isnt_set_up_for_a_side_lookup(donna):
    fast(donna)
    started = []
    donna.signin.runners["brightspace"] = lambda m, f: started.append(f) or True
    out = donna.signin.needed("alex", "brightspace",
                              request="Anything new from Liu.")
    assert "isn't connected for them yet" in out and "sign_in" in out
    assert started == [] and donna.io.texts("alex") == []
    # Asked about it (or said yes via the sign_in tool): set up by text.
    from donna import tools
    import asyncio
    donna._current["alex"] = "Yes, hook it up."
    ts = {t.name: t for t in tools.build(donna, "alex")}
    got = asyncio.run(ts["sign_in"].handler({"service": "brightspace"}))
    assert got["content"][0]["text"].startswith("SIGNED OUT")
    assert donna.signin.wait("alex", "brightspace") == "done"
    assert len(started) == 1


def test_previously_connected_account_signs_in_by_itself(donna, tmp_path):
    fast(donna)
    donna.signin._ever = lambda pid, svc: True
    gate = threading.Event()
    donna.signin.runners["outlook"] = lambda m, f: gate.wait(5)
    out = donna.signin.needed("alex", "outlook", request="Anything new from Liu.")
    assert out.startswith("SIGNED OUT") and "<silent>" in out
    gate.set()
    donna.signin.wait("alex", "outlook")


def test_done_right_after_the_sign_in_isnt_a_new_turn(donna, fake_llm):
    fast(donna)
    donna.signin.runners["outlook"] = lambda m, f: True
    fake_llm.reply = "In. One email from Liu: Lab 4 posted."
    donna.signin.needed("alex", "outlook", request="Any mail from prof.")
    assert donna.signin.wait("alex", "outlook") == "done"
    assert wait_for(lambda: len(fake_llm.runs) == 1)
    donna.io.say("alex", "Done.")
    assert donna.poll_person("alex") == 0          # swallowed
    assert len(fake_llm.runs) == 1
    fake_llm.reply = "Tomorrow 9am standup."
    donna.io.say("alex", "What's on tomorrow.")
    assert donna.poll_person("alex") == 1


def test_terse_texters_get_terse_sign_in_texts():
    terse = {"n": 6, "words": 18}
    s = signin.voice(terse, signin.template(terse, "code"), label="Outlook")
    assert s == "Signing into Outlook. Code?"
    chatty = {"n": 6, "words": 60}
    assert "verification code" in signin.template(chatty, "code")
