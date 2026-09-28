"""The app's Review screen takes a code or a sign-in for a parked job, the
same way the review web page does (see test_remote_auth.py)."""
import pytest

pytest.importorskip("tkinter")
from tkinter import ttk  # noqa: E402

from .test_ui import app, listing, root, walk  # noqa: E402,F401

SITE_PASSWORD = "S3cret-Pa55word!"


def _seed(store):
    store.upsert_listing(listing("c", url="https://acme.example.com/jobs/1"),
                         "needs_review")
    store.add_review_item("c", "The site sent a code",
                          "https://acme.example.com/verify", kind="verify")
    store.add_review_item("c", "Sign in", "https://acme.example.com/login",
                          kind="login")
    return {i["kind"]: i for i in store.review_items("c")}


def _show(app):
    r = app.screens["review"]
    app.show("review")
    r.list.tree.selection_set("c")
    r._select()
    return r


def test_review_screen_offers_a_code_and_a_sign_in(app):
    _seed(app.store)
    r = _show(app)
    buttons = [c.cget("text") for c in walk(r.body) if isinstance(c, ttk.Button)]
    assert "Enter code" in buttons and "Sign in" in buttons
    assert any(isinstance(c, ttk.Entry) and c.cget("show") == "•"
               for c in walk(r.body)), "the password is masked"


def test_review_screen_sends_a_code_and_a_password(app):
    import tkinter as tk
    items = _seed(app.store)
    r = _show(app)
    assert r.send_code(items["verify"]["id"], tk.StringVar(value="123456")) == ""
    assert app.store.review_item(items["verify"]["id"])["auth_state"] == \
        "provided"

    password = tk.StringVar(value=SITE_PASSWORD)
    assert r.send_login(items["login"]["id"], tk.StringVar(value="ada@x.com"),
                        password) == ""
    assert password.get() == "", "not left in the widget"
    creds = app.store.get_credentials("example.com")
    assert creds["password"] == SITE_PASSWORD
    assert creds["status"] == "user_provided"
    assert r.send_code(items["verify"]["id"], tk.StringVar(value=" ")) == "empty"


def test_answer_notes_and_revisions_show_in_the_table(app):
    app.store.upsert_listing(listing("a"), "awaiting_approval")
    app.store.save_application("a", review_state="pending", answers=[
        {"label": "Worked at Acme?", "value": "No", "source": "profile",
         "flagged": True, "note": "resume mentions Acme"},
        {"label": "Why us?", "value": "Robots", "source": "model",
         "flagged": True, "revised": True}])
    r = app.screens["review"]
    app.show("review")
    tree = r.answer_table.tree
    assert tree.set("0", "note") == "resume mentions Acme"
    assert tree.set("1", "check") == "Revised"
