"""Tests for the defer/park review-item layer."""
from __future__ import annotations

from ajap.db import Store


def test_review_item_lifecycle(tmp_path):
    s = Store(db_path=str(tmp_path / "t.db"))
    s.upsert_listing({"id": "simplify:1", "url": "http://x/1", "company": "Acme",
                      "title": "SWE Intern"}, "applying")
    s.add_review_item("simplify:1", "Desired hourly rate?", "pay field", "question")
    s.add_review_item("simplify:1", "captcha: hCaptcha on submit", kind="captcha")
    # dedupe: same question again does not duplicate
    s.add_review_item("simplify:1", "Desired hourly rate?", "", "question")
    items = s.review_items("simplify:1")
    assert len(items) == 2
    kinds = {i["kind"] for i in items}
    assert kinds == {"question", "captcha"}

    s.set_status("simplify:1", "needs_review", reason="parked")
    assert [l["id"] for l in s.listings_needing_review()] == ["simplify:1"]

    q = next(i for i in items if i["kind"] == "question")
    s.resolve_review_item(q["id"], "$45/hour")
    # resolving a question persists it to Q&A memory for reuse
    assert s.qa_lookup("Desired hourly rate?") == "$45/hour"
    assert s.review_items("simplify:1", unresolved_only=True)  # captcha still open
    assert all(i["resolved"] for i in s.review_items("simplify:1")
               if i["kind"] == "question")


def test_resolve_captcha_not_saved_to_qa(tmp_path):
    s = Store(db_path=str(tmp_path / "t.db"))
    s.add_review_item("l1", "captcha: solve it", kind="captcha")
    item = s.review_items("l1")[0]
    s.resolve_review_item(item["id"], "done")
    # blockers are not questions — must not pollute Q&A memory
    assert s.qa_lookup("captcha: solve it") is None


def test_clear_review_items(tmp_path):
    s = Store(db_path=str(tmp_path / "t.db"))
    s.add_review_item("l1", "q1", kind="question")
    s.clear_review_items("l1")
    assert s.review_items("l1") == []
