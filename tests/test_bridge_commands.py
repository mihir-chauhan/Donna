"""The extension <-> bridge command contract.

What these pin down, each of which was a live bug:
  * a result arriving after its command timed out must not be read as the
    answer to the NEXT command (ids are echoed and stale ones dropped);
  * a tab left over from the previous job must not take the new job's first
    command (the bridge hands commands to the owner only);
  * `submit` reaches the page only after authorize_submit, exactly once;
  * files go out under their real name and type, and only for an armed job;
  * Q&A memory answers what the profile cannot, marked source "qa".
"""
import json
import re
import sys
import threading
import time
import types
import urllib.error
import urllib.request

import pytest

from ajap import bridge as bridge_mod
from ajap.bridge import Bridge, BridgeState, enrich_plan, file_kind


@pytest.fixture
def bridge():
    b = Bridge(port=0)
    assert b.start()
    yield b
    b.stop()


def _get(bridge, path):
    with urllib.request.urlopen(
            f"http://127.0.0.1:{bridge.port}{path}", timeout=5) as r:
        return r.read(), r


def _post(bridge, path, payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:{bridge.port}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read())


def _armed(owner="tab-a"):
    state = BridgeState()
    state.set_job("https://x.com/jobs/1", {})
    assert state.claim(owner)
    return state


def _ask(state, name="page_state", payload=None, timeout=2.0):
    """Run a command on a thread; returns (thread, box) where box gets the result."""
    box = {}

    def go():
        box["result"] = state.run_command(name, payload or {}, timeout)
    t = threading.Thread(target=go)
    t.start()
    return t, box


# ------------------------------------------------------------ id echo

def test_a_result_is_matched_to_its_command_by_id():
    state = _armed()
    t, box = _ask(state)
    cmd = state.take_command(2.0, token="tab-a")
    assert cmd["name"] == "page_state" and cmd["id"]
    assert state.deliver_result({"url": "u"}, cmd["id"])
    t.join()
    assert box["result"] == {"url": "u"}


def test_a_late_result_is_not_taken_as_the_next_answer():
    state = _armed()
    t, box = _ask(state, "read_form", timeout=0.2)
    first = state.take_command(2.0, token="tab-a")
    t.join()
    assert box["result"] is None                 # timed out
    t2, box2 = _ask(state, "page_state")
    second = state.take_command(2.0, token="tab-a")
    # The slow answer to read_form turns up now — and must be dropped.
    assert not state.deliver_result({"fields": ["stale"]}, first["id"])
    assert state.deliver_result({"url": "fresh"}, second["id"])
    t2.join()
    assert box2["result"] == {"url": "fresh"}


def test_a_result_without_an_id_is_dropped():
    state = _armed()
    t, box = _ask(state, timeout=0.3)
    state.take_command(2.0, token="tab-a")
    assert not state.deliver_result({"url": "u"})
    t.join()
    assert box["result"] is None


def test_results_travel_over_http_with_their_id(bridge):
    bridge.set_job("https://x.com/jobs/1", {})
    assert bridge.claim("tab-a")
    box = {}
    t = threading.Thread(target=lambda: box.update(
        r=bridge.run_command("page_text", {}, timeout=5.0)))
    t.start()
    body, _ = _get(bridge, "/command?token=tab-a")
    cmd = json.loads(body)
    stale = _post(bridge, "/command_result", {"id": cmd["id"] + 99, "result": {}})
    assert stale["accepted"] is False
    ok = _post(bridge, "/command_result", {"id": cmd["id"], "token": "tab-a",
                                           "result": {"text": "posting"}})
    assert ok["accepted"] is True
    t.join()
    assert box["r"] == {"text": "posting"}


# ------------------------------------------------------------ ownership

def test_only_the_owner_is_handed_a_command():
    state = _armed("owner")
    t, box = _ask(state)
    assert state.take_command(0.2, token="someone-else") is None
    assert state.take_command(0.2, token="") is None
    cmd = state.take_command(1.0, token="owner")      # still there for the owner
    assert cmd is not None
    state.deliver_result({"ok": 1}, cmd["id"])
    t.join()


def test_the_previous_jobs_tab_cannot_take_the_new_jobs_first_command():
    state = _armed("old-tab")
    state.set_job("https://x.com/jobs/2", {})        # next application
    assert state.claim("new-tab")
    t, box = _ask(state)
    assert state.take_command(0.2, token="old-tab") is None
    cmd = state.take_command(1.0, token="new-tab")
    assert cmd["name"] == "page_state"
    state.deliver_result({"url": "2"}, cmd["id"])
    t.join()
    assert box["result"] == {"url": "2"}


def test_a_waiting_tab_that_loses_the_job_gets_nothing():
    """The ownership check happens at the moment of taking, not only on entry."""
    state = _armed("old-tab")
    got = {}
    waiter = threading.Thread(target=lambda: got.update(
        cmd=state.take_command(1.0, token="old-tab")))
    waiter.start()
    time.sleep(0.1)
    state.set_job("https://x.com/jobs/2", {})
    state.claim("new-tab")
    t, _ = _ask(state, timeout=0.5)
    waiter.join()
    assert got["cmd"] is None
    t.join()


# ------------------------------------------------------------ submit

def test_submit_is_refused_without_authorization_and_never_sent():
    state = _armed()
    result = state.run_command("submit", {}, 0.5)
    assert result["clicked"] is None and "not authorized" in result["error"]
    assert state.command is None


def test_authorization_lets_exactly_one_submit_through():
    state = _armed()
    assert state.authorize_submit("https://x.com/jobs/1")
    t, box = _ask(state, "submit")
    cmd = state.take_command(1.0, token="tab-a")
    assert cmd["payload"]["authorized"] is True
    state.deliver_result({"clicked": "Submit application", "error": None}, cmd["id"])
    t.join()
    assert box["result"]["clicked"] == "Submit application"
    # Re-armed: the next one needs a fresh authorization.
    again = state.run_command("submit", {}, 0.2)
    assert again["clicked"] is None


def test_authorization_is_for_the_armed_job_only():
    state = _armed()
    assert not state.authorize_submit("https://x.com/jobs/other")
    assert state.authorize_submit("")               # "" means the armed job
    state.set_job("https://x.com/jobs/2", {})
    assert state.submit_authorized is False         # a job change re-arms
    state.clear_job()
    assert not state.authorize_submit("")


def test_an_extension_cannot_forge_authorization():
    """`authorized` is set by the bridge; whatever the caller passes is replaced."""
    state = _armed()
    result = state.run_command("submit", {"authorized": True}, 0.2)
    assert result["clicked"] is None


# ------------------------------------------------------------ files

def test_a_resume_goes_out_with_its_own_name_and_type(bridge, tmp_path):
    doc = tmp_path / "resume.docx"
    doc.write_bytes(b"PK fake docx")
    bridge.set_job("https://x.com/jobs/1", {}, resume_path=str(doc))
    body, r = _get(bridge, "/file/resume?listing=L1")
    assert body == b"PK fake docx"
    assert r.headers["X-Filename"] == "resume.docx"
    assert "wordprocessingml" in r.headers["Content-Type"]


def test_the_resume_falls_back_to_the_uploaded_documents(bridge, store, tmp_path):
    pdf = tmp_path / "mine.pdf"
    pdf.write_bytes(b"%PDF")
    store.add_doc("resume", "Resume", str(pdf))
    bridge.state.db_path = store.db_path
    bridge.set_job("https://x.com/jobs/1", {})
    _, r = _get(bridge, "/file/resume")
    assert r.headers["X-Filename"] == "mine.pdf"


def test_the_cover_letter_comes_from_the_coverletter_module(bridge, tmp_path,
                                                             monkeypatch):
    letter = tmp_path / "Acme cover letter.pdf"
    letter.write_bytes(b"%PDF letter")
    fake = types.ModuleType("ajap.coverletter")
    fake.file_path = lambda listing_id: str(letter) if listing_id == "L1" else None
    monkeypatch.setitem(sys.modules, "ajap.coverletter", fake)
    import ajap
    monkeypatch.setattr(ajap, "coverletter", fake, raising=False)
    bridge.set_job("https://x.com/jobs/1", {})

    body, r = _get(bridge, "/file/cover_letter?listing=L1")
    assert body == b"%PDF letter"
    assert r.headers["X-Filename"] == "Acme cover letter.pdf"
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(bridge, "/file/cover_letter?listing=L2")
    assert exc.value.code == 404


def test_a_missing_cover_letter_module_is_a_404_not_a_crash(bridge, monkeypatch):
    monkeypatch.setitem(sys.modules, "ajap.coverletter", None)   # import fails
    bridge.set_job("https://x.com/jobs/1", {})
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(bridge, "/file/cover_letter?listing=L1")
    assert exc.value.code == 404


def test_unknown_document_kinds_are_not_served(bridge):
    bridge.set_job("https://x.com/jobs/1", {})
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(bridge, "/file/..%2Fetc%2Fpasswd")
    assert exc.value.code == 404


# ------------------------------------------------------------ port

def test_the_bridge_publishes_its_port(bridge):
    body, r = _get(bridge, "/ext/config")
    assert json.loads(body) == {"port": bridge.port}
    assert r.headers.get("Access-Control-Allow-Origin") == "*"


def test_a_real_port_is_written_for_the_extension(tmp_path, monkeypatch):
    target = tmp_path / "bridge_port.json"
    monkeypatch.setattr(bridge_mod, "PORT_FILE", str(target))
    probe = Bridge(port=0)
    assert probe.start()
    port = probe.port
    probe.stop()
    assert not target.exists()          # ephemeral ports are never published
    real = Bridge(port=port)
    try:
        assert real.start()
        assert json.loads(target.read_text()) == {"port": port}
    finally:
        real.stop()


def test_a_foreign_process_on_the_port_points_at_settings():
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))        # bound, not listening: nothing answers
    try:
        b = Bridge(port=sock.getsockname()[1])
        assert not b.start()
        assert "Bridge port" in b.bind_error and "Settings" in b.bind_error
    finally:
        sock.close()


# ------------------------------------------------------------ plan enrichment

FIELDS = [
    {"idx": 0, "type": "email", "label": "Email", "required": True},
    {"idx": 1, "type": "textarea", "label": "Why do you want to work here?",
     "required": True},
    {"idx": 2, "type": "select", "label": "Are you open to relocation?",
     "options": [{"value": "", "text": "Select..."},
                 {"value": "y", "text": "Yes"}, {"value": "n", "text": "No"}]},
    {"idx": 3, "type": "text", "label": "Favourite colour"},
    {"idx": 4, "type": "file", "label": "Cover Letter"},
    {"idx": 5, "type": "file", "label": "Resume/CV", "required": True},
]


def _plan(qa):
    from ajap import fieldmap
    result = fieldmap.plan(FIELDS, {"email": "m@example.com"},
                           resume_path="/tmp/r.pdf")
    return enrich_plan(FIELDS, result, qa_lookup=qa.get)


def test_profile_answers_are_marked_as_such():
    out = _plan({})
    email = next(a for a in out["actions"] if a["idx"] == 0)
    assert (email["source"], email["flagged"], email["required"]) == (
        "profile", False, True)


def test_qa_memory_answers_what_the_profile_cannot():
    out = _plan({"Why do you want to work here?": "The robotics work.",
                 "Are you open to relocation?": "Yes"})
    by_idx = {a["idx"]: a for a in out["actions"]}
    assert by_idx[1]["kind"] == "text" and by_idx[1]["source"] == "qa"
    assert by_idx[1]["value"] == "The robotics work."
    assert by_idx[2]["kind"] == "option" and by_idx[2]["option_value"] == "y"
    assert by_idx[2]["source"] == "qa"
    assert [u["idx"] for u in out["unfilled"]] == [3, 4]


def test_a_remembered_answer_that_matches_no_option_is_left_alone():
    out = _plan({"Are you open to relocation?": "Only to Boston"})
    assert 2 in [u["idx"] for u in out["unfilled"]]


def test_every_leftover_carries_its_field_index():
    out = _plan({})
    assert [u["idx"] for u in out["unfilled"]] == [1, 2, 3, 4]
    assert out["unfilled"][0]["label"] == "Why do you want to work here?"


def test_file_slots_say_which_document_each_wants():
    slots = {s["idx"]: s for s in _plan({})["file_slots"]}
    assert slots[4]["kind"] == "cover_letter"
    assert slots[5]["kind"] == "resume" and slots[5]["required"] is True


def test_an_approximate_choice_is_flagged_as_closest():
    from ajap import fieldmap
    fields = [{"idx": 0, "type": "select", "label": "School",
               "options": [{"value": "1", "text": "State University"}]}]
    result = fieldmap.plan(fields, {"school": "State University Springfield"},
                           closest_match=True)
    action = enrich_plan(fields, result)["actions"][0]
    assert action["source"] == "closest" and action["flagged"] is True


def test_file_kind_reads_the_label():
    assert file_kind({"label": "Unofficial transcript"}) == "transcript"
    assert file_kind({"label": "Portfolio"}) == "other"
    assert file_kind({"label": "Attach"}, planned_resume=True) == "resume"


def test_plan_over_http_consults_qa_memory(bridge, store):
    store.qa_save("Why do you want to work here?", "The robotics work.")
    bridge.state.db_path = store.db_path
    bridge.set_job("https://x.com/jobs/1", {"email": "m@example.com"})
    data = _post(bridge, "/plan", {"fields": FIELDS[:2]})
    sources = {a["idx"]: a["source"] for a in data["actions"]}
    assert sources == {0: "profile", 1: "qa"}
    assert data["resume_url"] == ""


# ---------------------------------------------- what the content script reads
#
# content.js has no DOM to run in here; these pin the fixes found on a live
# Greenhouse form (job-boards.greenhouse.io, 2026), each verified in Chromium.

def _content_js() -> str:
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "extension", "content.js"), encoding="utf-8") as fh:
        return fh.read()


def test_react_selects_hidden_required_input_is_not_a_field():
    """Each react-select carries an aria-hidden, tabindex=-1 `required` input.
    Collected, it became a duplicate question labelled with the dropdown's own
    chosen value ("Springfield, Illinois, United States" twice over)."""
    src = _content_js()
    assert re.search(r'function isShadowInput\(el\) \{\s*return el\.getAttribute'
                     r'\("aria-hidden"\) === "true" && el\.tabIndex < 0;', src)
    collect = src[src.index("function collect()"):src.index("function collectControls")]
    assert "if (isShadowInput(el) || isHoneypot(el)) return;" in collect


def test_an_upload_is_labelled_by_its_question_not_its_button():
    src = _content_js()
    collect = src[src.index("function collect()"):src.index("function collectControls")]
    assert 'type === "file" ? fileLabel(el) : labelFor(el)' in collect


def test_an_upload_whose_input_vanished_is_still_reported():
    """Greenhouse replaces the resume input with a filename chip; the second
    autofill pass must still report the resume as attached."""
    src = _content_js()
    run = src[src.index("async function run()"):src.index("function rememberUploads")]
    assert "out.file_slots = rememberUploads(out.file_slots);" in run
    assert "name: filled ? currentValue(target) :" in run


def test_greenhouse_resume_slot_is_the_resume():
    fields = [{"idx": 8, "type": "file", "tag": "input", "id": "resume",
               "label": "Resume/CV*", "required": True},
              {"idx": 9, "type": "file", "tag": "input", "id": "cover_letter",
               "label": "Cover Letter"}]
    from ajap import fieldmap
    result = enrich_plan(fields, fieldmap.plan(fields, {}, resume_path="/r.pdf"))
    assert [a["idx"] for a in result["actions"] if a["kind"] == "file"] == [8]
    slots = {s["idx"]: s["kind"] for s in result["file_slots"]}
    assert slots == {8: "resume", 9: "cover_letter"}


def test_a_dropdown_already_chosen_is_not_typed_into_again():
    """The page-load pass and the walk's pass both fill the same page. Typing
    into a chosen react-select clears it, and Greenhouse's location search then
    came back empty — losing an answer the first pass got right."""
    src = _content_js()
    run = src[src.index("async function run()"):src.index("function rememberUploads")]
    branch = run[run.index('if (action.kind === "combobox")'):]
    assert branch.index("if (!isEmpty(target))") < branch.index("fillCombobox(")
    assert 'chosen.get(label) || currentValue(el)' in branch


def test_a_closed_posting_still_answers_and_says_so():
    src = _content_js()
    assert "closed: isClosedPosting(submit)," in src
    assert "hasForm || collectControls().length || atsFrames().length ||\n            isClosedPosting(null)" in src


def test_question_labels_on_lever_and_ashby_forms():
    """Lever puts a radio group's question in a div beside the options'
    wrapper; Ashby heads a fieldset with a <label>. Both came through as the
    option text ("Yes") or the section heading, which the model then answered."""
    src = _content_js()
    group = src[src.index("function groupLabel"):src.index("function holdsOtherControls")]
    assert 'box.querySelector(":scope > label")' in group
    assert "node = node.parentElement;" in group
    assert "holdsOtherControls(node, el, box)" in group


def test_checkboxes_in_one_fieldset_are_one_question():
    src = _content_js()
    key = src[src.index("function groupKey"):src.index("function groupLabel")]
    assert key.index('el.type === "checkbox" && box') < key.index('if (el.name)')


def test_a_file_already_attached_is_not_uploaded_again():
    src = _content_js()
    assert 'ok = !isEmpty(target) || !!(await attachTo(el, "resume"));' in src


def test_a_bare_drop_zone_is_labelled_by_its_surrounding_text():
    """Ashby's "Autofill from resume" input has no label at all; unlabelled, it
    looked like the resume slot and got the resume, which Ashby then parsed
    over the answers AJAP had typed."""
    src = _content_js()
    body = src[src.index("function fileLabel"):src.index("function collect()")]
    assert 'node.querySelectorAll("input").length === 1' in body


def test_the_tab_answers_while_its_page_load_fill_runs():
    """A cold browser fills a page of dropdowns slower than the controller
    waits for a first answer; a tab that said nothing until its fill was done
    looked absent, and the first job of a run was parked."""
    src = _content_js()
    tick = src[src.index("async function tick()"):]
    assert "await run();" not in tick
    assert tick.index("startFill();") < tick.index("serve();")
    loop = src[src.index("async function commandLoop()"):src.index("// ---", src.index("async function commandLoop()"))]
    assert "if (filling && !OBSERVING.has(cmd.name)) await filling;" in loop
    observing = re.search(r"const OBSERVING = new Set\(\[([^\]]*)\]\)", src).group(1)
    for name in ("page_state", "page_text", "read_form"):
        assert f'"{name}"' in observing
    # Nothing that touches the form skips the wait for the fill.
    for name in ("fill_field", "autofill_now", "click_control", "click_mark",
                 "type_mark", "fill_login", "attach_file", "submit"):
        assert f'"{name}"' not in observing
    assert "filling: !!filling," in src


def test_a_typeahead_pick_counts_only_once_it_committed():
    """Typed text with nothing picked submits nothing ("select a suggestion
    from the list"). The field reads as empty until the widget's own hidden
    selection is set, and a pick that never set it is a failed fill."""
    src = _content_js()
    value = src[src.index("function currentValue"):src.index("function groupValue")]
    assert value.index("selectionPending(el)") < value.index("el.value) return el.value")
    fill = src[src.index("async function fillCombobox"):src.index("function fillText")]
    assert fill.index("(input || el).blur();") < fill.index("selectionPending(el) ||")
    assert "the choice did not commit" in fill


def test_a_message_that_is_never_answered_does_not_stall_the_tab():
    """A command taken, then a reply from the service worker that never
    came: the tab answered nothing more for the rest of the job."""
    src = _content_js()
    send = src[src.index("const send = (type, payload) =>"):src.index("const sleep =")]
    assert "setTimeout(" in send and "SLOW_SENDS[type] || SEND_TIMEOUT_MS" in send
    loop = src[src.index("async function commandLoop()"):]
    assert "for (let tries = 0; tries < 3 && !orphaned; tries++)" in loop
