"""Every AJAP endpoint by text (donna/ajap_ops.py, donna/_ajap_tools.py),
the batch review cycle (ajap_host), history -> PDF, archive / delete.

The stack is the real one — AjapHost -> Crew -> HostedController on each
person's own database — with the browser patched out and a scripted bridge
(pipeline_fakes) standing in for the extension: every job it fills stops at
Submit and waits for approval (manual mode). Nothing is texted: the hub
records what Donna would have sent.
"""
import asyncio
import json
import os
import re
import time
import types

import pytest

from ajap import packet, people
from ajap.config import AppConfig
from donna import _ajap_tools, ajap_host, ajap_ops, brain, kb as kbmod

from .pipeline_fakes import URL, listing
from .test_donna_ajap_host import (OkBridge, _closing, _patch_browser,
                                   _queue, _wait)


class Hub:
    def __init__(self, root):
        self.root = root
        self.kbs, self.sent, self.files, self.events = {}, [], [], []

    def kb(self, pid):
        if pid not in self.kbs:
            self.kbs[pid] = kbmod.KnowledgeBase(pid, self.root)
        return self.kbs[pid]

    def send(self, pid, text):
        self.sent.append((pid, text))
        return True

    def send_file(self, pid, path):
        self.files.append((pid, path))
        return True, ""

    def event(self, pid, event, fallback):
        """A brain event turn; here its fallback text is what goes out."""
        self.events.append((pid, event, fallback))
        self.sent.append((pid, fallback))
        return [fallback]


def _household(tmp_path, **shared):
    base = dict(engine="autofill", enable_autofill_bridge=True,
                page_load_secs=0, autofill_wait_secs=1, use_local_ai=False,
                cover_letter_engine="off", email_enabled=False,
                notify_channel="email", max_per_hour=0, max_per_day=0,
                keep_awake=False, approval_warmup_count=0, watch_mode=False,
                review_enabled=False, auto_poll=False, review_batch_size=0)
    base.update(shared)
    cfg = AppConfig(**base)
    folks = [people.Person("me", name="Sam", data_dir=str(tmp_path / "me"),
                           bridge_port=38995),
             people.Person("alex", name="Alex",
                           data_dir=str(tmp_path / "alex"),
                           bridge_port=38997)]
    for p in folks:
        with _closing(p.store()) as st:
            st.profile_set("first_name", p.name)
    return people.Household(folks, path=str(tmp_path / "people.json"),
                            explicit=True, shared=cfg)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "donna"))
    monkeypatch.setenv("DONNA_WORKSPACE_ROOT", str(tmp_path / "ws"))
    return str(tmp_path / "donna")


def _host(tmp_path, root, monkeypatch, **shared):
    _patch_browser(monkeypatch)
    hub = Hub(root)
    h = ajap_host.AjapHost(
        hub, household=_household(tmp_path, **shared), review_page=False,
        discovery=False,
        bridge_factory=lambda cfg, p: OkBridge(cfg.autofill_port))
    h.hub_ = hub
    return h


@pytest.fixture
def host(tmp_path, root, monkeypatch):
    h = _host(tmp_path, root, monkeypatch)
    yield h
    h.shutdown()
    for k in h.hub_.kbs.values():
        k.close()


def _seed(host, pid="me"):
    """Three jobs: one filled and waiting (a flagged salary answer), one
    parked on a question, one queued."""
    person = host.household.require(pid)
    with _closing(person.store()) as st:
        for lid, url, company, title in (
                ("L0", "https://jobs.lever.co/halberd/0", "Halberd", "SWE"),
                ("L1", "https://jobs.lever.co/rocket/1", "Orbital Works", "GNC"),
                ("L2", "https://jobs.lever.co/acme/2", "Acme", "Robotics")):
            st.upsert_listing(listing(lid, url, company=company, title=title),
                              "queued")
        st.set_status("L0", "awaiting_approval")
        st.save_application("L0", review_state="pending", answers=[
            {"label": "Email", "value": "s@x.com", "source": "profile"},
            {"label": "Desired salary", "value": "100k", "source": "model",
             "flagged": True}])
        st.set_status("L1", "needs_review", reason="a question")
        st.add_review_item("L1", "Why do you want to work here?")


def _st(host, pid="me"):
    return _closing(host.household.require(pid).store())


def _record_review_kicks(monkeypatch):
    """approve / request_changes kick the review service, whose thread at
    once submits (or re-fills) the job and moves review_state on — with the
    fake bridge, to 'failed' or back to 'pending'. Record the kick instead,
    so what act() itself recorded is checked without racing that thread.
    The service is exercised end to end by the batch-cycle tests."""
    kicks = []
    monkeypatch.setattr(ajap_host.HostedController, "start_review_service",
                        lambda self: kicks.append(self.cfg.person_id))
    return kicks


# ------------------------------------------------------------ the list

def test_pending_is_a_numbered_list_and_numbers_resolve(host):
    _seed(host)
    text = host.ops.pending("me")
    assert text.splitlines() == [
        "#1 Orbital Works — GNC — stuck on: Why do you want to work here?",
        "#2 Halberd — SWE — check 1 answer (Desired salary)"] or \
        text.splitlines() == [
        "#1 Halberd — SWE — check 1 answer (Desired salary)",
        "#2 Orbital Works — GNC — stuck on: Why do you want to work here?"]
    first = "L0" if text.startswith("#1 Halberd") else "L1"
    assert host.ops.resolve("me", ["1"])[0] == [first]
    assert host.ops.resolve("me", ["halberd", "L2", "nope"]) == (
        ["L0", "L2"], ["nope"])
    # Alex's numbers are his own.
    assert host.ops.pending("alex") == "Nothing is waiting on them."
    assert host.ops.resolve("alex", ["1"]) == ([], ["1"])


def test_packets_edit_approve_skip_delete_archive(host, monkeypatch):
    kicks = _record_review_kicks(monkeypatch)
    _seed(host)
    host.ops.pending("me")
    out = host.ops.send_packets("me", ["Halberd", "Orbital Works"])
    assert re.search(r"Sent the PDF for: #\d Halberd — SWE; #\d Orbital Works "
                     r"— GNC\.", out)
    assert [os.path.basename(p) for _, p in host.hub_.files] == [
        "Halberd - SWE - Review.pdf", "Orbital Works - GNC - Review.pdf"]

    with _st(host) as st:                      # a remembered one stays so
        answers = st.application("L0")["answers"]
        answers[0]["remember"] = True
        st.save_application("L0", answers=answers)
    out = host.ops.edit("me", "halberd", "salary answer", "Negotiable")
    assert "'Desired salary' is now 'Negotiable' (saved" in out
    with _st(host) as st:
        # Saved under its question: refills and later forms use it.
        assert st.qa_lookup("Desired salary") == "Negotiable"
        assert st.application("L0")["answers"][0]["remember"] is True
    # An open question answered the same way.
    out = host.ops.edit("me", "Orbital Works", "why do you want to work here",
                        "The rockets.")
    assert "answered 'Why do you want to work here?'" in out
    assert "carries on when the run starts" in out
    with _st(host) as st:
        ans = {a["label"]: a for a in st.application("L0")["answers"]}
        assert ans["Desired salary"]["value"] == "Negotiable"
        assert ans["Desired salary"]["source"] == "user"
        assert st.qa_lookup("Why do you want to work here?") == \
            "The rockets."

    out = host.ops.act("me", "approve", ["halberd"])
    assert "approved — submitting it now" in out
    assert kicks == ["me"]
    with _st(host) as st:
        assert st.application("L0")["review_state"] == "approved"

    assert "archived" in host.ops.act("me", "archive", ["Orbital Works"])
    with _st(host) as st:
        row = st.get_listing("L1")
        assert row["status"] == "archived" and row["archived_at"]
        assert "L1" not in host.ops.pending_ids(st)
    assert "back as needs_review" in host.ops.act("me", "unarchive",
                                                  ["Orbital Works"])

    assert "deleted" in host.ops.act("me", "delete", ["Orbital Works"])
    with _st(host) as st:
        assert st.get_listing("L1")["status"] == "deleted"
        assert st.application("L1") is None
        assert st.review_items("L1") == []
        # Rediscovery can't queue it again.
        assert st.upsert_listing(listing("new-id", "https://jobs.lever.co/"
                                         "rocket/1"), "queued") is False

    assert "skipped" in host.ops.act("me", "skip", ["Acme"])
    with _st(host) as st:
        assert st.get_listing("L2")["status"] == "skipped"


def test_request_changes_refill_outcome_and_mark_submitted(host, monkeypatch):
    kicks = _record_review_kicks(monkeypatch)
    _seed(host)
    assert "say what to change" in host.ops.act("me", "request_changes",
                                                ["Halberd"])
    assert kicks == []
    assert "revised" in host.ops.act("me", "request_changes", ["Halberd"],
                                     note="shorter")
    assert kicks == ["me"]
    with _st(host) as st:
        app = st.application("L0")
        assert app["review_state"] == "changes_requested"
        assert app["review_note"] == "shorter"
    assert "queued at the front" in host.ops.act("me", "refill", ["Acme"])
    assert "marked as submitted" in host.ops.act("me", "mark_submitted",
                                                 ["Acme"])
    assert "outcome set to interviewing" in host.ops.act(
        "me", "outcome", ["Acme"], outcome="interviewing")
    assert "outcome must be" in host.ops.act("me", "outcome", ["Acme"],
                                             outcome="ghosted")
    assert "archive it" in host.ops.act("me", "delete", ["Acme"])


# ------------------------------------------------------------ history

def test_history_lists_and_a_pick_sends_the_submitted_record(host):
    with _st(host) as st:
        for i, company in enumerate(("Halberd", "Roverly")):
            lid = f"H{i}"
            st.upsert_listing(listing(lid, f"https://jobs.lever.co/h/{i}",
                                      company=company), "queued")
            st.save_application(lid, answers=[{"label": "Email",
                                               "value": "s@x.com"}])
            st.mark_submitted(lid)
            time.sleep(0.01)
        st.set_outcome("H0", "interviewing")
    text = host.ops.history("me")
    lines = text.splitlines()
    assert lines[0] == "2 submitted in all; newest first:"
    assert lines[1].endswith("Roverly — SWE Intern — no word yet")
    assert lines[2].endswith("Halberd — SWE Intern — interviewing")
    out = host.ops.send_packets("me", ["2"])
    assert "Halberd" in out
    path = host.hub_.files[-1][1]
    with open(path, "rb") as fh:
        pdf = fh.read()
    assert b"SUBMITTED" in pdf and b"Submitted:" in pdf
    # Archived: still in history (marked), hidden when asked.
    host.ops.act("me", "archive", ["2"])
    assert "(archived)" in host.ops.history("me")
    assert "Halberd" not in host.ops.history("me", archived=False)
    assert "Halberd" in host.ops.history("me", archived=True)
    with _st(host) as st:
        model = packet.build(host.cfg("me"), st, "H0")
        assert model["archived"] and model["submitted_at"]


# ------------------------------------------------------------ the queue

def test_queue_list_and_edits_are_this_persons_only(host):
    for pid in ("me", "alex"):
        _queue(host.household, pid, "Q1", "https://jobs.lever.co/q/1")
        _queue(host.household, pid, "Q2", "https://jobs.lever.co/q/2")
    text = host.ops.queue("me")
    assert text.startswith("Queue: 2 queued. Next up:")
    assert "Removed from the queue" in host.ops.queue_edit("me", "skip",
                                                           ["Q1"])
    with _st(host) as st:
        assert st.get_listing("Q1")["status"] == "skipped"
    with _st(host, "alex") as st:
        assert st.get_listing("Q1")["status"] == "queued"
    assert "Back in the queue" in host.ops.queue_edit("me", "unskip", ["Q1"])
    assert "Moved to the front" in host.ops.queue_edit("me", "to_front",
                                                       ["Q2"])
    with _st(host) as st:
        assert st.queued_in_order(1, order=host.cfg("me"))[0]["id"] == "Q2"
    out = host.ops.queue_edit("me", "add",
                              url="https://boards.greenhouse.io/x/jobs/9")
    assert out.startswith("Added 1")
    assert "Give me the posting link" in host.ops.queue_edit("me", "add")


def test_find_jobs_runs_in_the_background(host, monkeypatch):
    from ajap import sources
    seen = []

    def poll(self, household, cancel=None):
        seen.append(household.ids)
        return {"me": {"new_queued": 4, "new_filtered": 9, "errors": []}}
    monkeypatch.setattr(sources.Poller, "poll_household", poll)
    done = []
    out = host.ops.find_jobs("me", on_done=done.append)
    assert out.startswith("Searching")
    assert _wait(lambda: done)
    assert seen == [["me"]]
    assert done == ["Job search done: 4 new queued, 9 filtered out."]


# ------------------------------------------------------------ settings etc.

def test_settings_change_by_text(host, tmp_path, monkeypatch):
    from ajap import config
    monkeypatch.setattr(config, "CONFIG_PATH", str(tmp_path / "config.json"))
    host.household.shared_config().write(str(tmp_path / "config.json"))
    reg = tmp_path / "people.json"
    host.household.save(str(reg))
    monkeypatch.setattr(people, "registry_path", lambda: str(reg))
    reloads = []
    monkeypatch.setattr(host, "reload_config", lambda: reloads.append(1))
    reclass = []
    monkeypatch.setattr(host.ops, "reapply_filters",
                        lambda: reclass.append(1) or "Filters re-applied.")

    assert "review_batch_size = 0" in host.ops.settings("me")
    out = host.ops.set_setting("me", "review_batch_size", "10")
    assert out.startswith("review_batch_size: 0 -> 10")
    assert config.AppConfig.load().review_batch_size == 10
    assert host.ops.set_setting("me", "auto_poll", "on").startswith(
        "auto_poll: False -> True")
    out = host.ops.set_setting("me", "exclude_companies", "+Palantir, +Meta")
    assert "Palantir" in out and reclass == [1]
    assert host.ops.set_setting("me", "exclude_companies", "-meta") \
        .endswith("-> ['Palantir']. (Shared: applies to everyone.) "
                  "Filters re-applied.")
    assert "manual or auto" in host.ops.set_setting("me", "submit_mode",
                                                    "yolo")
    assert "isn't a setting" in host.ops.set_setting("me", "smtp_password",
                                                     "x")
    # The inbox's app password can be set by text, and is never echoed back:
    # not when it is set, and not when the settings are listed.
    out = host.ops.set_setting("me", "imap_password", "app-pass-9911")
    assert "app-pass-9911" not in out and "saved" in out
    assert people.Household.load(str(reg)).require("me").imap_password \
        == "app-pass-9911"
    cfg = host.ops.cfg("me")
    monkeypatch.setattr(cfg, "imap_password", "app-pass-9911", raising=False)
    monkeypatch.setattr(host.ops, "cfg", lambda pid: cfg)
    listed = host.ops.settings("me")
    assert "app-pass-9911" not in listed
    assert "imap_password = (set)" in listed
    out = host.ops.set_setting("alex", "chrome_profile", "Profile 3")
    assert out.startswith("chrome_profile: '' -> 'Profile 3'")
    assert people.Household.load(str(reg)).require("alex").chrome_profile \
        == "Profile 3"
    assert len(reloads) == 6          # the two refused ones changed nothing


def test_profile_answers_and_docs(host, tmp_path):
    assert "first_name = Sam" in host.ops.profile("me")
    assert host.ops.set_profile("me", {"phone": "555-0100"}).startswith(
        "Profile updated")
    assert host.ops.profile("me", "phone") == "phone = 555-0100"
    with _st(host) as st:
        st.profile_set("portal_password", "x")
    assert "portal_password = (hidden)" in host.ops.profile("me")

    assert host.ops.set_answer("me", "Are you 18 or older?", "Yes") \
        .startswith("Saved")
    assert "1. Are you 18 or older? -> Yes" in host.ops.answers("me")
    assert "Forgot" in host.ops.delete_answer("me", "18 or older")
    assert host.ops.answers("me") == "No saved answers yet."

    doc = tmp_path / "projects.txt"
    doc.write_text("Parkly: a parking-spot finder app. " * 20)
    assert host.ops.add_doc("me", str(doc)).startswith("Added")
    assert "projects" in host.ops.docs("me")
    assert host.ops.remove_doc("me", "1") == "Removed."
    assert host.ops.docs("me") == "No extra-context documents."
    assert host.ops.add_doc("me", "/nope.pdf").startswith("No file")


# ------------------------------------------------------------ batch cycle

def test_the_batch_review_cycle(tmp_path, root, monkeypatch):
    """Batch of 2: fill two, hold, text the numbered list; they look at the
    PDFs, fix one and approve it, delete the other — then the next batch
    starts by itself."""
    host = _host(tmp_path, root, monkeypatch, review_batch_size=2)
    hub = host.hub_
    try:
        host.start_services()
        for i, company in enumerate(("Halberd", "Roverly", "Acme")):
            with _closing(host.household.require("me").store()) as st:
                st.upsert_listing(listing(f"B{i}",
                                          f"https://jobs.lever.co/b/{i}",
                                          company=company), "queued")
                time.sleep(0.01)
        assert host.start("me").startswith("Started")
        assert _wait(lambda: hub.sent), "the batch list was texted"
        pid, text = hub.sent[0]
        prompt = hub.events[0][1]
        assert "Keep every line exactly as written, #number first" in prompt
        assert "\n#1 " in prompt and "\n#2 " in prompt
        lines = text.splitlines()
        assert lines[0] == ("Batch done: 2 processed. 2 need you before I "
                            "start the next one:")
        assert lines[1].startswith("#1 ") and lines[2].startswith("#2 ")
        assert lines[-1] == ('Reply with the job #: "show me 1 and 2", '
                             '"approve 1", "skip 2", or "continue".')
        assert "continue" in lines[-1]
        ctl = host.controller("me")
        assert ctl.batch_hold and host.is_running("me")
        time.sleep(0.5)
        with _st(host) as st:
            left = [f"B{i}" for i in range(3)
                    if st.get_listing(f"B{i}")["status"] == "queued"]
        assert len(left) == 1, "no new job while the batch list waits"
        assert host._state("me")["batch"]["state"] == "reviewing"
        assert "holding new applications" in host.status("me")

        # "show me 1 and 2"
        tools = {t.name: t for t in _ajap_tools.build(
            types.SimpleNamespace(ajap_host=host, kb=hub.kb), "me")}
        out = asyncio.run(tools["ajap_application"].handler(
            {"action": "packet", "jobs": ["1", "2"]}))
        assert "Sent the PDF for" in out["content"][0]["text"]
        assert len(hub.files) == 2
        first, second = host.ops.last_list("me")["ids"][:2]

        # "change the email on 1 to new@x.com and submit"
        out = asyncio.run(tools["ajap_application"].handler(
            {"action": "edit", "jobs": ["1"], "field": "email",
             "value": "new@x.com"}))
        assert "is now 'new@x.com'" in out["content"][0]["text"]
        out = asyncio.run(tools["ajap_application"].handler(
            {"action": "approve", "jobs": ["1"]}))
        text = out["content"][0]["text"]
        assert "approved" in text and "next batch" not in text
        assert _wait(lambda: host.household.require("me").store()
                     .get_listing(first)["status"] == "applied"), \
            "approvals are submitted while the batch waits"
        # "delete 2" — the list is done, the next batch starts.
        out = asyncio.run(tools["ajap_application"].handler(
            {"action": "delete", "jobs": ["2"]}))
        assert "the next batch is under way" in out["content"][0]["text"]
        assert not ctl.batch_hold
        assert _wait(lambda: host.household.require("me").store()
                     .get_listing(left[0])["status"] == "awaiting_approval")
        with _st(host) as st:
            assert st.get_listing(second)["status"] == "deleted"
    finally:
        host.shutdown()
        for k in hub.kbs.values():
            k.close()


def test_continue_and_a_batch_with_nothing_waiting(tmp_path, root,
                                                   monkeypatch):
    host = _host(tmp_path, root, monkeypatch, review_batch_size=1,
                 submit_mode="auto")
    hub = host.hub_
    try:
        host.start_services()
        for i in range(2):
            _queue(host.household, "me", f"C{i}",
                   f"https://jobs.lever.co/c/{i}")
        host.start("me")
        # Auto mode, confident: both go through, no list is ever texted.
        assert _wait(lambda: all(
            host.household.require("me").store().get_listing(f"C{i}")
            ["status"] == "applied" for i in range(2)))
        # The worker's next step closes C1's batch (hold + batch_done) and a
        # host thread lets it roll on, nothing waiting: wait for that
        # release, else "continue" lands on the hold and reports it.
        with _st(host) as st:
            last = st.get_listing("C1")["applied_at"]
        ctl = host.controller("me")
        assert _wait(lambda: not ctl.batch_hold and (
            host._state("me").get("batch") or {}).get("since", 0) >= last)
        assert hub.sent == []
        assert host.batch_continue("me") == "Carrying on."
    finally:
        host.shutdown()
        for k in hub.kbs.values():
            k.close()


def test_a_reviewing_batch_survives_a_restart(tmp_path, root, monkeypatch):
    host = _host(tmp_path, root, monkeypatch, review_batch_size=5)
    try:
        _queue(host.household, "me", "R0", URL)
        host._save("me", want="running",
                   batch={"state": "reviewing", "since": 123.0, "ids": ["x"]})
        host.start_services()
        assert host.autostart() == ["me"]
        ctl = host.controller("me")
        assert ctl.batch_hold and ctl.batch_since == 123.0
        assert ctl.batch_size == 5
        assert "the next batch is under way" in host.batch_continue("me")
        assert host._state("me")["batch"]["state"] == "running"
    finally:
        host.shutdown()
        for k in host.hub_.kbs.values():
            k.close()


# ------------------------------------------------------------ tools

def test_every_endpoint_tool_is_ungated_and_says_when_ajap_is_off():
    hub = types.SimpleNamespace(ajap_host=None, kb=lambda pid: None)
    tools = {t.name: t for t in _ajap_tools.build(hub, "me")}
    assert set(tools) == _ajap_tools.NAMES
    assert _ajap_tools.NAMES <= brain.OWN_TOOLS
    out = asyncio.run(tools["ajap_pending"].handler({}))
    assert out["is_error"] and "isn't hosted" in out["content"][0]["text"]
    for name in _ajap_tools.NAMES:
        assert brain.gate_kind(f"mcp__donna__{name}", {}, ["send"]) is None


def test_tool_arguments_reach_ops(host, monkeypatch):
    calls = []
    for name in ("queue", "queue_edit", "settings", "set_setting", "profile",
                 "set_profile", "answers", "set_answer", "delete_answer",
                 "docs", "add_doc", "remove_doc", "history", "show", "edit",
                 "act", "send_packets", "pending"):
        monkeypatch.setattr(host.ops, name, lambda pid, *a, _n=name, **k:
                            calls.append((_n, pid, a, k)) or "ok")
    hub = types.SimpleNamespace(ajap_host=host, kb=host.hub_.kb)
    t = {x.name: x for x in _ajap_tools.build(hub, "alex")}
    run = lambda name, args: asyncio.run(t[name].handler(args))
    run("ajap_queue", {"action": "list", "search": "robot"})
    run("ajap_queue", {"action": "skip", "jobs": ["3"]})
    run("ajap_settings", {"action": "set", "key": "max_per_day",
                          "value": "20"})
    run("ajap_profile", {"action": "set", "key": "gpa", "value": "3.9"})
    run("ajap_saved_answers", {"action": "delete", "question": "salary"})
    run("ajap_docs", {"action": "add", "path": "/tmp/x.pdf"})
    run("ajap_history", {"archived": "hide", "limit": 5})
    run("ajap_application", {"action": "outcome", "jobs": ["1"],
                             "outcome": "offer"})
    run("ajap_application", {"action": "edit", "jobs": ["2"],
                             "field": "salary", "value": "negotiable"})
    assert calls == [
        ("queue", "alex", ("robot", 10), {}),
        ("queue_edit", "alex", ("skip", ["3"], ""), {}),
        ("set_setting", "alex", ("max_per_day", "20"), {}),
        ("set_profile", "alex", ({"gpa": "3.9"},), {}),
        ("delete_answer", "alex", ("salary",), {}),
        ("add_doc", "alex", ("/tmp/x.pdf",), {}),
        ("history", "alex", ("", False, 5), {}),
        ("act", "alex", ("outcome", ["1"]), {"note": "", "outcome": "offer"}),
        ("edit", "alex", ("2", "salary", "negotiable"), {})]


POSTING = ("Acme wants an intern who knows Kubernetes and Go for its "
           "backend team. You will run services and ship them weekly.")


def _roadmap_replies():
    return [json.dumps({"role": "Intern", "company": "Acme", "requirements": [
        {"line": "Kubernetes", "weight": 3, "status": "gap", "quote": ""}]}),
            json.dumps({"projects": [{
                "covers": [1], "project": "Run a service on Kubernetes",
                "deliverables": ["Helm chart"], "repo_name": "k8s-demo",
                "acceptance": "pods run", "resources": [
                    {"title": "k8s docs", "url": ""}]}]})]


def _roadmap_tool(host, events):
    hub = types.SimpleNamespace(
        ajap_host=host, kb=host.hub_.kb,
        event=lambda pid, event, fallback: events.append((pid, fallback)))
    return {x.name: x for x in _ajap_tools.build(hub, "me")}["ajap_roadmap"]


@pytest.fixture
def roadmap_claude(monkeypatch):
    from ajap import claudecode, coverletter
    monkeypatch.setattr(coverletter, "resume_text",
                        lambda cfg, store: "Built a Go service for booking")
    box = types.SimpleNamespace(replies=_roadmap_replies(), gate=None)

    def fake(prompt, system, **k):
        if box.gate is not None:
            box.gate.wait(10)
        reply = box.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(claudecode, "run_text", fake)
    return box


def test_roadmap_tool_returns_at_once_then_one_event_with_the_summary(
        host, roadmap_claude):
    assert not hasattr(host.ops, "roadmap")   # the running (old) Ops class
    events = []
    tool = _roadmap_tool(host, events)
    out = asyncio.run(tool.handler({"posting": POSTING}))
    assert "on its way" in out["content"][0]["text"]
    assert not out.get("is_error")
    _join_roadmap(events)
    assert len(events) == 1
    pid, line = events[0]
    assert pid == "me" and "Week 1: Run a service on Kubernetes" in line
    assert "/roadmaps/" in line.splitlines()[-1]


def _join_roadmap(events, timeout=10):
    deadline = time.time() + timeout
    while not events and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.05)


def test_roadmap_tool_refuses_a_second_while_one_runs(host, roadmap_claude):
    import threading
    roadmap_claude.gate = threading.Event()
    events = []
    hub = types.SimpleNamespace(
        ajap_host=host, kb=host.hub_.kb,
        event=lambda pid, event, fallback: events.append((pid, fallback)))
    tool = {x.name: x for x in _ajap_tools.build(hub, "me")}["ajap_roadmap"]
    first = asyncio.run(tool.handler({"posting": POSTING}))
    second = asyncio.run(tool.handler({"posting": POSTING}))
    assert not first.get("is_error")
    assert second["is_error"] and "already" in second["content"][0]["text"]
    assert events == []
    roadmap_claude.gate.set()
    _join_roadmap(events)
    assert len(events) == 1
    # once it is done, the next one is accepted
    roadmap_claude.replies = _roadmap_replies()
    again = asyncio.run(tool.handler({"posting": POSTING}))
    assert not again.get("is_error")
    hub._roadmap_threads["me"].join(timeout=10)


def test_roadmap_tool_failure_fires_one_event_with_the_error(
        host, roadmap_claude):
    roadmap_claude.replies = ["not json", "still not json"]
    events = []
    tool = _roadmap_tool(host, events)
    out = asyncio.run(tool.handler({"posting": POSTING}))
    assert not out.get("is_error")
    _join_roadmap(events)
    assert len(events) == 1
    assert events[0][1].startswith("No roadmap: ") and "JSON" in events[0][1]


def test_roadmap_tool_refuses_a_bad_request_without_starting(host,
                                                            roadmap_claude):
    events = []
    tool = _roadmap_tool(host, events)
    short = asyncio.run(tool.handler({"posting": "hi"}))
    badweeks = asyncio.run(tool.handler({"posting": POSTING, "weeks": 99}))
    assert short["is_error"] and badweeks["is_error"]
    assert len(roadmap_claude.replies) == 2 and events == []


def test_read_document_reads_text_and_pdf(tmp_path):
    hub = types.SimpleNamespace(ajap_host=None, kb=lambda pid: None)
    t = {x.name: x for x in _ajap_tools.build(hub, "me")}
    note = tmp_path / "n.md"
    note.write_text("# Plan\nShip it Friday.")
    out = asyncio.run(t["read_document"].handler({"path": str(note)}))
    assert "Ship it Friday." in out["content"][0]["text"]
    from ajap import coverletter
    pdf = tmp_path / "letter.pdf"
    pdf.write_bytes(coverletter.render_pdf("Dear Acme,\nI build robots that "
                                           "ship. " * 5, {"first_name": "S"})
                    if _takes_profile() else
                    coverletter.render_pdf("Dear Acme, I build robots. " * 5))
    out = asyncio.run(t["read_document"].handler({"path": str(pdf)}))
    assert "robots" in out["content"][0]["text"]
    missing = asyncio.run(t["read_document"].handler({"path": "/no/such"}))
    assert missing["is_error"]


def _takes_profile():
    import inspect
    from ajap import coverletter
    return len(inspect.signature(coverletter.render_pdf).parameters) > 1


def test_persona_explains_the_batch_and_history_flows():
    system = brain.PERSONA
    for bit in ("ajap_application packet", "ajap_batch", "ajap_history",
                "read_document", '"set batch size to 10"'):
        assert bit in system, bit


def test_batch_numbers_stay_what_was_texted(host):
    _seed(host)
    ids = host.ops.pending_ids(host.household.require("me").store())
    host._save("me", batch={"state": "reviewing", "since": 1.0, "ids": ids})
    before = host.ops.pending("me").splitlines()
    host.ops.act("me", "delete", ["1"])
    after = host.ops.pending("me").splitlines()
    assert after[0].endswith("— done — deleted")
    assert after[1] == before[1]
    assert host.ops.resolve("me", ["2"])[0] == [ids[1]]


def test_the_e2e_ajap_scenario_setup_runs_offline(tmp_path, root,
                                                  monkeypatch):
    """donna/_sim_ajap.py's household and fake extension, without Claude:
    the first batch list arrives and history has the seeded records."""
    from ajap import browser, notify
    from donna import _sim_ajap, daemon
    from donna.messages import FakeIO
    # build_host patches these for its own process: put them back after.
    for name in ("app_exists", "open_window", "open_url",
                 "close_windows_for", "focus_tab"):
        monkeypatch.setattr(browser, name, getattr(browser, name))
    monkeypatch.setattr(notify, "ping", notify.ping)
    d = daemon.Donna(io=FakeIO(), root=root, use_ajap=False,
                     capabilities=types.SimpleNamespace())
    d.event = lambda pid, event, fallback: d.send(pid, fallback)   # no brain
    host = _sim_ajap.build_host(str(tmp_path), d)
    d.ajap_host = host
    try:
        assert host.start("me").startswith("Started")
        assert _wait(lambda: d.io.texts("me"))
        text = d.io.texts("me")[0]
        assert text.startswith(f"Batch done: {_sim_ajap.BATCH} processed")
        assert "\n#3 " in text
        assert "Skyvane" in host.ops.history("me")
    finally:
        host.shutdown()
        d.shutdown()


def test_skip_archive_delete_close_the_jobs_tabs(host, monkeypatch):
    """Given up on — skipped, archived (stuck ones too), deleted — a job's
    tabs close in the background browser, with or without a controller."""
    from ajap import controller as controller_mod
    closed = []
    monkeypatch.setattr(controller_mod, "close_job_tabs",
                        lambda bridge, listing, **kw: closed.append(
                            listing["url"]))
    _seed(host)
    with _st(host) as st:
        st.set_status("L1", "failed", reason="the page never reported")
    assert "archived" in host.ops.act("me", "archive", ["Orbital Works"])
    assert closed == ["https://jobs.lever.co/rocket/1"]
    assert "skipped" in host.ops.act("me", "skip", ["Acme"])
    assert closed[-1] == "https://jobs.lever.co/acme/2"
    assert "deleted" in host.ops.act("me", "delete", ["Halberd"])
    assert closed[-1] == "https://jobs.lever.co/halberd/0"
    assert len(closed) == 3
