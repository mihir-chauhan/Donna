"""Ranked inlining of notes lines (donna/recall.py, used by build_context
when the notes are too big to inline whole)."""
import types

from donna import brain, kb as kbmod, recall, settings


def _hub(tmp_path):
    k = kbmod.KnowledgeBase("alex", root=str(tmp_path))
    hub = types.SimpleNamespace(kb=lambda pid: k, settings=settings.Settings())
    return hub, k


def _write(k, topic, lines):
    with open(k.note_path(topic), "w") as fh:
        fh.write(f"# {topic}\n\n" + "\n".join(lines) + "\n")
    k.rebuild_index()


def _ctx(hub, text):
    return brain.build_context(hub, "alex", [{"id": 10 ** 6, "ts": 0, "text": text}])


def _filler(n, word="routine", year=2026):
    return [f"- ({year}-03-{(i % 27) + 1:02d}) {word} item {i} about nothing in particular here"
            for i in range(n)]


def test_small_notes_path_is_unchanged(tmp_path):
    hub, k = _hub(tmp_path)
    k.append_note("preferences", "Never text before 9am")
    k.append_note("tech", "Instagram feed today: reels about posture")
    ctx = _ctx(hub, "hello")
    assert "(notes):" in ctx and "picked lines" not in ctx
    assert "Never text before 9am" in ctx
    assert "Instagram feed today" in ctx          # small path inlines everything
    assert "NOTES INDEX" not in ctx


def test_over_cap_inlines_standing_rules_and_matching_lines_and_index(tmp_path):
    hub, k = _hub(tmp_path)
    _write(k, "preferences", ["- (2026-08-01) Never use emoji with professors",
                              "- (2026-09-01) Reply in two sentences"])
    _write(k, "people", ["- (2026-05-01) Never email Dana after 6pm",
                         "- (2026-05-02) Sam lives in Toronto"])
    _write(k, "ideas", _filler(200) + ["- (2026-01-01) zeppelin ferry idea for the lake"])
    assert sum(len(v) for v in k.all_notes().values()) > 9000
    ctx = _ctx(hub, "tell me about the zeppelin thing")
    assert "Never use emoji with professors" in ctx      # preferences, unrelated query
    assert "Reply in two sentences" in ctx
    assert "Never email Dana after 6pm" in ctx           # rule line in people
    assert "Sam lives in Toronto" not in ctx             # plain people line, not asked
    assert "zeppelin ferry idea" in ctx                  # matched by the query
    assert "NOTES INDEX" in ctx                          # index kept
    assert "item 7 about nothing" not in ctx             # unmatched filler stays out


def test_budget_is_respected(tmp_path):
    notes = {"ideas": "\n".join(_filler(400, "match")),
             "preferences": "\n".join(_filler(300, "pref"))}
    standing, relevant = recall.select(notes, "match item", budget=9000)
    out = recall.render(standing, relevant)
    assert 0 < len(out) <= 9000 + 200            # + the two headings
    assert sum(len(t) + len(ln) + 4 for t, ln in standing + relevant) <= 9000
    assert sum(len(t) + len(ln) + 4 for t, ln in standing) <= recall.CORE_CAP
    assert len(relevant) <= recall.MAX_RELEVANT


def test_standing_rules_over_the_cap_keep_the_most_recent(tmp_path):
    lines = [f"- (2026-{m:02d}-01) Always rule number {m:02d} {'x' * 300}"
             for m in range(1, 13)]
    standing, _ = recall.select({"preferences": "\n".join(lines)}, "unrelated words")
    kept = [ln for _t, ln in standing]
    assert sum(len(ln) + 12 for ln in kept) <= recall.CORE_CAP + 12 * len(kept)
    assert 0 < len(kept) < 12
    assert any("rule number 12" in ln for ln in kept)
    assert not any("rule number 01" in ln for ln in kept)


def test_feed_digest_lines_are_never_inlined(tmp_path):
    hub, k = _hub(tmp_path)
    feeds = [f"- (2026-09-{d:02d}) Instagram feed today: reels about wearable posture trackers"
             for d in range(1, 21)]
    _write(k, "tech", feeds + ["- (2026-09-30) X feed today: wearable posture hype"]
           + _filler(200, "tech"))
    _write(k, "ideas", ["- (2026-02-02) wearable that buzzes when posture slumps"])
    assert sum(len(v) for v in k.all_notes().values()) > 9000
    ctx = _ctx(hub, "that wearable posture idea")
    assert "wearable that buzzes when posture slumps" in ctx
    picked = ctx.split("NOTES INDEX")[0]
    assert "feed today" not in picked
    assert "feed today" in open(k.note_path("tech")).read()    # file untouched


def test_ties_go_to_the_most_recent_line():
    lines = [f"- (2026-{m:02d}-01) dentist visit {m}" for m in range(1, 13)]
    _s, rel = recall.select({"health": "\n".join(lines)}, "dentist visit",
                            budget=4 * 40)
    assert any("visit 12" in ln for _t, ln in rel)
    assert not any("visit 01" in ln for _t, ln in rel)


def test_fts_snippet_already_inlined_is_not_repeated(tmp_path):
    hub, k = _hub(tmp_path)
    _write(k, "ideas", _filler(200) + ["- (2026-01-01) zeppelin ferry idea for the lake"])
    ctx = _ctx(hub, "zeppelin ferry")
    assert ctx.count("zeppelin ferry idea") == 1
