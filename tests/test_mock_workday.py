"""The Workday-style and HARD mock flavors (tests/mock_ats/workday.py).

Plain HTTP against a live mock, like test_mock_ats.py: what matters here is
that the pages carry the Workday patterns a form filler has to cope with, that
every value the employer receives lives in a named (hidden) input the autosave
and the harness can read, and that a submission is validated and recorded.
"""
from __future__ import annotations

import re
import urllib.error

import pytest

from tests.mock_ats import MockATS
from tests.mock_ats import forms
from tests.test_mock_ats import PDF, Browser


@pytest.fixture
def ats():
    server = MockATS().start()
    yield server
    server.stop()


def test_workday_is_registered_with_its_steps(ats):
    company, title, fields = forms.FLAVORS["workday"]
    assert company == "Northwind Traders"
    assert {f["page"] for f in fields} == {1, 2, 3, 4}
    html = Browser(ats.url).get("/jobs")
    assert 'href="/workday/' in html and 'href="/hard/' in html


def test_workday_page_has_the_workday_patterns(ats):
    html = Browser(ats.url).get("/workday/555")
    # Apply -> "Apply Manually" before any form is shown.
    assert 'data-automation-id="adventureButton"' in html
    assert 'data-automation-id="applyManually"' in html
    assert re.search(r'<div class="wd-apply" id="wd-apply" hidden', html)
    # Five steps behind "Save and Continue", the last one with Submit.
    for step in ("My Information", "My Experience", "Application Questions",
                 "Voluntary Disclosures", "Review"):
        assert step in html
    assert html.count("Save and Continue") == 4
    assert html.count(">Submit</button>") == 1
    # "Select One" buttons opening a listbox, searchable prompts, segmented
    # dates, radios, "Add" sections and a Select files upload.
    assert 'aria-haspopup="listbox"' in html and "Select One" in html
    assert 'data-automation-id="multiSelectContainer"' in html
    assert 'data-automation-id="dateSectionMonth-input"' in html
    assert 'data-automation-id="dateSectionDay-input"' in html
    assert 'data-automation-id="dateSectionYear-input"' in html
    assert 'type="radio" name="previous_worker"' in html
    assert 'data-wd-add="work"' in html and 'data-wd-add="edu"' in html
    assert 'data-automation-id="select-files"' in html
    assert 'data-automation-id="file-upload-input-ref"' in html
    assert "/static/workday.js" in html and "/static/mock.js" in html


def test_workday_values_live_in_named_inputs(ats):
    html = Browser(ats.url).get("/workday/556")
    for f in forms.schema("workday"):
        assert f'name="{f["name"]}"' in html, f["name"]
    # The phone code prompt starts with the United States chosen.
    assert 'name="phone_code" value="United States of America (+1)"' in html


def test_workday_static_assets_are_served(ats):
    b = Browser(ats.url)
    assert "initPrompt" in b.get("/static/workday.js")
    assert ".wd-popup" in b.get("/static/workday.css")
    assert "data-hd-slider" in b.get("/static/hard.js")


def _workday_fields() -> dict:
    return {"source": "LinkedIn", "previous_worker": "No",
            "country": "United States of America", "first_name": "Avery",
            "last_name": "Chen", "address1": "500 Main St", "city": "Springfield",
            "state": "Illinois", "postal_code": "62701", "email": "avery@example.com",
            "phone_type": "Mobile", "phone_code": "United States of America (+1)",
            "phone": "2125550142", "q_auth": "Yes", "q_sponsor": "No", "q_age": "Yes",
            "q_start": "05/24/2027", "q_grad": "05/2027", "terms": "yes",
            "work_1_title": "Software Engineering Intern"}


def test_workday_submit_is_validated_then_recorded(ats):
    b = Browser(ats.url, who="wd")
    status, body = b.json("/workday/557/submit", {})
    assert status in (400, 415, 422) or body.get("ok") is False
    assert ats.submissions() == []
    b.post("/workday/557/submit", _workday_fields(), {"resume": PDF})
    subs = ats.submissions(job="557", who="wd")
    assert len(subs) == 1
    assert subs[0]["fields"]["state"] == "Illinois"
    assert subs[0]["fields"]["work_1_title"] == "Software Engineering Intern"
    assert subs[0]["files"]["resume"]["filename"] == "Resume.pdf"


def test_workday_submit_without_resume_is_refused(ats):
    b = Browser(ats.url)
    with pytest.raises(urllib.error.HTTPError) as refused:
        b.post("/workday/558/submit", _workday_fields())
    assert refused.value.code == 422
    assert ats.submissions(job="558") == []


def test_hard_page_is_beyond_the_dom(ats):
    html = Browser(ats.url).get("/hard/600")
    assert "<canvas" in html and "data-hd-map" in html
    # The office names and two field labels exist only as pixels.
    assert "San Francisco" not in html
    assert "Graduation year" in html     # in the canvas's data attribute only
    assert re.search(r'<label[^>]*>[^<]*Graduation', html) is None
    # Icon-only buttons: no text, no aria-label, no title.
    buttons = re.findall(r'<button type="button" class="hd-icon"[^>]*>(.*?)</button>', html)
    assert len(buttons) == 3
    assert all("<svg" in b and "aria-label" not in b and "title" not in b for b in buttons)
    assert "data-hd-slider" in html and "data-hd-sig" in html and "data-hd-toggle" in html
    for name in ("office", "contact", "hours", "q7", "q8", "signed", "certify"):
        assert f'name="{name}"' in html


def test_hard_submission_is_recorded(ats):
    b = Browser(ats.url, who="hd")
    b.post("/hard/601/submit", {"first_name": "Avery", "office": "San Francisco",
                                "hours": "40"})
    assert "/hard/601/confirmation" in b.url
    subs = ats.submissions(job="601", who="hd")
    assert subs and subs[0]["fields"]["office"] == "San Francisco"
