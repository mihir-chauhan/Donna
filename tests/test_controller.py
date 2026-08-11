"""Controller safety nets: input preflight and account-level halt.

Both exist because of failure modes that are silent and expensive: a missing
macOS Accessibility grant makes every click a no-op (the agent burns its whole
turn budget on a page it can't touch), and an account spend cap makes every
listing fail identically (which would otherwise walk the entire queue to
"failed" in seconds).
"""
import pytest

from ajap import controller as controller_mod
from ajap import permissions
from ajap.controller import Controller, _is_halting


@pytest.fixture(autouse=True)
def no_browser(monkeypatch):
    """_apply_one opens the listing URL for real — never do that in tests."""
    monkeypatch.setattr(controller_mod.browser, "open_url",
                        lambda *a, **k: True)


class FakeExecutor:
    """Stand-in with no `_g`, i.e. not the real pyautogui executor."""
    screen = None


class BlockedExecutor:
    """Looks like the pyautogui executor, but events never land."""
    class _G:
        FAILSAFE = True

        @staticmethod
        def position():
            return (500, 500)

        @staticmethod
        def size():
            return (1710, 1112)

        @staticmethod
        def moveTo(x, y):
            pass  # silently dropped, exactly like a missing Accessibility grant

    _g = _G()
    screen = None


class WorkingExecutor(BlockedExecutor):
    class _G(BlockedExecutor._G):
        _pos = [500, 500]

        @classmethod
        def position(cls):
            return tuple(cls._pos)

        @classmethod
        def moveTo(cls, x, y):
            cls._pos = [x, y]

    _g = _G()


def test_preflight_ignores_fake_executors():
    assert permissions.check_executor(FakeExecutor()) is None


def test_preflight_flags_dropped_input():
    problem = permissions.check_executor(BlockedExecutor())
    assert problem and "Accessibility" in problem or "not reaching" in problem


def test_preflight_passes_when_cursor_moves():
    assert permissions.check_executor(WorkingExecutor()) is None


def test_is_halting_classifies_account_errors():
    assert _is_halting(Exception(
        "Error code: 400 - You have reached your specified API usage limits."))
    assert _is_halting(Exception("authentication_error: invalid x-api-key"))
    assert not _is_halting(Exception("element not found on page"))
    assert not _is_halting(Exception("Connection reset by peer"))


def test_halting_error_requeues_and_stops(store, cfg):
    store.upsert_listing({"id": "L1", "url": "http://x", "company": "C",
                          "title": "T"}, status="queued")

    events = []

    def boom():
        raise RuntimeError(
            "Error code: 400 - You have reached your specified API usage limits.")

    c = Controller(client_factory=boom, executor_factory=lambda: FakeExecutor(),
                   cfg=cfg, on_event=events.append)
    c._apply_one(store, dict(store.conn.execute(
        "SELECT * FROM listings WHERE id='L1'").fetchone()))

    row = store.conn.execute("SELECT status FROM listings WHERE id='L1'").fetchone()
    assert row["status"] == "queued", "listing must go back in the queue, not fail"
    assert c.control.stopped.is_set(), "worker must stop, not walk the queue"
    assert any(e["type"] == "halted" for e in events)


def test_ordinary_error_marks_only_that_listing_failed(store, cfg, monkeypatch):
    monkeypatch.setattr(controller_mod.browser, "app_exists", lambda app: True)
    store.upsert_listing({"id": "L2", "url": "http://x", "company": "C",
                          "title": "T"}, status="queued")

    def boom():
        raise RuntimeError("element not found on page")

    c = Controller(client_factory=boom, executor_factory=lambda: FakeExecutor(),
                   cfg=cfg, on_event=lambda e: None)
    c._apply_one(store, dict(store.conn.execute(
        "SELECT * FROM listings WHERE id='L2'").fetchone()))

    row = store.conn.execute("SELECT status FROM listings WHERE id='L2'").fetchone()
    assert row["status"] == "failed"
    assert not c.control.stopped.is_set()
