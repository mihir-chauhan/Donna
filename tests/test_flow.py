"""Which buttons the walker presses — and, mostly, which it refuses to.

Every test here is a safety property. The engine's one promise is that a human
presses Submit, and the only way to break that promise is a bad click, so the
bar is: a wrong refusal costs one manual click, a wrong click sends an
unreviewed application to a real employer.
"""
from ajap.flow import (CLICK, NOTHING, STOP, Decision, classify, decide,
                       is_safe_to_click)


def page(controls, field_count=0, unfilled_required=0):
    return {"controls": [{"label": c} if isinstance(c, str) else c
                         for c in controls],
            "field_count": field_count,
            "unfilled_required": unfilled_required}


# ------------------------------------------------------------- classification

def test_submit_labels_are_stop_labels():
    for label in ("Submit", "Submit Application", "Send application",
                  "Finish", "Complete Application", "SUBMIT APPLICATION"):
        assert classify(label) == "stop", label


def test_next_labels_advance():
    for label in ("Next", "Continue", "Save and Continue", "Next Step",
                  "  continue  "):
        assert classify(label) == "next", label


def test_apply_labels_open():
    for label in ("Apply", "Apply Now", "Apply for this job",
                  "Start Application", "I'm interested"):
        assert classify(label) == "open", label


def test_unknown_labels_are_inert():
    for label in ("Back", "Cancel", "Save Draft", "Add another employer", ""):
        assert classify(label) == "other", label


# --------------------------------------------------- rule 1: submit ends it

def test_a_submit_button_stops_the_walk():
    d = decide(page(["Submit Application"], field_count=12))
    assert d.intent == STOP


def test_submit_outvotes_next_on_the_same_page():
    """A last page can carry both. Stopping must win, or the walker clicks Next
    on the page it was supposed to hand over."""
    d = decide(page(["Continue", "Submit Application"], field_count=12))
    assert d.intent == STOP
    assert d.label == "Submit Application"


def test_submit_stops_even_with_nothing_filled():
    assert decide(page(["Submit"], field_count=3, unfilled_required=3)).intent == STOP


# ------------------------------------- rule 2: Apply depends on the page

def test_apply_is_clicked_on_a_posting_with_no_form():
    d = decide(page(["Apply Now", "Share"], field_count=0))
    assert d.intent == CLICK
    assert d.label == "Apply Now"


def test_apply_is_never_clicked_once_a_form_exists():
    """The case that would silently submit: on a filled form, Apply IS submit."""
    d = decide(page(["Apply"], field_count=20, unfilled_required=0))
    assert d.intent == STOP


def test_next_advances_a_completed_form():
    d = decide(page(["Back", "Next"], field_count=8, unfilled_required=0))
    assert d.intent == CLICK
    assert d.label == "Next"


def test_next_waits_while_required_fields_are_empty():
    """Advancing past an incomplete page loses the answers behind it."""
    d = decide(page(["Next"], field_count=8, unfilled_required=2))
    assert d.intent == STOP
    assert "required" in d.reason


# --------------------------------------------- rule 3: ambiguity stops

def test_two_apply_buttons_on_a_posting_say_the_same_thing():
    """With no form on the page neither can send anything, and both open the
    application: refusing to pick left postings with an Apply in the header
    and an "Apply Now" under the description stuck. The first is pressed."""
    d = decide(page(["Apply", "Apply Now"], field_count=0))
    assert d.intent == CLICK and d.label == "Apply"


def test_one_apply_per_job_in_a_list_is_not_this_jobs_way_in():
    """Search results repeat one Apply per job card: which job is anyone's
    guess, so no rule presses it."""
    crowded = {"controls": [{"label": "Apply", "count": 12}], "field_count": 0}
    assert decide(crowded).intent == NOTHING
    posting = {"controls": [{"label": "Apply", "count": 3}], "field_count": 0}
    assert decide(posting).intent == CLICK


def test_a_page_of_search_results_is_left_to_the_navigator():
    listing = {"controls": [{"label": "Apply Now"}, {"label": "Next"}],
               "field_count": 0, "listing": True}
    d = decide(listing)
    assert d.intent == NOTHING and "list of jobs" in d.reason


def test_a_results_pager_next_is_not_a_form_step_even_beside_fields():
    """Climatek's search page: filter boxes read as fields, and the pager's Next
    was pressed eight times as "form complete; next page"."""
    pager = page(["1", "2", "3", "Next"], field_count=5)
    assert decide(pager).intent == NOTHING


def test_two_next_buttons_are_not_guessed_between():
    d = decide(page(["Next", "Continue"], field_count=6))
    assert d.intent == NOTHING


def test_a_page_with_no_way_forward_parks():
    assert decide(page(["Back", "Cancel"], field_count=0)).intent == NOTHING
    assert decide(page(["Save Draft"], field_count=5)).intent == NOTHING


def test_disabled_controls_are_ignored():
    d = decide(page([{"label": "Next", "disabled": True}], field_count=4))
    assert d.intent == NOTHING


def test_an_empty_page_parks():
    assert decide(page([])).intent == NOTHING


# --------------------------------------------------------- the second gate

def test_the_final_gate_refuses_every_stop_label():
    for label in ("Submit", "Submit Application", "Finish", "Send application"):
        assert is_safe_to_click(label) is False


def test_the_final_gate_allows_navigation():
    assert is_safe_to_click("Next") is True
    assert is_safe_to_click("Apply Now") is True
    assert is_safe_to_click("Back") is False   # inert, but not a way forward


def test_no_decision_ever_returns_a_click_on_an_unsafe_label():
    """The invariant tying the two gates together: whatever decide() hands back
    as clickable must pass the independent check."""
    labels = ["Submit", "Apply", "Apply Now", "Next", "Continue", "Finish",
              "Back", "Save Draft", "Send application", "Complete Application"]
    for count in (0, 10):
        for label in labels:
            d = decide(page([label], field_count=count))
            if d.intent == CLICK:
                assert is_safe_to_click(d.label), (label, count)


# ------------------------------------ tabs: "Overview | Application" (Ashby)

def tab(label, selected=False, disabled=False):
    return {"label": label, "type": "tab", "selected": selected,
            "disabled": disabled}


ASHBY_POSTING = [tab("Overview", selected=True), tab("Application")]


def test_the_application_tab_opens_a_posting_with_no_form():
    d = decide(page(ASHBY_POSTING, field_count=0))
    assert d.intent == CLICK
    assert d.label == "Application"
    assert is_safe_to_click(d.label)


def test_a_real_apply_button_is_preferred_over_the_tab():
    d = decide(page(ASHBY_POSTING + ["Apply for this Job"], field_count=0))
    assert d == Decision(CLICK, "Apply for this Job")


def test_the_tab_settles_two_ambiguous_apply_buttons():
    """Two Apply buttons are a guess; the one Application tab is not, and a
    tab only switches the posting's view."""
    d = decide(page(ASHBY_POSTING + ["Apply", "Apply Now"], field_count=0))
    assert d == Decision(CLICK, "Application")


def test_the_selected_tab_is_never_clicked_again():
    d = decide(page([tab("Overview"), tab("Application", selected=True)],
                    field_count=0))
    assert d.intent == NOTHING


def test_tabs_are_ignored_once_a_form_is_on_the_page():
    """With fields, an Application tab is neither a Next nor the submit: the
    walk stops at the form's own submit button, never at the tab."""
    tabs = [tab("Overview"), tab("Application", selected=True)]
    d = decide(page(tabs + ["Submit Application"], field_count=9))
    assert d.intent == STOP and d.final and d.label == "Submit Application"
    d = decide(page(tabs, field_count=9))
    assert d.intent == NOTHING and not d.final
    d = decide(page([tab("Overview", selected=True), tab("Application")],
                    field_count=9))
    assert d.intent == NOTHING and not d.final


def test_a_tab_is_never_a_next_or_a_stop():
    for label in ("Next", "Continue", "Submit", "Submit Application", "Finish"):
        d = decide(page([tab(label)], field_count=0))
        assert d.intent == NOTHING, label
        d = decide(page([tab(label)], field_count=5))
        assert d.intent == NOTHING and not d.final, label


def test_only_application_named_tabs_open():
    for label in ("Overview", "Benefits", "Jobs", "Application status"):
        assert decide(page([tab(label)], field_count=0)).intent == NOTHING, label
    for label in ("Application", "Application Form", "Apply", "  apply now "):
        d = decide(page([tab(label)], field_count=0))
        assert d.intent == CLICK, label


def test_two_application_tabs_or_a_disabled_one_are_not_clicked():
    assert decide(page([tab("Application"), tab("Apply")])).intent == NOTHING
    assert decide(page([tab("Application", disabled=True)])).intent == NOTHING


def test_tabs_do_not_disturb_sign_in_or_back_controls():
    from ajap.flow import auth_step_control, back_control
    state = {"auth": "login",
             "controls": [tab("Sign in"), tab("Create account"), {"label": "Log in"}]}
    assert auth_step_control(state, 0) == "Log in"
    assert back_control(page([tab("Back"), "Previous"])) == "Previous"


def test_the_gate_passes_the_tab_label_but_nothing_stop_listed():
    assert is_safe_to_click("Application") is True
    assert is_safe_to_click("Application Form") is True
    assert is_safe_to_click("Submit application") is False
    assert is_safe_to_click("Application submitted") is False
