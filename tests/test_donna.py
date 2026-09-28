"""Donna core: routing, memory, style, approvals, loop protection, the lock.

Nothing real is touched: Messages is donna.messages.FakeIO (in memory),
Claude is a fake donna.llm.run / llm.text, osascript is blocked by conftest,
and Donna's data lives in a temporary folder.
"""
import asyncio
import json
import os
import plistlib
import time
import types

import pytest

from donna import (brain, daemon, kb as kbmod, launchd, llm, lock, persons,
                   reflect, settings as settingsmod, style, tools)
from donna.messages import FakeIO


class FakeLLM:
    """llm.run / llm.text by prompt; records every call."""

    def __init__(self):
        self.runs = []
        self.texts = []
        self.reply = "on it"
        self.text_reply = "{}"
        self.error = None

    def run(self, prompt, system, **kw):
        self.runs.append({"prompt": prompt, "system": system, **kw})
        if self.error:
            return llm.Result(error=self.error)
        reply = self.reply(prompt) if callable(self.reply) else self.reply
        return llm.Result(text=reply, cost_usd=0.001)

    def text(self, prompt, system, model="", timeout=0, **kw):
        self.texts.append({"prompt": prompt, "system": system, **kw})
        out = self.text_reply
        return out(prompt, system) if callable(out) else out


@pytest.fixture
def fake_llm(monkeypatch):
    f = FakeLLM()
    monkeypatch.setattr(llm, "run", f.run)
    monkeypatch.setattr(llm, "text", f.text)
    return f


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "donna"))
    monkeypatch.setenv("DONNA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    return str(tmp_path / "donna")


@pytest.fixture
def donna(root, fake_llm):
    io = FakeIO()
    d = daemon.Donna(io=io, root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    for pid in persons.IDS:
        d.poll_person(pid)              # first look: cursor at "now"
    yield d
    d.shutdown()


# ------------------------------------------------------------ routing

def test_sams_message_gets_one_turn_and_a_reply(donna, fake_llm):
    fake_llm.reply = "Sushi Hana on King, 4 min walk 🍣\n\nWant me to book?"
    donna.io.say("me", "what lunch places are near me")
    assert donna.poll_person("me") == 1
    assert donna.io.texts("me") == ["Sushi Hana on King, 4 min walk 🍣",
                                    "Want me to book?"]
    [run] = fake_llm.runs
    assert "what lunch places are near me" in run["prompt"]
    assert "Sam" in run["system"] and "Donna Paulsen" in run["system"]
    assert run["model"] == donna.settings.chat_model
    k = donna.kb("me")
    assert [m["role"] for m in k.recent(5)] == ["user", "donna", "donna"]


def test_every_message_from_alex_is_for_donna(donna, fake_llm):
    fake_llm.reply = "tmrw 9am"
    donna.io.say("alex", "when's my standup")
    assert donna.poll_person("alex") == 1
    assert donna.io.texts("alex") == ["tmrw 9am"]
    assert donna.io.texts("me") == []


def test_own_outgoing_rows_strangers_and_echoes_are_ignored(donna, fake_llm):
    donna.io.say("me", "Donna's own text", from_me=True)
    donna.io.say("me", "hi from a stranger", sender="+15559990000")
    donna.send("me", "I sent this earlier")
    donna.io.say("me", "I sent this earlier")     # own text, from the handle
    assert donna.poll_person("me") == 0
    assert fake_llm.runs == []


def test_history_before_the_first_look_is_never_read(root, fake_llm):
    io = FakeIO()
    io.say("me", "old message from last year")
    d = daemon.Donna(io=io, root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    assert d.poll_person("me") == 0       # sets the cursor
    assert d.poll_person("me") == 0
    assert fake_llm.runs == []


def test_a_burst_is_one_turn_and_a_double_stored_text_is_read_once(
        donna, fake_llm):
    now = time.time()
    donna.io.say("me", "also", when=now)
    donna.io.say("me", "can you check my calendar", when=now + 1)
    donna.io.say("me", "can you check my calendar", when=now + 2)
    assert donna.poll_person("me") == 2
    assert len(fake_llm.runs) == 1
    prompt = fake_llm.runs[0]["prompt"]
    assert "New messages from Sam" in prompt
    assert prompt.count("can you check my calendar") == 1


def test_donna_never_answers_herself(donna, fake_llm):
    fake_llm.reply = "done"
    donna.io.say("me", "thanks")
    donna.poll_person("me")
    for _ in range(3):                    # her reply is now in the chat
        assert donna.poll_person("me") == 0
    assert len(fake_llm.runs) == 1


def test_silence_and_a_failed_turn(donna, fake_llm):
    fake_llm.reply = "<silent>"
    donna.io.say("me", "ok")
    donna.poll_person("me")
    assert donna.io.texts("me") == []
    fake_llm.error = "boom"
    donna.io.say("me", "hello?")
    donna.poll_person("me")
    donna.io.say("me", "hello??")
    donna.poll_person("me")
    assert donna.io.texts("me") == [daemon.FALLBACK]   # once, not per message


def test_runaway_guard_caps_texts(donna):
    for i in range(daemon.RUNAWAY_TEXTS + 5):
        donna.send("alex", f"text {i}")
    assert len(donna.io.texts("alex")) == daemon.RUNAWAY_TEXTS


# ------------------------------------------------------------ AJAP first

def test_ajap_codes_still_go_to_ajap(tmp_path, root, fake_llm, monkeypatch):
    from ajap import claudecode, replies
    from ajap.config import AppConfig
    from ajap.db import Store
    from .test_replies import waiting

    monkeypatch.setattr(claudecode, "available", lambda: True)
    monkeypatch.setattr(claudecode, "run_text", lambda *a, **k: json.dumps(
        {"actions": [{"type": "unrelated"}], "clarify": ""}))
    cfg = AppConfig(person_id="me", data_dir=str(tmp_path / "me"),
                    review_base_url="http://x", use_local_ai=False)
    store = Store.for_config(cfg)
    row = waiting(store)
    replies._update(store, row["id"], suggestion="Job board", suggested=1)
    replies._mark_sent(store, dict(row), time.time() - 60)
    store.close()

    io = FakeIO()
    d = daemon.Donna(io=io, root=root, use_ajap=True,
                     capabilities=types.SimpleNamespace())
    d._ajap_cfgs = {"me": cfg, "alex": None}
    d.poll_person("me")
    io.say("me", f"Q{row['id']} ok")
    assert d.poll_person("me") == 0          # AJAP took it, not Donna
    assert fake_llm.runs == []
    check = Store.for_config(cfg)
    assert check.qa_lookup("How did you hear about us?") == "Job board"
    check.close()
    # Something else, with the item still pending, goes to Donna.
    fake_llm.reply = "sure"
    io.say("me", "what's the weather tomorrow")
    assert d.poll_person("me") == 1
    assert len(fake_llm.runs) == 1

    d.shutdown()


# ------------------------------------------------------------ knowledge base

def test_kb_persists_and_searches_per_person(root):
    me = kbmod.KnowledgeBase("me", root)
    me.add_message("user", "my advisor is Dr. Patel, we meet thursdays 3pm")
    me.append_note("school", "Advisor: Dr. Patel, meets Thursdays 3pm")
    me.close()
    again = kbmod.KnowledgeBase("me", root)
    assert again.search_messages("when do I meet my advisor?")
    assert "Patel" in again.read_note("school")
    assert "school" in again.index_text()
    assert any("Patel" in h["snippet"] for h in again.search_docs("advisor"))
    alex = kbmod.KnowledgeBase("alex", root)
    assert alex.search_messages("advisor Patel") == []
    assert alex.search_docs("advisor Patel") == []
    assert alex.topics() == []


def test_context_has_notes_summary_older_matches_and_recent(donna):
    k = donna.kb("me")
    k.add_message("user", "the capstone demo is on Oct 14", ts=time.time() - 9e5)
    for i in range(40):
        k.add_message("user", f"filler {i}")
    k.append_note("school", "ENGR 498 capstone demo Oct 14")
    k.add_summary("Talked about capstone planning.", 5)
    new = [{"id": k.add_message("user", "when's the capstone demo again"),
            "ts": time.time(), "text": "when's the capstone demo again"}]
    ctx = brain.build_context(donna, "me", new)
    assert "ENGR 498 capstone demo Oct 14" in ctx
    assert "Talked about capstone planning." in ctx
    assert "EARLIER MESSAGES" in ctx and "the capstone demo is on Oct 14" in ctx
    assert "filler 39" in ctx and "when's the capstone demo again" not in ctx


def test_reminder_and_notes_files_are_indexed(donna):
    ws = persons.get("me").workspace
    os.makedirs(ws, exist_ok=True)
    with open(os.path.join(ws, "reminders.txt"), "w") as fh:
        fh.write("[ ] r1 | due 2026-10-01 09:00 | Pay tuition installment\n")
    donna._kbs.clear()
    hits = donna.kb("me").search_docs("tuition")
    assert hits and hits[0]["title"] == "reminders.txt"
    assert donna.kb("alex").search_docs("tuition") == []


def test_memory_tools(donna):
    ts = {t.name: t for t in tools.build(donna, "me")}
    run = lambda name, args: asyncio.run(ts[name].handler(args))  # noqa: E731
    run("memory_write", {"topic": "Preferences", "content": "Oat milk latte"})
    assert "Oat milk" in donna.kb("me").read_note("preferences")
    got = run("memory_search", {"query": "latte"})
    assert "Oat milk" in got["content"][0]["text"]
    assert "Oat milk" in run("memory_read", {"topic": "preferences"}
                             )["content"][0]["text"]
    assert donna.kb("alex").topics() == []


def test_reflect_writes_notes_and_summary(donna, fake_llm):
    k = donna.kb("alex")
    k.add_message("user", "my sister maya lands sat 6pm, pick her up")
    k.add_message("donna", "noted")
    fake_llm.text_reply = json.dumps({
        "notes": {"people": "# people\n- (2026-09-28) Sister: Maya"},
        "summary": "Alex's sister Maya arrives Saturday 6pm."})
    got = reflect.reflect(k, "m")
    assert got["topics"] == ["people"]
    assert "Maya" in k.read_note("people")
    assert "Maya" in k.latest_summary()["text"]
    assert "pick her up" in fake_llm.texts[0]["prompt"]
    # Nothing new: no Claude call.
    assert reflect.reflect(k, "m") == {"topics": [], "summary": False}
    assert len(fake_llm.texts) == 1
    assert donna.kb("me").topics() == []


def test_reflect_is_due_when_quiet_or_piled_up(donna):
    k = donna.kb("me")
    s = donna.settings
    k.add_message("user", "hi", ts=time.time())
    assert not reflect.due(k, s)
    assert reflect.due(k, s, now=time.time() + s.reflect_quiet_secs + 1)
    for i in range(s.reflect_every_msgs):
        k.add_message("user", f"m{i}")
    assert reflect.due(k, s)


# ------------------------------------------------------------ style

def test_different_texters_get_different_style_guides():
    sam = {}
    for t in ["omg yes 😭😭 that's so good", "wait lol can u check rn 💀",
              "yesss thank uuu 🥹✨", "ok but like what time 😭",
              "lmaooo no way 😂", "pls remind me tmrw 🙏"]:
        sam = style.update(sam, t)
    alex = {}
    for t in ["ok", "When is it.", "Send it.", "No.", "Tomorrow 9.", "Fine."]:
        alex = style.update(alex, t)
    g1, g2 = style.guide_from_stats(sam), style.guide_from_stats(alex)
    assert g1 != g2
    assert "emojis a lot" in g1 and "😭" in g1
    assert "Don't use them" in g2 and "terse" in g2.lower()


def test_style_refines_with_claude_now_and_then(donna, fake_llm):
    fake_llm.text_reply = "Short, lowercase, lots of 😭."
    k = donna.kb("me")
    donna.settings.style_refine_every = 5
    for i in range(5):
        k.add_message("user", f"omg {i} 😭")
        style.observe(k, f"omg {i} 😭")
        style.maybe_refine(k, donna.settings)
    assert len(fake_llm.texts) == 1
    assert fake_llm.texts[0]["effort"] == "low"         # job_effort["style"]
    assert style.guide(k).startswith("Short, lowercase")
    assert "Short, lowercase" in brain.system_prompt("me", k)


# ------------------------------------------------------------ approvals

def test_approval_flow_gates_spending(donna, fake_llm):
    k = donna.kb("me")
    ts = {t.name: t for t in tools.build(donna, "me")}
    hook = brain.make_gate_hook(donna, "me")
    call = {"tool_name": "mcp__caps__purchase_item", "tool_input": {}}
    denied = asyncio.run(hook(call, "t1", None))
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    out = asyncio.run(ts["request_approval"].handler(
        {"kind": "spend", "summary": "Notion Plus, $12/mo"}))
    assert "me-1" in out["content"][0]["text"]
    ctx = brain.build_context(donna, "me", [])
    assert "approval me-1 (spend): Notion Plus" in ctx
    asyncio.run(ts["resolve_approval"].handler(
        {"approval_id": "me-1", "approved": True}))
    assert asyncio.run(hook(call, "t2", None)) == {}          # once
    again = asyncio.run(hook(call, "t3", None))
    assert again["hookSpecificOutput"]["permissionDecision"] == "deny"
    # Alex cannot resolve Sam's approval.
    assert "No approval" in tools.resolve_approval(donna, "alex", "me-1", True)
    # Ordinary tools and drafts are never gated.
    assert brain.gate_kind("mcp__caps__draft_email", {}, ["send_email"]) is None
    assert brain.gate_kind("mcp__caps__send_email", {}, ["send_email"]) == "send"


class FakeTasks:
    def __init__(self):
        self.started, self.resolved = [], []

    def start_task(self, person_id, kind, brief, workspace, context,
                   size="small"):
        self.started.append((person_id, kind, brief, workspace))
        self.sizes = getattr(self, "sizes", []) + [size]
        return "t1"

    def status(self, person_id, task_id=None):
        return [{"id": "t1", "state": "running", "brief": "deck"}] \
            if person_id == "me" else []

    def resolve_approval(self, approval_id, approved, note=""):
        self.resolved.append((approval_id, approved, note))

    def reply(self, *a):
        pass

    def cancel(self, *a):
        pass

    def shutdown(self):
        pass


def test_task_approvals_go_back_to_the_task(donna, fake_llm):
    donna.tasks = FakeTasks()
    fake_llm.reply = "Before I send the deck to Prof. Lee — ok?"
    aid = donna.task_request_approval("me", "t1", "send_email",
                                      "email the deck to Prof. Lee")
    assert aid == "me-1"
    for _ in range(50):
        if donna.io.texts("me"):
            break
        time.sleep(0.02)
    assert donna.io.texts("me") == ["Before I send the deck to Prof. Lee — ok?"]
    assert "approval me-1" in fake_llm.runs[0]["prompt"]
    msg = tools.resolve_approval(donna, "me", "me-1", True, "go")
    assert "passed to the background task" in msg
    assert donna.tasks.resolved == [("me-1", True, "go")]
    assert donna.kb("me").approval(1)["state"] == "used"
    assert "state: running" in brain.build_context(donna, "me", [])


def test_start_task_tool(donna):
    donna.tasks = FakeTasks()
    ts = {t.name: t for t in tools.build(donna, "alex")}
    out = asyncio.run(ts["start_task"].handler(
        {"kind": "deck", "brief": "10-slide pitch deck for the robotics club"}))
    assert "t1" in out["content"][0]["text"]
    [(pid, kind, brief, ws)] = donna.tasks.started
    assert (pid, kind) == ("alex", "deck") and ws.endswith("Alex")


# ------------------------------------------------------------ proactive

def test_due_reminders_are_texted_once(donna, fake_llm):
    fake_llm.reply = "heads up — tuition's due today"
    calls = []

    def due(pid, now):
        calls.append(pid)
        return [{"id": "r1", "text": "Pay tuition", "due": "2026-10-01"}] \
            if pid == "me" else []
    donna._caps = types.SimpleNamespace(due_reminders=due)
    assert donna.reminders_tick("me") == 1
    assert donna.reminders_tick("me") == 0
    assert donna.reminders_tick("alex") == 0
    assert donna.io.texts("me") == ["heads up — tuition's due today"]
    assert "Pay tuition" in fake_llm.runs[0]["prompt"]


def test_daily_brief_off_means_no_turn(donna, fake_llm):
    donna.settings.daily_brief = False
    assert donna.daily_brief_tick("me") is False
    assert fake_llm.runs == []


# ------------------------------------------------------------ output shape

def test_split_reply():
    assert brain.split_reply("<silent>") == []
    assert brain.split_reply("**Done.** Booked for 7") == ["Done. Booked for 7"]
    assert brain.split_reply("a\n\nb\n\nc\n\nd") == ["a", "b", "c\nd"]
    assert brain.split_reply("As an AI, I can't. Sure thing") == ["Sure thing"]


# ------------------------------------------------------------ lock & launchd

def test_single_owner_lock(root):
    first = lock.OwnerLock(root)
    assert first.acquire()
    assert lock.daemon_running(root)
    assert lock.owner_pid(root) == os.getpid()
    assert not lock.OwnerLock(root).acquire()
    first.release()
    assert not lock.daemon_running(root)


def test_the_app_defers_messages_to_the_daemon(root):
    from ajap import controller
    assert controller._donna_owns_messages() is False
    held = lock.OwnerLock()
    assert held.acquire()
    try:
        assert controller._donna_owns_messages() is True
    finally:
        held.release()


def test_daemon_run_refuses_a_second_owner(root):
    held = lock.OwnerLock(root)
    assert held.acquire()
    try:
        assert daemon.run(root) == 1
    finally:
        held.release()


def test_launchd_plist_is_written_without_loading(tmp_path, root):
    path = str(tmp_path / "agent.plist")
    assert launchd.install(load=False, path=path) == path
    with open(path, "rb") as fh:
        data = plistlib.load(fh)
    assert data["Label"] == launchd.LABEL and data["KeepAlive"] is True
    assert data["ProgramArguments"][-3:] == ["-m", "donna", "run"]
    assert data["StandardErrorPath"].startswith(root)
    assert launchd.uninstall(unload=False, path=path)


def test_settings_roundtrip(root):
    s = settingsmod.Settings.load(root)
    s.chat_model = "claude-opus-5-5"
    s.save(root)
    assert settingsmod.Settings.load(root).chat_model == "claude-opus-5-5"


def test_api_key_is_stripped(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    llm.strip_api_env()
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_actions_are_logged_and_a_gated_action_is_never_repeated(donna):
    k = donna.kb("me")
    gate = brain.make_gate_hook(donna, "me")
    after = brain.make_action_hook(donna, "me")
    call = {"tool_name": "mcp__caps__send_email",
            "tool_input": {"to": "rpatel@example.edu", "subject": "late"}}
    n = k.add_approval("send", "email Dr. Patel I'm late")
    k.set_approval(n, "approved")
    assert asyncio.run(gate(call, "t1", None)) == {}
    asyncio.run(after(dict(call, tool_response=[{"type": "text",
                                                 "text": "Sent (id m7)."}]),
                      "t1", None))
    assert "Donna did: send_email(to=rpatel@example.edu" in \
        k.recent(1)[0]["text"]
    assert k.recent(1)[0]["text"].endswith("-> Sent (id m7).")
    assert "(log): Donna did: send_email" in brain.build_context(donna, "me", [])
    # A second yes for the same email: refused as already done.
    n = k.add_approval("send", "email Dr. Patel I'm late")
    k.set_approval(n, "approved")
    out = asyncio.run(gate(call, "t2", None))
    assert "Already done" in out["hookSpecificOutput"][
        "permissionDecisionReason"]
    # Unless they clearly asked for another one.
    n = k.add_approval("send", "send it again to Dr. Patel")
    k.set_approval(n, "approved")
    assert asyncio.run(gate(call, "t3", None)) == {}
    # Lookups are not logged.
    asyncio.run(after({"tool_name": "mcp__donna__memory_search",
                       "tool_input": {"query": "x"}}, "t4", None))
    assert "memory_search" not in k.recent(1)[0]["text"]


def test_real_capability_names_are_gated(donna):
    from donna import capabilities as caps
    g = [x.lower() for x in donna.settings.gated_tools]
    assert brain.gate_kind("mcp__donna__send_email_draft", {"draft_id": "d1"},
                           g, caps) == "send"
    assert brain.gate_kind("mcp__donna__create_event",
                           {"title": "x", "attendees": ["a@b.c"]}, g,
                           caps) == "send"
    assert brain.gate_kind("mcp__donna__create_event", {"title": "x"}, g,
                           caps) is None
    assert brain.gate_kind("mcp__donna__email_draft", {"to": ["a@b.c"]}, g,
                           caps) is None
    assert brain.gate_kind("mcp__donna__start_task", {}, g, caps) is None
    # Two different drafts are two different actions.
    assert brain._action_key("send", {"draft_id": "d1"}) != \
        brain._action_key("send", {"draft_id": "d2"})


# ------------------------------------------------------------ integration wiring

def test_the_real_task_manager_gets_handles_and_capability_tools(
        donna, monkeypatch):
    from donna import tasks as tmod
    got = {}

    class Spy:
        def __init__(self, data_dir, notify, approve, **kw):
            got.update(kw, notify=notify, approve=approve)

        def shutdown(self):
            pass
    monkeypatch.setattr(tmod, "TaskManager", Spy)
    donna.tasks = None
    from donna import capabilities
    donna._caps = capabilities
    assert isinstance(donna._make_tasks(), Spy)
    assert got["self_handles"] == {"me": ["+15550000001"],
                                   "alex": ["+15550000002"]}
    server = got["capability_tools"]("alex")
    assert server["type"] == "sdk" and server["name"] == "donna"
    names = {t.name for t in capabilities.tools("alex")}
    assert {"send_email_draft", "create_event", "add_reminder"} <= names
    assert got["notify"] == donna.task_notify
    assert got["approve"] == donna.task_request_approval


def test_task_news_is_texted_in_donnas_voice(donna, fake_llm):
    fake_llm.reply = "your study-spot writeup's done 📚 top pick: Main Library"
    donna.task_notify("me", "Top 3: Main Library, North Library, East Hall. /Users/x/report.pdf")
    for _ in range(100):
        if donna.io.texts("me"):
            break
        time.sleep(0.02)
    assert donna.io.texts("me") == ["your study-spot writeup's done 📚 top pick: Main Library"]
    prompt = fake_llm.runs[0]["prompt"]
    assert "Main Library, North Library, East Hall" in prompt and "send_file" in prompt
    # If the brain fails, the task's own words go out as they are.
    fake_llm.error = "boom"
    donna.task_notify("alex", "Packing list emailed to Maya.")
    for _ in range(100):
        if donna.io.texts("alex"):
            break
        time.sleep(0.02)
    assert donna.io.texts("alex") == ["Packing list emailed to Maya."]


def test_invites_to_others_are_gated_in_chat(donna):
    from donna import capabilities
    gated = [g.lower() for g in donna.settings.gated_tools]
    assert "send_invite" in gated
    assert brain.gate_kind("mcp__donna__create_event",
                           {"title": "x", "attendees": ["a@b.c"]}, gated,
                           capabilities) == "send"
    assert brain.gate_kind("mcp__donna__create_event", {"title": "x"},
                           gated, capabilities) is None
    assert brain.gate_kind("mcp__donna__send_email_draft", {"draft_id": "d"},
                           gated, capabilities) == "send"
    assert brain.gate_kind("mcp__donna__email_draft", {"body": "x"},
                           gated, capabilities) is None


def test_offers_are_remembered_across_restarts(root, fake_llm):
    fake_llm.reply = "done ✅\n\nwant me to set a reminder before each one?"
    io = FakeIO()
    d = daemon.Donna(io=io, root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    d.poll_person("me")
    io.say("me", "my advisor meeting is thursdays 3pm")
    d.poll_person("me")
    d.shutdown()
    d2 = daemon.Donna(io=io, root=root, use_ajap=False,
                      capabilities=types.SimpleNamespace())
    ctx = brain.build_context(d2, "me", [])
    assert "OFFERS YOU ALREADY MADE" in ctx
    assert "want me to set a reminder before each one?" in ctx
    assert "Never repeat an offer" in brain.system_prompt("me", d2.kb("me"))
    d2.shutdown()
    assert brain.find_offers("Handled. You're welcome.") == []
    assert brain.find_offers("Should I book it?") == ["Should I book it?"]


def test_start_task_passes_the_size(donna):
    donna.tasks = FakeTasks()
    ts = {t.name: t for t in tools.build(donna, "me")}
    asyncio.run(ts["start_task"].handler({"kind": "research", "brief": "x"}))
    asyncio.run(ts["start_task"].handler({"kind": "research", "brief": "y",
                                          "size": "large"}))
    assert donna.tasks.sizes == ["small", "large"]


def test_cli_login_forwards_and_install_dry_run(tmp_path, root, monkeypatch,
                                                capsys):
    from donna import __main__ as cli, _cap_login
    seen = []
    monkeypatch.setattr(_cap_login, "main", lambda argv: seen.append(argv) or 0)
    assert cli.main(["login", "outlook", "--person", "alex"]) == 0
    assert seen == [["outlook", "--person", "alex"]]
    loaded = []
    from donna import launchagents
    monkeypatch.setattr(launchagents, "_launchctl", lambda *a: loaded.append(a) or (0, ""))
    path = str(tmp_path / "donna.plist")
    assert cli.main(["install", "--dry-run", "--plist", path]) == 0
    assert loaded == []
    with open(path, "rb") as fh:
        data = plistlib.load(fh)
    assert data["ProgramArguments"][1:] == ["-m", "donna", "run"]
    assert "written (not loaded)" in capsys.readouterr().out
    monkeypatch.setattr(launchd, "status", lambda: {"installed": False,
                                                    "loaded": False})
    assert cli.main(["status"]) == 0


def test_websearch_sources_block_is_not_texted():
    assert brain.split_reply(
        "the cafe at the library, right in the building 😊\n\nSources:\n"
        "- [Science Hall](https://cs.example.edu/x)\n- https://dining.example.edu") \
        == ["the cafe at the library, right in the building 😊"]
    assert brain.split_reply("Sources: my notes") == ["Sources: my notes"]


def test_local_links_and_paths_are_never_texted():
    out = brain.split_reply("live at https://sam.github.io/x (local copy "
                            "http://localhost:8000/ and /Users/me/Donna/a.md)")
    assert out and "localhost" not in out[0] and "/Users/" not in out[0]
    assert "https://sam.github.io/x" in out[0]
    system = brain.system_prompt("me", kbmod.KnowledgeBase("me"))
    assert "send_document" in system and "localhost" in system


def test_send_document_makes_a_pdf_and_attaches_it(donna, monkeypatch):
    made = []

    def fake_pdf(md):
        made.append(open(md).read())
        pdf = md[:-3] + ".pdf"
        open(pdf, "w").write("%PDF")
        return pdf
    monkeypatch.setattr(tools, "to_pdf", fake_pdf)
    ts = {t.name: t for t in tools.build(donna, "me")}
    out = asyncio.run(ts["send_document"].handler(
        {"title": "Quiet study spots", "markdown": "- Main Library\n- North Library"}))
    assert "quiet_study_spots.pdf" in out["content"][0]["text"]
    [(pid, path)] = donna.io.files
    assert pid == "me" and path.endswith("docs/quiet_study_spots.pdf")
    assert made[0].startswith("# Quiet study spots")


def test_task_approval_quotes_the_draft(donna, fake_llm):
    fake_llm.reply = "Send Maya the packing list? It's: ..."
    donna._caps = types.SimpleNamespace(
        call=lambda pid, name, args: "To: maya@x.com\nSubject: Packing\n\nBring layers."
        if name == "email_read" and args["id"] == "d2" else "no")
    donna.task_request_approval("alex", "t9", "send", "send_email_draft: d2")
    row = donna.kb("alex").approvals("pending")[0]
    assert "Bring layers." in row["summary"]
    for _ in range(200):                  # the ask is texted in the background
        if donna.io.texts("alex"):
            break
        time.sleep(0.02)
    assert "Bring layers." in fake_llm.runs[0]["prompt"]
