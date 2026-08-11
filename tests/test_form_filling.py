"""Form-filling behaviour: scroll distance and school-dropdown disambiguation.

Both come from watching it get them wrong: scrolling slammed the page to the
top or bottom and lost the section just filled, and typing "State University"
into a typeahead left a branch campus highlighted.
"""
from ajap import agent
from ajap.executor import MAX_SCROLL_LINES, _scroll_lines


def test_scroll_is_a_readable_distance_not_a_page_jump():
    # The model's usual amounts must stay well under a screenful.
    assert _scroll_lines(3) == 9
    assert _scroll_lines(5) == 15
    assert all(_scroll_lines(n) <= MAX_SCROLL_LINES for n in range(1, 100))


def test_scroll_never_stalls_or_crashes_on_odd_input():
    assert _scroll_lines(0) >= 1, "a scroll must actually move"
    assert _scroll_lines(-4) >= 1
    assert _scroll_lines(None) == 9
    assert _scroll_lines("garbage") == 9


def test_school_priority_is_ordered_and_specific_first():
    profile = {"school": "State University",
               "school_options_priority":
                   "State University - Springfield, State University"}
    rendered = agent._render_school_priority(profile)
    lines = [l.strip() for l in rendered.splitlines()]
    assert lines[0] == "1. State University - Springfield"
    assert lines[1] == "2. State University"


def test_school_priority_falls_back_to_the_plain_school_name():
    assert "State University" in agent._render_school_priority(
        {"school": "State University"})


def test_school_priority_handles_an_empty_profile():
    assert "none set" in agent._render_school_priority({})


def test_system_prompt_warns_against_the_first_typeahead_match():
    prompt = agent.SYSTEM_PROMPT
    assert "{school_priority}" in prompt
    for phrase in ("first match", "Enter", "screenshot"):
        assert phrase in prompt, f"missing dropdown guidance: {phrase}"


def test_rendered_prompt_carries_the_campus_priority(store, cfg):
    """End to end: what the model actually receives names the right campus."""
    store.profile_set("school", "State University")
    store.profile_set("school_options_priority",
                      "State University - Springfield, State University")

    captured = {}

    class Client:
        def __init__(self):
            self.responses = self

        def create(self, **kwargs):
            captured["instructions"] = kwargs["instructions"]
            return {"content": [{"type": "text", "text": "done"}]}

    from ajap.agent import ApplicationAgent
    from ajap.fakes import FakeExecutor
    ApplicationAgent(Client(), FakeExecutor(), store, cfg).apply(
        {"id": "L1", "company": "C", "title": "T", "url": "http://x"})

    text = captured["instructions"]
    assert "1. State University - Springfield" in text
    assert "2. State University" in text


# --------------------------------------------- selling yourself / validation

def _prompt() -> str:
    return agent.SYSTEM_PROMPT


def test_prompt_pushes_for_full_but_truthful_answers():
    p = _prompt()
    for phrase in ("every option", "not the minimum", "never claim"):
        assert phrase in p, f"missing self-presentation guidance: {phrase!r}"


def test_prompt_keeps_honesty_as_the_hard_limit():
    """Selling yourself must never become inventing things."""
    p = _prompt()
    assert "never invent" in p.lower() or "never claim" in p.lower()
    assert "ask_user" in p


def test_prompt_carries_location_preference_token():
    assert "{location_preference}" in _prompt()


def test_location_preference_default_is_neutral():
    text = agent._render_location_preference({})
    assert "profile" in text and "remote" in text
    assert "Bay Area" not in text          # no one person's preference baked in


def test_location_preference_is_operator_overridable():
    text = agent._render_location_preference(
        {"location_preference": "Remote only, anywhere in EU"})
    assert "Remote only" in text
    assert "Bay Area" not in text


def test_prompt_covers_required_field_markers():
    p = _prompt()
    for phrase in ("required", "asterisk"):
        assert phrase in p.lower(), f"missing required-field guidance: {phrase!r}"


def test_prompt_stops_at_the_final_submit():
    """The model fills; the controller submits after review. The prompt has
    to say so, and to send the model looking for validation errors first."""
    p = _prompt()
    assert "NEVER press the final Submit" in p
    assert "mark_prepared" in p
    assert "validation errors" in p


# ------------------------------------------------- macOS keyboard guard

from ajap.executor import PyAutoGuiExecutor, sanitize_combo


def test_desktop_switching_chords_are_blocked():
    """ctrl+arrow switches Spaces / opens Mission Control, losing the browser."""
    for combo in (["ctrl", "up"], ["ctrl", "down"],
                  ["ctrl", "left"], ["ctrl", "right"]):
        keys, problem = sanitize_combo(combo)
        assert keys is None, combo
        assert "system shortcut" in problem


def test_app_and_window_switchers_are_blocked():
    for combo in (["command", "tab"], ["command", "grave"], ["alt", "tab"]):
        assert sanitize_combo(combo)[0] is None, combo


def test_closing_and_quitting_are_blocked():
    for combo in (["command", "w"], ["ctrl", "w"], ["command", "q"]):
        assert sanitize_combo(combo)[0] is None, combo


def test_windows_editing_shortcuts_are_remapped_to_mac():
    """The model means select-all; on macOS ctrl+a just moves the caret."""
    assert sanitize_combo(["ctrl", "a"])[0] == ["command", "a"]
    assert sanitize_combo(["ctrl", "v"])[0] == ["command", "v"]


def test_ordinary_keys_pass_through_untouched():
    for combo in (["enter"], ["esc"], ["tab"], ["command", "a"],
                  ["shift", "home"], ["backspace"]):
        keys, problem = sanitize_combo(combo)
        assert keys == combo and problem is None, combo


def test_blocked_chord_reports_back_instead_of_failing_silently():
    """The model must learn it was refused, or it just tries again."""
    pressed = []

    class FakeG:
        def hotkey(self, *keys):
            pressed.append(keys)

    ex = PyAutoGuiExecutor.__new__(PyAutoGuiExecutor)
    ex._g = FakeG()
    ex.screen = None
    ex.takeover = None
    problem = ex.run("key", {"text": "ctrl+Down"})
    assert pressed == [], "the chord must never reach the OS"
    assert problem and "system shortcut" in problem


def test_safe_chord_is_actually_pressed():
    pressed = []

    class FakeG:
        def hotkey(self, *keys):
            pressed.append(keys)

    ex = PyAutoGuiExecutor.__new__(PyAutoGuiExecutor)
    ex._g = FakeG()
    ex.screen = None
    ex.takeover = None
    assert ex.run("key", {"text": "ctrl+a"}) is None
    assert pressed == [("command", "a")]


# ------------------------------------------------- compensation & selling

def test_compensation_default_sets_no_number():
    text = agent.DEFAULT_COMPENSATION
    assert "Negotiable" in text and "review" in text
    assert "$" not in text                 # figures come from the profile


def test_prompt_tells_it_to_match_the_unit_the_form_asks_for():
    p = agent.SYSTEM_PROMPT
    assert "{compensation}" in p
    assert "hourly" in p and "annual" in p


def test_compensation_is_operator_overridable():
    text = agent._render_block({"compensation_expectations": "Always $200k"},
                               "compensation_expectations", agent.DEFAULT_COMPENSATION)
    assert "200k" in text and "Negotiable" not in text


def test_prompt_pushes_breadth_on_multi_selects():
    """Ticking only the primary major under-sells a double major + minor."""
    p = agent.SYSTEM_PROMPT
    assert "{strengths}" in p
    assert "EVERY option" in p
    assert "not just their primary major" in p


def test_strengths_default_stays_conservative_when_unset():
    """With no declared areas, it must not start inventing coursework."""
    text = agent._render_block({}, "strength_areas", "(not set — only claim the primary major)")
    assert "only claim the primary major" in text


# --------------------------------------------- accounts / mail verification

def test_open_app_is_restricted_to_an_allowlist(store, cfg):
    """The agent gets a way out of the browser; it must be a narrow one."""
    from ajap.agent import ApplicationAgent
    from ajap.fakes import FakeExecutor
    a = ApplicationAgent(None, FakeExecutor(), store, cfg)
    out, terminal = a._handle_tool(
        {"name": "open_app", "id": "t1", "input": {"name": "Terminal"}}, {}, 0)
    assert out.get("is_error")
    assert "not an app you may open" in out["content"][0]["text"]
    assert terminal is None


def test_allowed_apps_are_mail_and_chrome_by_default(cfg):
    assert cfg.allowed_apps == ["Mail", "Google Chrome"]


def test_password_rotation_replaces_the_stored_password(store):
    """A reset sets a NEW password; returning the old one would fail sign-in."""
    first = store.get_or_create_credentials("sig.icims.com", "a@b.c")
    again = store.get_or_create_credentials("sig.icims.com", "a@b.c")
    assert again["password"] == first["password"], "same password until rotated"
    rotated = store.rotate_credentials("sig.icims.com", "a@b.c")
    assert rotated["password"] != first["password"]
    assert store.get_or_create_credentials("sig.icims.com", "a@b.c")["password"] \
        == rotated["password"], "the new password is what gets stored"


def test_prompt_documents_the_password_reset_route():
    p = agent.SYSTEM_PROMPT
    for phrase in ("Forgot password", 'open_app("Mail")', "new_password"):
        assert phrase in p, f"missing account-recovery guidance: {phrase!r}"


def test_prompt_limits_what_may_be_read_in_the_inbox():
    p = agent.SYSTEM_PROMPT
    assert "read only the message you need" in p
    assert "Do not open, search, or read anything else" in p
