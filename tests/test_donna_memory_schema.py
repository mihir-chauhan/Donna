"""Memory topics are a schema: models can't invent new ones."""
import asyncio
import json

from donna import kb as kbmod, reflect
from tests.test_donna import donna, fake_llm, root  # noqa: F401  (fixtures)


def test_resolve_topic_maps_to_known_topics_only():
    existing = ["calls", "claude-code"]
    assert reflect.resolve_topic("calls.md", existing) == "calls"
    assert reflect.resolve_topic("Calls", existing) == "calls"
    assert reflect.resolve_topic("call", existing) == "calls"
    assert reflect.resolve_topic("person", existing) is None
    assert reflect.resolve_topic("preference", existing) == "preferences"
    assert reflect.resolve_topic("Claude-Code", existing) == "claude-code"
    assert reflect.resolve_topic("fitness", existing) is None


def test_reflect_folds_an_invented_topic_into_misc(donna, fake_llm):  # noqa: F811
    k = donna.kb("alex")
    k.write_note("calls", "# calls\n- (2026-09-28) first call")
    k.add_message("user", "I'm doing a half marathon next june")
    fake_llm.text_reply = json.dumps({"notes": {
        "calls.md": "# calls\n- (2026-09-28) first call\n- (2026-09-29) second call",
        "fitness": "# fitness\n- (2026-09-29) half marathon June 2027",
        "index": "# junk"}, "summary": "s"})
    got = reflect.reflect(k, "m")
    assert sorted(got["topics"]) == ["calls", "misc"]
    assert "calls-md" not in k.topics() and "fitness" not in k.topics()
    assert "second call" in k.read_note("calls")
    assert "half marathon June 2027" in k.read_note("misc")
    assert "Never invent a new topic" in reflect.SYSTEM


def test_memory_write_to_an_unknown_topic_appends_to_misc(donna):  # noqa: F811
    from donna import tools
    k = donna.kb("alex")
    k.write_note("misc", "# misc\n- (2026-09-28) keep me")
    ts = {t.name: t for t in tools.build(donna, "alex")}
    run = lambda name, args: asyncio.run(ts[name].handler(args))  # noqa: E731
    out = run("memory_write", {"topic": "Fitness", "content": "Bike 11 mph", "mode": "replace"})
    assert "misc" in out["content"][0]["text"]
    body = k.read_note("misc")
    assert "keep me" in body and "Bike 11 mph" in body      # replace didn't clobber misc


def test_index_is_dropped_and_folds_survive_a_misc_rewrite(donna, fake_llm):  # noqa: F811
    k = donna.kb("alex")
    k.write_note("misc", "# misc\n- (2026-09-01) old")
    k.add_message("user", "x")
    fake_llm.text_reply = json.dumps({"notes": {
        "index.md": "# index\n- zzz",
        "gadgets": "# gadgets\n- (2026-09-02) Likes keyboards",
        "misc": "# misc\n- (2026-09-01) something",
        "vibes": "Prefers calm tone in the mornings."}, "summary": "s"})
    reflect.reflect(k, "m")
    misc = k.read_note("misc")
    assert "zzz" not in misc and "zzz" not in k.index_text()
    assert "Likes keyboards" in misc and "something" in misc
    assert "Prefers calm tone in the mornings." in misc          # prose is kept too
    assert sorted(k.topics()) == ["misc"]


def test_note_facts():
    assert reflect.note_facts("# t\n- (2026-09-02) a\n* b\n") == ["a", "b"]
    assert reflect.note_facts("# t\nsome prose\nmore") == ["some prose more"]
    assert reflect.note_facts("# only a heading") == []


def test_memory_write_replace_to_unknown_topic_keeps_facts_apart(donna):  # noqa: F811
    from donna import tools
    k = donna.kb("alex")
    ts = {t.name: t for t in tools.build(donna, "alex")}
    asyncio.run(ts["memory_write"].handler(
        {"topic": "fitness", "content": "# fitness\n- bike 11 mph\n- 5k in 35 min", "mode": "replace"}))
    facts = [ln for ln in k.read_note("misc").splitlines() if ln.startswith("- ")]
    assert len(facts) == 2 and "bike 11 mph" in facts[0]


def test_hot_reloaded_code_does_not_need_new_kb_functions():
    """reflect and tools reload live on a deploy; kb.py only at the next idle
    restart. So the schema helpers must live in a hot module, not in kb."""
    from donna import hotreload
    assert "donna.reflect" in hotreload.FRONT and "donna.tools" in hotreload.FRONT
    assert hotreload.FRONT.index("donna.reflect") < hotreload.FRONT.index("donna.tools")
    assert hotreload.classify(["donna/kb.py"])["core"] == ["donna/kb.py"]
    assert not hasattr(kbmod, "resolve_topic") and not hasattr(kbmod, "note_facts")
