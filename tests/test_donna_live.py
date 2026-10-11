"""Prompts typed on the Live Manager site reach Donna through
<data>/live/inbox and end in the same calls a text does."""
import asyncio
import json
import os
import time

from donna import brain, daemon, tools

from tests.test_donna import FakeLLM, donna, fake_llm, root  # noqa: F401


class Tasks:
    def __init__(self):
        self.started, self.replies, self.cancelled = [], [], []

    def start_task(self, person_id, kind, brief, workspace, context,
                   size="small"):
        self.started.append((person_id, kind, brief, size, context))
        return "abcd1234"

    def status(self, person_id, task_id=None):
        rows = [{"id": "abcd1234", "title": "Deck for the club",
                 "state": "running"}] if person_id == "alex" else []
        return [r for r in rows if not task_id or r["id"] == task_id]

    def reply(self, person_id, task_id, text):
        self.replies.append((person_id, task_id, text))
        return True

    def cancel(self, person_id, task_id):
        self.cancelled.append((person_id, task_id))
        return True

    def resolve_approval(self, *a):
        pass

    def shutdown(self):
        pass


def drop(d, rid, **req):
    box = d.live_dir("inbox")
    os.makedirs(box, exist_ok=True)
    with open(os.path.join(box, f"{rid}.json"), "w") as fh:
        json.dump({"id": rid, "person": "alex", **req}, fh)


def result(d, rid):
    with open(os.path.join(d.live_dir("done"), f"{rid}.json")) as fh:
        return json.load(fh)


def test_a_site_message_to_donna_is_a_text_in_all_but_channel(donna, fake_llm):
    fake_llm.reply = "On it."
    drop(donna, "r1", action="donna", text="what's running right now?")
    donna._poll_pass("alex")
    assert donna.io.texts("alex") == ["On it."]         # texted as usual
    k = donna.kb("alex")
    rows = k.recent(5)
    assert [(m["role"], m["text"]) for m in rows] == [
        ("user", daemon.LIVE_TAG + "what's running right now?"),
        ("donna", "On it.")]
    assert json.loads(rows[0]["meta"])["via"] == "live"
    assert "Live Manager site" in fake_llm.runs[0]["prompt"]
    r = result(donna, "r1")
    assert r["status"] == "done" and r["replies"] == ["On it."]
    assert os.listdir(donna.live_dir("inbox")) == []
    # A later text sees what was asked on the site.
    assert "what's running right now?" in brain.build_context(donna, "alex", [])
    donna._poll_pass("alex")                            # never run twice
    assert len(fake_llm.runs) == 1


def test_site_prompts_for_tasks_use_the_task_engine_and_are_logged(donna, fake_llm):
    donna.tasks = tm = Tasks()
    drop(donna, "r1", action="task", task_id="abcd1234", text="use the blue theme")
    drop(donna, "r2", action="new", kind="research", size="large",
         text="Compare three hosts")
    drop(donna, "r3", action="cancel", task_id="abcd1234")
    assert donna.live_inbox_tick("alex") == 3
    assert tm.replies == [("alex", "abcd1234", "use the blue theme")]
    [(pid, kind, brief, size, _ctx)] = tm.started
    assert (pid, kind, brief, size) == ("alex", "research", "Compare three hosts", "large")
    assert tm.cancelled == [("alex", "abcd1234")]
    assert fake_llm.runs == []                           # no brain turn needed
    assert result(donna, "r2")["task_id"] == "abcd1234"
    ctx = brain.build_context(donna, "alex", [])
    assert "use the blue theme" in ctx and "Compare three hosts" in ctx
    assert "Live Manager site" in ctx


def test_bad_site_requests_fail_plainly_and_others_people_files_wait(donna, fake_llm):
    donna.tasks = tm = Tasks()
    drop(donna, "r1", action="task", task_id="nope0000", text="hello")
    drop(donna, "r2", action="donna", text="   ")
    drop(donna, "r3", action="launch-missiles", text="x")
    box = donna.live_dir("inbox")
    with open(os.path.join(box, "junk.json"), "w") as fh:
        fh.write("{not json")
    with open(os.path.join(box, "r4.json"), "w") as fh:
        json.dump({"id": "r4", "person": "me", "action": "donna", "text": "hi"}, fh)
    with open(os.path.join(box, ".half.json"), "w") as fh:
        fh.write("{")                                    # someone's temp file
    with open(os.path.join(box, "r5.json"), "w") as fh:
        json.dump({"id": "../../r5", "person": "nobody", "action": "donna", "text": "hi"}, fh)
    assert donna.live_inbox_tick("alex") == 3
    assert [result(donna, r)["status"] for r in ("r1", "r2", "r3", "r5")] == ["failed"] * 4
    assert tm.replies == [] and fake_llm.runs == []
    assert sorted(os.listdir(box)) == [".half.json", "r4.json"]   # Sam's is hers
    assert donna.io.texts("alex") == []


def test_a_yes_on_the_site_never_approves_spending_or_sending(donna, fake_llm):
    donna.tasks = tm = Tasks()
    tm.resolved = []
    tm.resolve_approval = lambda *a: tm.resolved.append(a)
    fake_llm.reply = "ok?"
    aid = donna.task_request_approval("alex", "abcd1234", "send_email", "email the deck to Prof. Lee")
    for _ in range(100):
        if donna.io.texts("alex"):
            break
        time.sleep(0.02)
    seen = {}

    def reply(prompt):          # what the resolve_approval tool says mid-turn
        ts = {t.name: t for t in tools.build(donna, "alex")}
        seen["out"] = asyncio.run(ts["resolve_approval"].handler(
            {"approval_id": aid, "approved": True}))
        return "Reply yes by text and I'll send it."
    fake_llm.reply = reply
    drop(donna, "r1", action="donna", text="yes")
    assert donna.live_inbox_tick("alex") == 1
    assert seen["out"].get("is_error") and "reply by text" in seen["out"]["content"][0]["text"]
    assert tm.resolved == []
    assert donna.kb("alex").approval(1)["state"] == "pending"
    assert "never approves" in fake_llm.runs[-1]["prompt"]
    assert not donna._live_turn
    # Later turns (an event, their next text) see where that yes came from.
    ctx = brain.build_context(donna, "alex", [])
    assert daemon.LIVE_TAG + "yes" in ctx
    assert daemon.LIVE_TAG.strip() in daemon.LIVE_NOTE
    # A turn that blows up still clears the mark and leaves it pending.
    fake_llm.error = "boom"
    drop(donna, "r2", action="donna", text="yes do it")
    assert donna.live_inbox_tick("alex") == 1
    fake_llm.error = None
    assert not donna._live_turn and tm.resolved == []
    assert donna.kb("alex").approval(1)["state"] == "pending"
    # The same yes as a text from their number still approves it.
    fake_llm.reply = "Sending it now."
    donna.io.say("alex", "yes")
    assert donna.poll_person("alex") == 1
    assert [a[:2] for a in tm.resolved] == [(aid, True)]
