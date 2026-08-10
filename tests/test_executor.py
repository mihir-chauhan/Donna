"""Tests for ajap.executor module-level helpers (no pyautogui needed)."""
from ajap.executor import MUTATING, _normalize_keys


def test_normalize_keys_combo():
    assert _normalize_keys("ctrl+a") == [["ctrl", "a"]]


def test_normalize_keys_alias_return():
    assert _normalize_keys("Return") == [["enter"]]


def test_normalize_keys_more_aliases():
    assert _normalize_keys("cmd+Escape") == [["command", "esc"]]
    assert _normalize_keys("super+Delete") == [["command", "del"]]
    assert _normalize_keys("Control+Shift+t") == [["ctrl", "shift", "t"]]


def test_normalize_keys_multiple_chunks():
    assert _normalize_keys("ctrl+a Return") == [["ctrl", "a"], ["enter"]]


def test_mutating_membership():
    for action in ("left_click", "double_click", "triple_click", "right_click",
                   "middle_click", "key", "type", "left_click_drag",
                   "left_mouse_down"):
        assert action in MUTATING
    for action in ("screenshot", "mouse_move", "scroll", "wait", "zoom",
                   "cursor_position", "left_mouse_up"):
        assert action not in MUTATING
