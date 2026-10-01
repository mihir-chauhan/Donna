"""The real extension, in headless Chromium, walking the Workday-style mock
(tests/mock_ats/workday.py) through the autofill engine with no AI, no
navigator and no pilot: rules only.

What it has to cope with there: "Select One" buttons whose options exist only
while their popup is open, searchable prompts (one a category tree, one
arriving already holding a pill), dates typed into separate Month / Day /
Year boxes, radios, a "Select files" upload and a consent box, over four
"Save and Continue" steps. It must stop at Review, in front of Submit, with
the values the employer would receive in the mock's autosave, and without
ever sending the application.

The mock is only our idea of Workday, so the same extension is also run on a
real tenant's "My Information" page (tests/fixtures/workday_myinfo.html, a
trimmed capture), where the markup differs in ways that matter.

Plus the fieldmap rules those widgets rely on. The browser tests are skipped
when Playwright's Chromium is not installed.
"""
import contextlib
import os
import shutil
import socket
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ajap.fieldmap import derived_profile, expand_value, plan, profile_key_for

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Sam, as a profile set up before the screening defaults existed: no
# "how did you hear", no "previously employed", no phone type, and her state
# as its two-letter code.
PROFILE = {
    "first_name": "Sam", "last_name": "Lee", "email": "sam@example.com",
    "phone": "2125550100", "address": "123 Main St", "city": "Springfield",
    "state": "IL", "zip": "62701", "country": "United States",
    "linkedin": "https://linkedin.com/in/sam", "school": "State University",
    "degree": "B.S.", "major": "Computer Science", "grad_date": "May 2027",
    "work_authorization": "Yes", "needs_sponsorship": "Yes", "over_18": "Yes",
    "start_date": "May 20, 2027", "gender": "Female", "race": "Southeast Asian",
    "hispanic_or_latino": "No", "veteran_status": "No",
}


# ------------------------------------------------------------ fieldmap rules


def _field(label, **kw):
    return dict({"idx": 0, "tag": "input", "type": "text", "label": label}, **kw)


def test_phone_kind_and_code_are_not_the_phone_number():
    assert profile_key_for(_field("Phone Device Type*")) == "phone_type"
    assert profile_key_for(_field("Country Phone Code*")) == "phone_country_code"
    assert profile_key_for(_field("Phone Number*")) == "phone"
    assert profile_key_for(_field("Mobile phone")) == "phone"


def test_work_authorization_in_a_country_is_not_a_question_about_your_country():
    asked = _field("Are you legally authorized to work for Birch Technology in the "
                   "country for which you are applying now and in the future?*",
                   tag="button", type="select",
                   options=[{"value": o, "text": o} for o in ("Yes", "No")])
    assert profile_key_for(asked) == "work_authorization"
    act = plan([asked], {"work_authorization": "Yes", "country": "United States"})
    assert act["actions"][0]["option_text"] == "Yes"
    assert profile_key_for(_field("Will you require sponsorship to work in this "
                                  "country?")) == "needs_sponsorship"
    assert profile_key_for(_field("Country*")) == "country"


def test_the_phone_extension_is_left_blank_not_given_the_number():
    ext = _field("Phone Extension", name="extension", id="phoneNumber--extension")
    assert profile_key_for(ext) == "phone_extension"
    out = plan([ext], {"phone": "2125550100"})
    assert out["actions"] == []
    assert out["unfilled"][0]["leave_blank"] is True
    assert plan([ext], {"phone_extension": "42"})["actions"][0]["value"] == "42"
    # Not every "extension" is a phone's.
    assert profile_key_for(_field("Visa extension date")) != "phone_extension"


def test_optional_boxes_that_mean_no_are_left_unticked_without_asking():
    def box(label, **kw):
        return _field(label, type="checkbox", multi=True,
                      options=[{"value": "on", "text": label}], **kw)

    for field in (box("I have a preferred name"),
                  box("on", name="phone-sms-opt-in")):       # Workday's, unlabelled
        out = plan([field], {"preferred_name": "Sol"})
        assert out["actions"] == [], field
        assert out["unfilled"][0]["leave_blank"] is True, field
    # A required box, or any other question, is still yours to answer.
    out = plan([box("I am a current employee")], {})
    assert not out["unfilled"][0].get("leave_blank")


def test_how_did_you_hear_prefers_linkedin_then_the_company_site():
    def pick(options):
        f = _field("How Did You Hear About Us?*", tag="button", type="select",
                   options=[{"value": o, "text": o} for o in options])
        return plan([f], {})["actions"][0]["option_text"]

    tenant = ["51Job", "Agency", "Career Builder", "Career Fairs", "College Events",
              "Corporate Website", "DiversityJobs", "Employee Referral"]
    assert pick(tenant) == "Corporate Website"
    assert pick(tenant + ["LinkedIn"]) == "LinkedIn"
    assert pick(["Agency", "Company Website", "Other"]) == "Company Website"


def test_screening_defaults_fill_in_only_what_the_profile_lacks():
    out = derived_profile({"phone": "1"})
    assert out["how_did_you_hear"] == "LinkedIn"
    assert out["previously_employed"] == "No"
    assert out["phone_type"] == "Mobile"
    mine = derived_profile({"previously_employed": "Yes", "how_did_you_hear": "Indeed"})
    assert mine["previously_employed"] == "Yes"
    assert mine["how_did_you_hear"] == "Indeed"


def test_previously_worked_here_is_no_by_default_but_the_profile_wins():
    radio = _field("Have you previously worked for Northwind Traders?*", type="radio",
                   options=[{"value": "Yes", "text": "Yes"}, {"value": "No", "text": "No"}])
    act = plan([radio], {})["actions"][0]
    assert (act["key"], act["option_text"]) == ("previously_employed", "No")
    act = plan([radio], {"previously_employed": "Yes"})["actions"][0]
    assert act["option_text"] == "Yes"


def test_select_one_options_match_profile_spellings():
    def pick(label, options, profile):
        f = _field(label, tag="button", type="select", role="button",
                   options=[{"value": o, "text": o} for o in options])
        return plan([f], profile)["actions"][0]["option_text"]

    countries = ["Canada", "United Kingdom", "United States of America"]
    assert pick("Country*", countries, {"country": "United States"}) == \
        "United States of America"
    assert pick("State*", ["Illinois", "Indiana", "Iowa"], {"state": "IL"}) == "Illinois"
    assert pick("Phone Device Type*", ["Home", "Mobile", "Work"], {}) == "Mobile"
    assert pick("Veteran Status", ["I am not a veteran", "I am a veteran but not a "
                                   "protected veteran", "I do not wish to self-identify"],
                {"veteran_status": "No"}) == "I am not a veteran"
    assert pick("Degree*", ["Bachelor of Arts (BA)", "Bachelor of Science (BS)"],
                {"degree": "B.S."}) == "Bachelor of Science (BS)"


def test_a_searchable_phone_code_prefers_your_country_over_the_bare_code():
    f = _field("Country Phone Code*", role="combobox", is_typeahead=True)
    act = plan([f], {"phone_country_code": "+1", "country": "United States"})["actions"][0]
    assert act["kind"] == "combobox" and act["value"] == "+1"
    assert "United States of America" in act["priority"]


def test_segmented_dates_get_a_date_from_any_profile_spelling():
    for value, iso in (("May 2027", "2027-05-01"), ("05/2027", "2027-05-01"),
                       ("2027-05", "2027-05-01"), ("May 20, 2027", "2027-05-20"),
                       ("05/20/2027", "2027-05-20")):
        f = _field("Expected graduation date*", type="date")
        act = plan([f], {"grad_date": value})["actions"][0]
        assert act["value"] == iso, value
    assert "Illinois" in expand_value("state", "IL")


def test_the_extension_reads_a_date_in_every_spelling_it_is_given(tmp_path):
    """parseDate, run in node: what fill_field hands a segmented date (an
    answer you typed, a saved one) is not always the ISO date plan() sends."""
    import json
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    with open(os.path.join(ROOT, "extension", "content.js"), encoding="utf-8") as fh:
        src = fh.read()
    body = src[src.index("  const MONTHS = ["):src.index("function parseDate")]
    body += src[src.index("function parseDate"):].split("\n  }\n", 1)[0] + "\n  }\n"
    harness = tmp_path / "dates.js"
    harness.write_text(body + "console.log(JSON.stringify(process.argv.slice(2)"
                              ".map(parseDate)));")
    values = ["2027-05-20", "05/20/2027", "5/2027", "May 2027", "Sept 1, 2027",
              "2027", "soon"]
    out = subprocess.run([node, str(harness)] + values, capture_output=True,
                         text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = [d and "/".join((d["MM"], d["DD"], d["YYYY"])) for d in json.loads(out.stdout)]
    assert got == ["05/20/2027", "05/20/2027", "05/01/2027", "05/01/2027",
                   "09/01/2027", "/01/2027", None]


# ------------------------------------------------ the real extension, live


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def _chromium():
    """Headless Chromium with a copy of the extension loaded and a bridge of
    its own: yields (browser context, bridge, scratch dir)."""
    sync_api = pytest.importorskip("playwright.sync_api")
    from ajap import bridge as bridge_mod
    tmp = tempfile.mkdtemp(prefix="ajap-wd-")
    ext = os.path.join(tmp, "extension")
    shutil.copytree(os.path.join(ROOT, "extension"), ext,
                    ignore=shutil.ignore_patterns("bridge_port.json"))
    bridge = bridge_mod.Bridge(port=_free_port(), extension_dir=ext)
    assert bridge.start(), bridge.bind_error
    pw = ctx = None
    try:
        try:
            pw = sync_api.sync_playwright().start()
            ctx = pw.chromium.launch_persistent_context(
                os.path.join(tmp, "profile"), channel="chromium", headless=True,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}"],
                viewport={"width": 1280, "height": 900})
        except Exception as e:                       # pragma: no cover
            pytest.skip(f"no Chromium for Playwright: {e}")
        yield ctx, bridge, tmp
    finally:
        if ctx is not None:
            ctx.close()
        if pw is not None:
            pw.stop()
        bridge.stop()
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------- real Workday markup
#
# tests/fixtures/workday_{myinfo,experience,questions}.html are a real
# tenant's first three steps (see their headers). What the mock does not have
# and the real "My Information" page does: a
# Settings button in the site header that is a listbox button too, a bare
# <input> mirroring each "Select One" beside it, a prompt whose box has no
# combobox role and whose pill is a role=option inside a role=listbox, a
# "Phone Extension" box, an optional "I have a preferred name" box and an
# unlabelled SMS opt-in.


class _Fixture(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        # .../experience and .../questions are steps 2 and 3; the rest step 1.
        step = self.path.split("?")[0].rsplit("/", 1)[-1]
        name = step if step in ("experience", "questions") else "myinfo"
        with open(os.path.join(ROOT, "tests", "fixtures", f"workday_{name}.html"),
                  "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


_DOM = """() => {
  const v = (id) => document.getElementById(id);
  return {
    source: v("source--source").innerText, state: v("address--countryRegion").innerText,
    state_label: v("address--countryRegion").getAttribute("aria-label"),
    country: v("country--country").innerText,
    phone_type: v("phoneNumber--phoneType").innerText,
    phone: v("phoneNumber--phoneNumber").value,
    extension: v("phoneNumber--extension").value,
    code_box: v("phoneNumber--countryPhoneCode").value,
    pills: Array.from(document.querySelectorAll('[data-automation-id="selectedItem"]'))
      .map((p) => p.innerText.trim()),
    first: v("name--legalName--firstName").value,
    address: v("address--addressLine1").value, zip: v("address--postalCode").value,
    worked_before: (document.querySelector('[name=candidateIsPreviousWorker]:checked')
                    || {}).value || "",
    preferred: v("name--preferredCheck").checked,
    sms: document.querySelector('[data-automation-id="phone-sms-opt-in"]').checked,
    mirrors: Array.from(document.querySelectorAll("button[aria-haspopup=listbox] + input"))
      .map((i) => !!i.value),
    popups: document.querySelectorAll("body > div > [role=listbox], " +
                                      "[data-automation-id=activeListContainer]").length,
    prompt_opened: document.body.dataset.promptOpened || "0",
    next_clicks: document.body.dataset.nextClicks || "0",
  };
}"""


def _fill(bridge):
    """(autofill report, form read back, page state) once the page answers
    and its own page-load fill is done."""
    state = None
    deadline = time.time() + 30
    while time.time() < deadline and not (state and not state.get("filling")):
        state = bridge.run_command("page_state", {}, timeout=5.0)
        time.sleep(0.5)
    assert state, "the extension never answered"
    report = bridge.run_command("autofill_now", {}, timeout=90.0)
    form = bridge.run_command("read_form", {}, timeout=20.0)
    return report, form, bridge.run_command("page_state", {}, timeout=10.0)


def test_real_workday_markup_is_read_and_filled_like_the_mock():
    from ajap import flow
    server = ThreadingHTTPServer(("127.0.0.1", _free_port()), _Fixture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/BirchTech/job/R7031/apply"
    try:
        with _chromium() as (ctx, bridge, _tmp):
            bridge.set_job(url, dict(PROFILE), never_submit=True,
                           checkbox_mode="consent")
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded")
            report, form, after = _fill(bridge)
            dom = page.evaluate(_DOM)
            page.close()
            # The same page for someone whose profile has no address at all.
            bridge.set_job(url + "?sparse", {"first_name": "Sam"},
                           never_submit=True, checkbox_mode="consent")
            page = ctx.new_page()
            page.goto(url + "?sparse", wait_until="domcontentloaded")
            _, sparse_form, sparse = _fill(bridge)
            sparse_dom = page.evaluate(_DOM)
    finally:
        server.shutdown()

    fields = {f["label"].rstrip("*"): f for f in form["fields"]}
    # The header's Settings listbox button and the mirror inputs are not
    # questions; each "Select One" is, once, under its own label.
    assert [f["label"] for f in form["fields"]].count("State*") == 1
    assert "Settings" not in fields and len(form["fields"]) == 15
    assert fields["State"]["type"] == "select" and fields["State"]["required"]
    assert fields["Phone Device Type"]["options"] == ["Fax", "Landline", "Mobile", "Pager"]

    # "Select One" buttons: picked from their popup, which is closed again.
    assert dom["state"] == "Illinois" and dom["state_label"] == "State Illinois Required"
    assert dom["phone_type"] == "Mobile"
    assert dom["country"] == "United States of America"      # as the page had it
    # No LinkedIn on this tenant's list: the corporate site is the fallback.
    assert dom["source"] == "Corporate Website"
    assert dom["mirrors"] == [True, True, True, True] and dom["popups"] == 0

    # The prompt arrived holding its pill: filled, never opened, never typed in.
    assert dom["pills"] == ["United States of America (+1)"]
    assert dom["code_box"] == "" and dom["prompt_opened"] == "0"
    assert fields["Country Phone Code"]["value"] == "United States of America (+1)"

    # The number goes in Phone Number only; the two optional boxes stay clear
    # and are not questions for review.
    assert dom["phone"] == "2125550100" and dom["extension"] == ""
    assert not dom["preferred"] and not dom["sms"]
    left = {u["label"]: u for u in report["unfilled"]}
    assert all(u["leave_blank"] for u in left.values()), left
    assert set(left) == {"I have a preferred name", "Phone Extension", "on"}

    assert dom["worked_before"] == "false"                    # "No"
    assert (dom["first"], dom["address"], dom["zip"]) == ("Sam", "123 Main St", "62701")

    # Everything required is in, so the way on is Save and Continue (which
    # nothing here pressed).
    assert after["unfilled_required"] == 0
    go = flow.decide(after)
    assert (go.intent, go.label) == (flow.CLICK, "Save and Continue")
    assert dom["next_clicks"] == "0"

    # A required "Select One" nobody could answer counts as an empty required
    # field, so Next is not pressed over it: State, with Last Name, Postal
    # Code and Phone Number.
    state = next(f for f in sparse_form["fields"] if f["label"] == "State*")
    assert state["value"] == "" and sparse_dom["state"] == "Select One"
    assert sparse["unfilled_required"] == 4
    assert flow.decide(sparse).intent == flow.STOP
    assert sparse_dom["next_clicks"] == "0"


@contextlib.contextmanager
def _real_pages():
    """The fixtures served, and a browser: yields open(step, profile, js,
    **job) -> (autofill report, form read back, page state, js's result)."""
    server = ThreadingHTTPServer(("127.0.0.1", _free_port()), _Fixture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}/BirchTech/job/R7031/"
    try:
        with _chromium() as (ctx, bridge, tmp):
            def open_step(step, profile, js, again=False, **job):
                url = base + step
                bridge.set_job(url, dict(profile), never_submit=True,
                               checkbox_mode="consent", **job)
                page = ctx.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded")
                    report, form, state = _fill(bridge)
                    if again:           # a second pass over the same page
                        report = bridge.run_command("autofill_now", {}, timeout=90.0)
                    return report, form, state, page.evaluate(js)
                finally:
                    page.close()
            yield open_step, tmp
    finally:
        server.shutdown()


_QUESTIONS_DOM = """() => ({
  date: document.body.dataset.date || "",
  typed: Array.from(document.querySelectorAll("input[role=spinbutton]")).map((i) => i.value),
  box: (() => { const r = document.querySelector("input[role=spinbutton]")
                  .getBoundingClientRect(); return [r.width, r.height]; })(),
  picked: Array.from(document.querySelectorAll("button[aria-haspopup=listbox]"))
    .filter((b) => b.closest("fieldset")).map((b) => b.innerText),
})"""

AUTHORIZED = ("Are you legally authorized to work for Birch Technology in the "
              "country for which you are applying now and in the future?*")
SPONSORSHIP = ("Will you now or in the future require sponsorship for employment "
               "visa status?*")
START = "What is your desired start date?"


def test_real_question_dropdowns_are_named_and_required_by_their_legend():
    with _real_pages() as (open_step, _tmp):
        report, form, state, dom = open_step("questions", PROFILE, _QUESTIONS_DOM)
    fields = {f["label"]: f for f in form["fields"]}
    # Each button's own aria-label is only " Select One Required": the
    # question is the legend of the fieldset around it, asterisk and all.
    assert len(form["fields"]) == 9
    assert not [label for label in fields if not label or "Select One" in label]
    for question in (AUTHORIZED, SPONSORSHIP):
        assert fields[question]["type"] == "select" and fields[question]["required"]
        assert fields[question]["value"] == "Yes"
    hybrid = next(f for label, f in fields.items() if "hybrid workplace" in label)
    assert hybrid["required"] and hybrid["value"] == "Yes"
    assert not fields["Are you willing to relocate?"]["required"]
    assert fields["Have you previously been employed by Hollis Group?"]["value"] == "No"
    # The two about relatives are required and nobody's to guess: left empty,
    # counted, and handed over as questions.
    left = {u["label"]: u for u in report["unfilled"]}
    relatives = [u for label, u in left.items() if "relatives" in label]
    assert len(relatives) == 2 and all(u["required"] for u in relatives)
    assert state["unfilled_required"] == 2


def test_a_real_segmented_date_is_filled_and_read_back_from_its_display():
    with _real_pages() as (open_step, _tmp):
        runs = {mode: open_step("questions" + mode, PROFILE, _QUESTIONS_DOM)
                for mode in ("", "?keys", "?dead")}
    for mode in ("", "?keys"):
        # Whether the widget takes its digits from the input event or from
        # the keydown, each digit lands once.
        report, form, _state, dom = runs[mode]
        assert dom["box"] == [0, 0], "the fixture's boxes should be invisible"
        assert dom["date"] == "05/20/2027", (mode, dom)
        field = next(f for f in form["fields"] if f["label"] == START)
        assert (field["type"], field["required"]) == ("date", False)
        assert field["value"] == "05/20/2027", mode
        filled = {f["label"]: f["value"] for f in report["filled"]}
        assert filled[START] == "05/20/2027", mode

    # A widget that takes nothing: the date is not claimed. It comes back
    # empty and as a question, whatever text is sitting in its boxes.
    report, form, _state, dom = runs["?dead"]
    assert dom["date"] == "MM/DD/YYYY"
    field = next(f for f in form["fields"] if f["label"] == START)
    assert field["value"] == ""
    assert START not in {f["label"] for f in report["filled"]}
    left = next(u for u in report["unfilled"] if u["label"] == START)
    assert "date would not go in" in left["why"] and not left["leave_blank"]


_UPLOADS_DOM = """() => ({
  uploads: document.body.dataset.uploads || "0",
  listed: Array.from(document.querySelectorAll('[data-automation-id="file-upload-item-name"]'))
    .map((n) => n.innerText),
  in_input: document.querySelector("input[type=file]").files.length,
})"""


def test_a_resume_the_draft_already_holds_is_not_uploaded_again():
    with _real_pages() as (open_step, tmp):
        def resume(name):
            path = os.path.join(tmp, name)
            with open(path, "wb") as fh:
                fh.write(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
            return path

        held = open_step("experience", PROFILE, _UPLOADS_DOM, again=True,
                         resume_path=resume("Resume.pdf"))
        first = open_step("experience?empty", PROFILE, _UPLOADS_DOM, again=True,
                          resume_path=resume("Resume.pdf"))
        other = open_step("experience", PROFILE, _UPLOADS_DOM, again=True,
                          resume_path=resume("Resume_2027.pdf"))

    # The draft lists Resume.pdf beside an empty input (Workday uploads at
    # once and keeps the list): that is the resume, already in.
    report, form, state, dom = held
    assert dom == {"uploads": "0", "listed": ["Resume.pdf"], "in_input": 0}
    slot = report["file_slots"][0]
    assert (slot["label"], slot["kind"]) == ("Resume/CV", "resume")
    assert (slot["filled"], slot["name"], slot["source"]) == (True, "Resume.pdf", "page")
    assert [f["value"] for f in form["fields"] if f["type"] == "file"] == ["Resume.pdf"]

    # A first visit uploads it once, and a second pass does not send another.
    report, _form, _state, dom = first
    assert dom == {"uploads": "1", "listed": ["Resume.pdf"], "in_input": 0}
    slot = report["file_slots"][0]
    assert (slot["filled"], slot["name"], slot["source"]) == (True, "Resume.pdf", "profile")

    # A draft holding some other document still gets this resume, once.
    _report, _form, _state, dom = other
    assert dom["uploads"] == "1" and dom["listed"] == ["Resume.pdf", "Resume_2027.pdf"]

    # The page's "Add" sections are named for review by their headings.
    assert held[0]["empty_sections"] == ["Work Experience", "Education",
                                         "Languages", "Websites"]


def test_a_file_the_page_already_held_is_recorded_as_the_pages(store):
    from ajap.config import AppConfig
    from ajap.deterministic import AutofillAgent
    agent = AutofillAgent(store, AppConfig(engine="autofill"), bridge=None)
    slot = {"label": "Resume/CV", "index": 4, "kind": "resume", "required": False,
            "filled": True, "name": "Resume.pdf"}
    assert agent._file_slot({"id": "x"}, dict(slot, source="page"), 2) == []
    assert (agent._answers[0]["value"], agent._answers[0]["source"]) == \
        ("Resume.pdf", "page")
    agent._file_slot({"id": "x"}, slot, 2)          # an older extension: no source
    assert agent._answers[0]["source"] == "profile"


# --------------------------------------------------------------- the walk

_WALK = {}


def _walk():
    """One walk for the whole module (it takes the better part of a minute),
    run from inside a test so the suite's autouse guards are in force."""
    if _WALK:
        return _WALK
    from ajap.config import AppConfig
    from ajap.db import Store
    from ajap.deterministic import AutofillAgent
    from tests.mock_ats import MockATS

    with _chromium() as (ctx, bridge, tmp):
        store = Store(db_path=os.path.join(tmp, "t.db"))
        store.profile_set_many(PROFILE)
        resume = os.path.join(tmp, "Resume.pdf")
        with open(resume, "wb") as fh:
            fh.write(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
        store.add_doc("resume", "Resume", resume)
        ats = MockATS().start()
        url = f"{ats.url}/workday/301"
        listing = {"id": "mock:wd301", "url": url, "company": "Northwind Traders",
                   "title": "Software Engineering Intern"}
        store.upsert_listing(listing, "queued")
        cfg = AppConfig(engine="autofill", use_local_ai=False,
                        cover_letter_engine="off", walk_pages=True, never_submit=True,
                        page_load_secs=1, page_change_secs=6, page_arrive_secs=12,
                        autofill_wait_secs=10, autofill_command_secs=40,
                        use_pilot=False, navigator_max_steps=0)
        try:
            # Strict matching (closest_match off): every pick here is exact.
            bridge.set_job(url, store.profile_all(), resume_path=resume,
                           never_submit=True, checkbox_mode="consent")
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded")
            result = AutofillAgent(store, cfg, bridge).apply(listing)
            _WALK.update(
                result=result,
                answers={a["label"].rstrip("*"): a for a in result.answers},
                items=store.review_items(listing["id"]),
                draft=ats.state.drafts.get("workday/301", {}).get("1", {}),
                submissions=list(ats.state.submissions),
                review=page.inner_text("#wd-review"))
        finally:
            ats.stop()
            store.close()
    return _WALK


def test_the_walk_reaches_review_and_stops_before_submit():
    walk = _walk()
    result = walk["result"]
    assert result.status == "prepared", result.reason
    assert result.at_submit and result.submit_label == "Submit", result.reason
    assert walk["submissions"] == []
    assert "Review your application" in walk["review"]
    # Nothing required was left as a question.
    questions = [i["question"] for i in walk["items"] if i["kind"] == "question"]
    assert not [q for q in questions if "(required)" in q], questions
    # The "Add" sections are not filled, and review says so.
    notes = {i["question"] for i in walk["items"] if i["kind"] == "note"}
    assert {"Work Experience (left empty)", "Education (left empty)"} <= notes


def test_select_one_buttons_prompts_and_radios_hold_the_right_values():
    draft = _walk()["draft"]
    assert draft["country"] == "United States of America"
    assert draft["state"] == "Illinois"
    assert draft["phone_type"] == "Mobile"
    assert draft["phone"] == "2125550100"
    # Arrived holding a pill: kept, and the phone number never went in.
    assert draft["phone_code"] == "United States of America (+1)"
    assert draft["previous_worker"] == "No"
    assert draft["source"] == "LinkedIn"          # found inside Job Board
    assert draft["address1"] == "123 Main St"


def test_experience_questions_and_disclosures_hold_the_right_values():
    draft = _walk()["draft"]
    assert (draft["resume"] or {}).get("filename") == "Resume.pdf"
    assert draft["linkedin"] == "https://linkedin.com/in/sam"
    assert draft["q_auth"] == "Yes" and draft["q_sponsor"] == "Yes"
    assert draft["q_age"] == "Yes"
    assert draft["q_start"] == "05/20/2027"
    assert draft["q_grad"] == "05/2027"
    assert draft["gender"] == "Female"
    assert draft["hispanic"] == "No"
    assert draft["ethnicity"] == "Asian"
    assert draft["veteran"] == "I am not a veteran"
    assert draft["terms"] == ["yes"]


def test_the_recap_names_each_widget_by_its_question():
    answers = _walk()["answers"]
    assert answers["Country"]["value"] == "United States of America"
    assert answers["Phone Device Type"]["value"] == "Mobile"
    assert answers["Country Phone Code"]["value"] == "United States of America (+1)"
    assert answers["Phone Number"]["value"] == "2125550100"
    assert answers["When are you available to start?"]["value"] == "05/20/2027"
    assert answers["Expected graduation date"]["value"] == "05/2027"
    assert not any(a.get("note", "").startswith("did not stick")
                   for a in answers.values()), answers
