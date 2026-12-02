"""ajap/outreach.py: after a real submission, a verified contact and a
short note, never an invented person or address, one per application."""
import asyncio
import json
import types

import pytest

from ajap import outreach as o


class Resp:
    def __init__(self, text="", status=200, ctype="text/html", data=None):
        self.text, self.status_code = text, status
        self.headers = {"content-type": ctype}
        self._data = data
        self.content = text.encode()

    def json(self):
        return self._data


TEAM_PAGE = ("<html><title>Data Platform Systems</title><body><h2>Our team</h2>"
             "<p>Dana Whitaker, Sr. Manager, leads storage test beds at "
             "Acme Semiconductor's Memory Systems Lab.</p></body></html>")
EMAIL_PAGE = ("<p>Contact the lab: Dana Whitaker, Acme Semiconductor, "
              "d.whitaker@acme.example</p>")
POSTING = {"title": "Intern, AI Storage Systems Engineering", "content": (
    "&lt;p&gt;Join the Data Platform Systems team in Acme Semiconductor's "
    "Memory Systems Lab in San Jose, CA.&lt;/p&gt;&lt;p&gt;You will work "
    "with CXL, NVMe and RDMA on real lab hardware, measuring KV cache "
    "offload.&lt;/p&gt;&lt;p&gt;Acme is an equal opportunity employer and "
    "our team values accommodation requests.&lt;/p&gt;" * 3)}

PAGES = {
    "https://boards-api.greenhouse.io/v1/boards/acmesemiconductor/jobs/1":
        Resp(ctype="application/json", data=POSTING),
    "https://semi.acme.example/team": Resp(TEAM_PAGE),
    "https://example.org/contact": Resp(EMAIL_PAGE),
    "https://example.org/empty": Resp("<p>nothing here about anyone</p>"),
    "https://www.linkedin.com/in/dwhitaker": Resp(
        "<title>Dana Whitaker - Sr. Manager - Acme Semiconductor | LinkedIn"
        "</title>"),
}


def fake_get(url, **_):
    if url not in PAGES:
        return Resp("", status=404)
    return PAGES[url]


def app(i="ats:greenhouse:acmesemiconductor:1", company="Acme",
        status="applied", reason='submitted by AJAP; confirmation seen: "Thank you"'):
    return {"id": i, "company": company, "title": "Intern, AI Storage Systems Engineering",
            "url": "https://job-boards.greenhouse.io/acmesemiconductor/jobs/1",
            "location": "San Jose, CA", "applied_at": 1796100000.0, "status": status,
            "status_reason": reason, "review_state": "submitted", "submitted_at": 1}


PROFILE = {"personal": {"full_name": "Alex Rivera", "email": "alex@example.edu",
                        "linkedin": "https://www.linkedin.com/in/alex-rivera-example",
                        "website": "https://alex.example.com"},
           "school": "State University", "major": "Computer Science",
           "grad_date": "May 2028"}
BACKGROUND = ("At Initech I optimized CPU caches and high-bandwidth memory to balance "
              "KV caches for running multiple models, and presented it to Globex. "
              "The campus rover project raised search success from 10% to 70%.")
ME = o.applicant(PROFILE, BACKGROUND, "Alex")


def candidate(**kw):
    c = {"name": "Dana Whitaker", "title": "Sr. Manager, Data Platform Systems",
         "team": "Data Platform Systems", "why": "runs the team",
         "linkedin_url": "", "email": "", "email_source_url": "",
         "sources": [{"url": "https://semi.acme.example/team",
                      "quote": "Dana Whitaker, Sr. Manager"}]}
    c.update(kw)
    return c


def researcher(*cands, calls=None):
    def run(prompt):
        if calls is not None:
            calls.append(prompt)
        return "Here you go:\n" + json.dumps({"team": "Data Platform Systems",
                                              "candidates": list(cands)})
    return run


GOOD_BODY = ("Hi Dana,\n\nI just applied for the Intern, AI Storage Systems "
             "Engineering role at Acme on the Data Platform Systems team. At "
             "Initech I optimized CPU caches and high-bandwidth memory to balance KV "
             "caches across models and presented the results to Globex, which is close "
             "to the CXL and NVMe test bed work in the posting. I would like to bring "
             "that measurement habit to your lab.\n\nCould we find 15 minutes to "
             "talk, or could you point me to the right person?\n\nThank you,\n"
             "Alex Rivera")


def composer(body=GOOD_BODY, subject="Intern, AI Storage Systems Engineering - Alex"):
    calls = []

    def run(prompt):
        calls.append(prompt)
        return json.dumps({"subject": subject, "body": body})
    run.calls = calls
    return run


@pytest.fixture(autouse=True)
def fixture_dns(monkeypatch):
    """The fixture sites resolve to a public address without real DNS; any
    other host (IP literals, localhost...) goes to the real resolver."""
    import socket
    fake = ("example.org", "example.edu", "acme.example", "linkedin.com")

    def resolve(host, port):
        if host.endswith(fake):
            return [(2, 1, 6, "", ("93.184.216.34", port))]
        return socket.getaddrinfo(host, port)
    monkeypatch.setattr(o, "RESOLVE", resolve)


@pytest.fixture
def ostore(tmp_path):
    s = o.Store(str(tmp_path / "outreach.db"))
    yield s
    s.close()


# ------------------------------------------------------------ submitted only
def test_only_genuinely_submitted_applications_count():
    assert o.is_submitted(app())
    assert o.is_submitted(app(reason="submitted by you"))
    assert o.is_submitted({**app(reason=""), "review_state": "submitted"})
    assert not o.is_submitted(app(status="prepared"))
    assert not o.is_submitted(app(status="awaiting_approval"))
    assert not o.is_submitted({**app(reason="marked applied"), "review_state": "approved"})


def test_apps_from_the_store_are_the_submitted_ones(store):
    for lid, title in (("a", "Robotics Intern"), ("b", "ML Intern"), ("c", "SWE Intern")):
        store.upsert_listing({"id": lid, "source": "test", "company": "Acme",
                              "title": title, "url": f"https://x/{lid}"}, "queued")
    store.mark_submitted("a", "submitted by AJAP; confirmation seen: thanks")
    store.set_status("b", "prepared")
    store.set_status("c", "applied", "marked applied elsewhere")
    got = o.apps_from_conn(store.conn)
    assert [a["id"] for a in got] == ["a"]


def test_prepare_refuses_an_application_that_was_not_submitted(ostore):
    with pytest.raises(o.OutreachError, match="not"):
        o.prepare(ostore, app(status="prepared"), ME, research=researcher(), get=fake_get)
    assert ostore.all() == []


def test_remote_source_reads_over_ssh_and_drops_unsubmitted():
    seen = {}

    def runner(cmd, script):
        seen["cmd"], seen["script"] = cmd, script
        return json.dumps({"apps": [app(), app("x", status="prepared")],
                           "profile": PROFILE, "background": "bg"})
    data = o.remote_source(limit=10, host="ajap-host", remote_dir="~/ajap", runner=runner)
    assert [a["id"] for a in data["apps"]] == [app()["id"]]
    assert seen["cmd"][:2] == ["ssh", "-o"] and "ajap-host" in seen["cmd"]
    assert "mode=ro" in seen["script"]          # read-only on prod


def test_applicant_refuses_someone_elses_profile():
    other = {"personal": {"full_name": "Sam Lee"}}
    with pytest.raises(o.OutreachError, match="refusing"):
        o.applicant(other, "", "Alex")
    assert o.applicant(PROFILE, "", "Alex")["name"] == "Alex Rivera"


# ------------------------------------------------------------ posting
def test_posting_api_urls():
    assert o.posting_api_url("https://job-boards.greenhouse.io/acme/jobs/123") == \
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"
    assert o.posting_api_url(
        "https://jobs.lever.co/acme/0f7d6c1a-1111-2222-3333-444455556666") == \
        "https://api.lever.co/v0/postings/acme/0f7d6c1a-1111-2222-3333-444455556666"
    assert o.posting_api_url(
        "https://acme.wd1.myworkdayjobs.com/UR/job/Austin-TX/Lithography-Intern_100001-1") == \
        "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/UR/job/Austin-TX/Lithography-Intern_100001-1"
    assert o.posting_api_url("https://acme.com/careers/1") == ""


def test_posting_text_and_team_clues():
    text = o.fetch_posting(app()["url"], get=fake_get)
    assert "Memory Systems Lab" in text
    clues = o.team_clues(text)
    assert any("Data Platform Systems team" in c for c in clues)
    assert not any("equal opportunity" in c for c in clues)


# ------------------------------------------------------------ verification
def test_a_person_counts_only_when_a_fetched_page_shows_name_and_company():
    v = o.verify(candidate(), "Acme", get=fake_get)
    assert v["person_verified"]
    fake = candidate(name="Jordan Placeholder",
                     sources=[{"url": "https://semi.acme.example/team"}])
    assert not o.verify(fake, "Acme", get=fake_get)["person_verified"]
    wrong_co = o.verify(candidate(), "Initech Systems", get=fake_get)
    assert not wrong_co["person_verified"]
    dead = candidate(sources=[{"url": "https://example.org/missing"}])
    assert not o.verify(dead, "Acme", get=fake_get)["person_verified"]


def test_an_email_counts_only_when_printed_on_its_source_page():
    ok = o.verify(candidate(email="D.Whitaker@acme.example",
                            email_source_url="https://example.org/contact"),
                  "Acme", get=fake_get)
    assert ok["email"] == "d.whitaker@acme.example"
    guessed = o.verify(candidate(email="dana.whitaker@acme.example",
                                 email_source_url="https://example.org/contact"),
                       "Acme", get=fake_get)
    assert guessed["email"] == "" and guessed["email_claimed"]
    no_source = o.verify(candidate(email="d.whitaker@acme.example"), "Acme", get=fake_get)
    assert no_source["email"] == ""


def test_linkedin_counts_when_its_page_shows_the_name():
    v = o.verify(candidate(linkedin_url="https://www.linkedin.com/in/dwhitaker"),
                 "Acme", get=fake_get)
    assert v["linkedin_verified"]
    v = o.verify(candidate(linkedin_url="https://www.linkedin.com/in/someone-else"),
                 "Acme", get=fake_get)
    assert not v["linkedin_verified"]


# ------------------------------------------------------------ prepare
def test_ready_note_with_verified_email_sources_and_tailored_body(ostore):
    comp = composer()
    row = o.prepare(ostore, app(), ME, get=fake_get, composer=comp, research=researcher(
        candidate(email="d.whitaker@acme.example",
                  email_source_url="https://example.org/contact",
                  linkedin_url="https://www.linkedin.com/in/dwhitaker")))
    assert row["status"] == o.READY
    assert row["recipient_email"] == "d.whitaker@acme.example"
    assert row["email_source"] == "https://example.org/contact"
    assert row["contact_linkedin"] == "https://www.linkedin.com/in/dwhitaker"
    assert row["composed_by"] == "model" and row["body"] == GOOD_BODY
    assert "Data Platform Systems team" in comp.calls[0]   # clues reach the writer
    assert "Initech" in comp.calls[0]                      # real background too
    text = o.render(row)
    for part in ("To: d.whitaker@acme.example", "Subject: ", "Hi Dana",
                 "https://semi.acme.example/team",
                 "Application: submitted "):
        assert part in text


def test_unverified_email_is_dropped_and_linkedin_offered(ostore):
    row = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                    research=researcher(candidate(
                        email="dana.whitaker@acme.example",
                        email_source_url="https://example.org/empty")))
    assert row["status"] == o.LINKEDIN_ONLY
    assert row["recipient_email"] == ""
    assert "dropped" in row["reason"]
    text = o.render(row)
    assert "dana.whitaker@acme.example" not in text       # never shown to Donna
    assert "no verified email - unavailable" in text
    assert "linkedin.com/search/results/people/?keywords=Dana" in text
    assert "to: dana" not in text.lower()


def test_nobody_verified_means_no_contact_and_no_note(ostore):
    row = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                    research=researcher(candidate(
                        name="Invented Person",
                        sources=[{"url": "https://example.org/empty"}])))
    assert row["status"] == o.NO_CONTACT
    assert row["subject"] == "" and row["body"] == "" and row["recipient_email"] == ""
    assert "NOT verified" in o.render(row)


def test_one_row_per_application_research_runs_once(ostore):
    calls = []
    first = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                      research=researcher(candidate(), calls=calls))
    again = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                      research=researcher(candidate(), calls=calls))
    assert len(calls) == 1 and again["listing_id"] == first["listing_id"]
    assert len(ostore.all()) == 1


def test_same_company_is_not_contacted_twice(ostore):
    calls = []
    o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
              research=researcher(candidate(), calls=calls))
    second = o.prepare(ostore, app("ats:greenhouse:acmesemiconductor:2"), ME,
                       get=fake_get, composer=composer(),
                       research=researcher(candidate(), calls=calls))
    assert second["status"] == o.DUPLICATE
    assert second["duplicate_of"] == "ats:greenhouse:acmesemiconductor:1"
    assert len(calls) == 1                  # no research spent on it


def test_same_person_via_another_company_name_is_a_duplicate(ostore):
    lin = "https://www.linkedin.com/in/dwhitaker"
    o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
              research=researcher(candidate(linkedin_url=lin)))
    other = o.prepare(ostore, app("other:1", company="Acme Memory"), ME,
                      get=fake_get, composer=composer(),
                      research=researcher(candidate(linkedin_url=lin)))
    assert o.company_key("Acme Memory") != o.company_key("Acme")
    assert other["status"] == o.DUPLICATE and "already being contacted" in other["reason"]


def test_research_failure_is_kept_as_error_and_retried(ostore):
    def down(prompt):
        raise RuntimeError("claude is logged out")
    row = o.prepare(ostore, app(), ME, get=fake_get, research=down)
    assert row["status"] == o.ERROR
    assert o.pending(ostore, [app()]) == [app()]
    row = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                    research=researcher(candidate()))
    assert row["status"] == o.LINKEDIN_ONLY


def test_run_picks_newest_without_outreach_and_named_jobs(ostore):
    src = {"apps": [app("n1", company="A Co"), app("n2", company="B Co"),
                    app("n3", company="C Co")], "profile": PROFILE, "background": BACKGROUND}
    rows = o.run(ostore, src, limit=2, research=researcher(), get=fake_get,
                 expect_name="Alex")
    assert [r["listing_id"] for r in rows] == ["n1", "n2"]
    rows = o.run(ostore, src, limit=2, research=researcher(), get=fake_get)
    assert [r["listing_id"] for r in rows] == ["n3"]
    with pytest.raises(o.OutreachError):
        o.run(ostore, src, ids=["not-there"], research=researcher(), get=fake_get)


# ------------------------------------------------------------ the note
def test_lint_catches_placeholders_boilerplate_and_invented_numbers():
    c = candidate()
    facts = BACKGROUND + " Acme"
    assert o.lint("Intern role", GOOD_BODY, app(), c, facts) == []
    bad = GOOD_BODY.replace("Hi Dana", "Hi [Name]")
    assert any("placeholder" in p for p in o.lint("s", bad, app(), c, facts))
    spam = GOOD_BODY.replace("I just applied", "I hope this email finds you well. I just applied")
    assert any("boilerplate" in p for p in o.lint("s", spam, app(), c, facts))
    made_up = GOOD_BODY.replace("presented the results", "cut latency 43% and presented the results")
    assert any("43%" in p for p in o.lint("s", made_up, app(), c, facts))
    assert o.lint("s", GOOD_BODY.replace("70", "70"), app(), c, facts) == []


def test_a_failing_model_draft_falls_back_to_the_plain_template():
    comp = composer(body="Hi [Name], I am passionate about Acme. I applied.")
    subject, body, by = o.compose(app(), candidate(), ME, [], comp)
    assert by == "template" and len(comp.calls) == 2     # one retry with the problems
    assert "Your last draft failed these checks" in comp.calls[1]
    assert body.startswith("Hi Dana,") and "Intern, AI Storage Systems Engineering" in body
    assert "[" not in body and "Alex Rivera" in body
    assert o.lint(subject, body, app(), candidate()) == []


# ------------------------------------------------------------ Outlook
def _ready(ostore, i="ats:greenhouse:acmesemiconductor:1", company="Acme"):
    return o.prepare(ostore, app(i, company=company), ME, get=fake_get,
                     composer=composer(), research=researcher(candidate(
                         email="d.whitaker@acme.example",
                         email_source_url="https://example.org/contact")))


def test_draft_once_then_mark_sent_by_short_id(ostore):
    row = _ready(ostore)
    made = []

    def drafter(to, subject, body):
        made.append((to, subject, body))
        return "AAMkAGI2THE-FULL-OUTLOOK-ID-0123456789ab"
    d = o.draft(ostore, row["listing_id"], drafter)
    assert d["status"] == o.DRAFTED and made == [(
        "d.whitaker@acme.example", row["subject"], row["body"])]
    assert o.draft(ostore, row["listing_id"], drafter)["status"] == o.DRAFTED
    assert len(made) == 1                    # no second draft
    sent = o.mark_sent("0123456789ab", ostore.path)
    assert sent["status"] == o.SENT and sent["sent_at"]
    assert o.mark_sent("unknown-draft", ostore.path) is None
    with pytest.raises(o.OutreachError, match="already sent"):
        o.skip(ostore, row["listing_id"])


def test_no_draft_without_a_verified_email(ostore):
    row = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                    research=researcher(candidate()))
    with pytest.raises(o.OutreachError, match="not draftable"):
        o.draft(ostore, row["listing_id"], lambda *a: "id")


def test_send_email_draft_marks_the_outreach_sent(ostore, monkeypatch):
    from donna import capabilities
    row = _ready(ostore)
    o.draft(ostore, row["listing_id"], lambda *a: "FULLDRAFTID-000000abcdef")
    monkeypatch.setenv("AJAP_OUTREACH_DB", ostore.path)
    sent = []
    monkeypatch.setattr(capabilities, "_graph", lambda pid: types.SimpleNamespace(
        send_draft=lambda i: sent.append(i)))
    assert capabilities.h_send_email_draft("alex", "FULLDRAFTID-000000abcdef") == "Sent."
    assert sent == ["FULLDRAFTID-000000abcdef"]
    assert ostore.get(row["listing_id"])["status"] == o.SENT


def test_send_email_draft_is_still_gated():
    from donna import capabilities
    assert capabilities.needs_approval("send_email_draft", {"draft_id": "x"})


# ------------------------------------------------------------ Donna tool
def _tool(hub):
    from donna import _ajap_tools
    return {t.name: t for t in _ajap_tools.build(hub, "alex")}["ajap_outreach"]


def test_donna_tool_show_draft_and_prepare(ostore, monkeypatch):
    monkeypatch.setenv("AJAP_OUTREACH_DB", ostore.path)
    row = _ready(ostore)
    events = []
    hub = types.SimpleNamespace(ajap_host=None, event=lambda pid, e, fb: events.append(e))
    tool = _tool(hub)
    out = asyncio.run(tool.handler({"action": "show", "jobs": ["Acme"]}))
    assert "To: d.whitaker@acme.example" in out["content"][0]["text"]
    monkeypatch.setattr(o, "outlook_drafter", lambda pid: lambda *a: "DRAFT-ID-xyz000000001")
    out = asyncio.run(tool.handler({"action": "draft", "jobs": [row["listing_id"]]}))
    text = out["content"][0]["text"]
    assert not out.get("is_error") and "NOT sent" in text
    assert "send_email_draft draft_id=xyz000000001" in text

    src = {"apps": [app("new:1", company="Zeta Robotics")], "profile": PROFILE,
           "background": BACKGROUND}
    monkeypatch.setattr(o, "get_source", lambda *a, **k: src)
    monkeypatch.setattr(o, "_research_run", lambda prompt, timeout=0: "{}")
    monkeypatch.setattr(o, "fetch_posting", lambda url, get=None: "")
    out = asyncio.run(tool.handler({"action": "prepare", "limit": 1}))
    assert "on its way" in out["content"][0]["text"]
    hub._outreach_threads["alex"].join(10)
    assert len(events) == 1 and "Zeta Robotics" in events[0]
    assert "no_contact" in events[0]
    assert ostore.get("new:1")["status"] == o.NO_CONTACT


def test_donna_tool_errors_are_reported_not_raised(ostore, monkeypatch):
    monkeypatch.setenv("AJAP_OUTREACH_DB", ostore.path)
    tool = _tool(types.SimpleNamespace(ajap_host=None))
    out = asyncio.run(tool.handler({"action": "draft", "jobs": ["nobody"]}))
    assert out["is_error"] and "prepare it first" in out["content"][0]["text"]


def test_tool_is_registered_and_not_send_gated():
    from donna import _ajap_tools, brain
    assert "ajap_outreach" in _ajap_tools.NAMES
    assert brain.gate_kind("ajap_outreach", {"action": "draft"}, ["send_email"]) is None
    assert brain.gate_kind("send_email_draft", {"draft_id": "x"}, ["send_email"]) == "send"


# ------------------------------------------------------------ lessons from the live run
def test_stale_email_source_and_model_hedges_are_flagged(ostore):
    PAGES["https://example.edu/Announcements/20191204_lab_visit"] = Resp(EMAIL_PAGE)
    row = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                    research=researcher(candidate(
                        title="Director, Data Platform (per TheOrg, unverified)",
                        email="d.whitaker@acme.example",
                        email_source_url="https://example.edu/Announcements/20191204_lab_visit")),
                    now=1796100000.0)
    assert row["status"] == o.READY
    assert "from 2019" in row["reason"] and "out of date" in row["reason"]
    assert row["contact_title"] == "Director, Data Platform"


def test_an_executive_is_passed_over_for_the_team_manager(ostore, tmp_path):
    ceo = candidate(name="Dana Whitaker", title="Chief AI Officer")
    PAGES["https://semi.acme.example/eng"] = Resp(
        "<p>Marcus Ellery, Director of Engineering, Acme Semiconductor</p>")
    mgr = candidate(name="Marcus Ellery", title="Director of Engineering",
                    sources=[{"url": "https://semi.acme.example/eng"}])
    row = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(
        body=GOOD_BODY.replace("Dana", "Marcus")), research=researcher(ceo, mgr))
    assert row["contact_name"] == "Marcus Ellery"
    assert "WARNING" not in row["reason"]
    with o.Store(str(tmp_path / "other.db")) as fresh:
        only_exec = o.prepare(fresh, app("other:9", company="Acme"), ME,
                              get=fake_get, composer=composer(), research=researcher(ceo))
    assert "top executive" in only_exec["reason"]


def test_a_forced_redo_that_finds_nobody_clears_the_old_contact(ostore):
    first = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                      research=researcher(candidate()))
    assert first["contact_name"] and first["body"]
    again = o.prepare(ostore, app(), ME, get=fake_get, force=True,
                      research=researcher())
    assert again["status"] == o.NO_CONTACT
    assert again["contact_name"] == "" and again["body"] == "" and again["subject"] == ""
    assert "Contact:" not in o.render(again)



# ------------------------------------------------------------ ship-gate findings
def test_near_miss_and_someone_elses_emails_are_not_verified():
    PAGES["https://example.org/people"] = Resp(
        "<p>Reach jane.doe@acme.example or marjane.doe@acme.example.au, "
        "careers@acme.example. Lab lead: Dana Whitaker, d.whitaker@acme.example</p>")
    src = "https://example.org/people"

    def check(email, name="Dana Whitaker"):
        return o.verify(candidate(name=name, email=email, email_source_url=src),
                        "Acme", get=fake_get)["email"]
    assert check("d.whitaker@acme.example") == "d.whitaker@acme.example"
    for near in ("whitaker@acme.example", "jane.doe@acme.exampl", "ane.doe@acme.example",
                 "rjane.doe@acme.example", "marjane.doe@acme.example"):
        assert check(near) == "", near
    assert check("careers@acme.example") == ""                 # shared mailbox
    # a colleague's address on a page that doesn't name them
    PAGES["https://example.org/other"] = Resp("<p>Acme lab: jane.doe@acme.example</p>")
    assert o.verify(candidate(email="jane.doe@acme.example",
                              email_source_url="https://example.org/other"),
                    "Acme", get=fake_get)["email"] == ""


def test_name_parts_of_two_people_do_not_make_a_third():
    page = "John Smith and Alice Doe work at Gamma Robotics. Doe, Bob leads QA."
    assert o.name_on_page("John Smith", page)
    assert o.name_on_page("Bob Doe", page)                    # "Last, First"
    assert not o.name_on_page("John Doe", page)
    assert not o.name_on_page("Alice Smith", page)
    assert not o.name_on_page("John Doe", "John Smith, Alice Doe and others")
    assert not o.name_on_page("John Doe", "John and Doe")
    assert o.name_on_page("John Doe", "John Q. Doe, Director")
    assert o.name_on_page("Mei-Lin Chang", "contact Dr. Mei-Lin Chang at")
    assert o.name_on_page("Mary Ann Lee", "Mary Ann Lee, Director")


def test_find_is_unique_and_mark_sent_needs_a_real_id(ostore):
    for i in ("acme:1", "acme:21"):
        ostore.save({**o._base_row(app(i, company="Acme")), "status": o.LINKEDIN_ONLY})
    with pytest.raises(o.OutreachError, match="matches 2"):
        o.find(ostore, "Acme")
    assert o.find(ostore, "1") is None                       # too short to guess
    assert o.find(ostore, "acme:21")["listing_id"] == "acme:21"
    ostore.save({"listing_id": "acme:1", "status": o.DRAFTED,
                 "draft_id": "AAMk-full-draft-id-0123456789ab"})
    assert o.mark_sent("l", ostore.path) is None
    assert o.mark_sent("b", ostore.path) is None
    assert o.mark_sent("0123456789ab", ostore.path)["status"] == o.SENT


def test_force_never_recontacts_a_company(ostore):
    o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
              research=researcher(candidate()))
    again = o.prepare(ostore, app("ats:greenhouse:acmesemiconductor:2"), ME,
                      force=True, get=fake_get, research=researcher(candidate()))
    assert again["status"] == o.DUPLICATE


def test_skip_of_a_drafted_note_says_the_draft_is_still_there(ostore):
    row = _ready(ostore)
    o.draft(ostore, row["listing_id"], lambda *a: "DRAFT-0000000000000001")
    assert "still in Drafts" in o.skip(ostore, row["listing_id"])["reason"]
    assert o.mark_sent("0000000000000001", ostore.path)["status"] == o.SENT


def test_donna_tool_rejects_unknown_actions(ostore, monkeypatch):
    monkeypatch.setenv("AJAP_OUTREACH_DB", ostore.path)
    _ready(ostore)
    tool = _tool(types.SimpleNamespace(ajap_host=None))
    out = asyncio.run(tool.handler({"action": "explode", "jobs": ["Acme"]}))
    assert out["is_error"] and "Unknown" in out["content"][0]["text"]



# ------------------------------------------------------------ round 2 findings
def test_an_address_counts_only_next_to_the_name_or_built_from_it():
    page = ("Dana Whitaker leads the lab. For questions reach jane.doe@acme.example "
            "or sales@acme.example. " + "x " * 120 + "Lab admin: lab-help@acme.example")
    for other in ("jane.doe@acme.example", "sales@acme.example", "lab-help@acme.example"):
        assert not o.email_is_theirs(other, "Dana Whitaker", page), other
    # printed right next to the name, nobody else's address in between
    assert o.email_is_theirs("dw7@acme.example", "Dana Whitaker",
                             "Contact: Dana Whitaker (dw7@acme.example), Sr. Manager")
    assert not o.email_is_theirs("dw7@acme.example", "Dana Whitaker",
                                 "dw7@acme.example" + " filler" * 30)   # name not next to it
    assert not o.email_is_theirs("dw7@acme.example", "Dana Whitaker",
                                 "Dana Whitaker, bob.lee@acme.example, dw7@acme.example")
    # spelled from the name: whole parts or initials, never other words
    for mine in ("dana.whitaker@x.com", "whitaker@x.com", "dwhitaker@x.com",
                 "danaw@x.com", "dw7@x.com"):
        assert o.local_fits_name(mine, "Dana Whitaker"), mine
        assert o.email_is_theirs(mine, "Dana Whitaker", f"Dana Whitaker: {mine}")
        assert not o.email_is_theirs(mine, "Dana Whitaker", "")    # page must show it
    assert not o.email_is_theirs("joanne@x.com", "Ann Lee", "")
    assert not o.email_is_theirs("bob.smith@x.com", "Jane Doe", "Jane Doe and Bob Smith")
    assert not o.email_is_theirs("jd@x.com", "Jane Doe", "Jane Doe" + " filler" * 30 + " jd@x.com")


def test_only_public_pages_are_fetched():
    asked = []

    def get(url, **_):
        asked.append(url)
        return Resp("<p>Dana Whitaker, Acme</p>")
    for url in ("http://localhost:8080/x", "http://127.0.0.1/x", "http://10.0.0.5/x",
                "http://169.254.169.254/latest", "file:///etc/passwd", "http://127.1:9000/",
                "http://0x7f.1/", "http://localhost./", "http://[::1]/x"):
        assert o._page(url, {}, get) == ""
    assert asked == []
    assert o._page("https://semi.acme.example/team", {}, get)


def test_archived_applications_wait_until_named(ostore):
    archived = {**app("old:1", company="Old Co"), "archived_at": 1.0}
    assert o.pending(ostore, [archived, app("new:2", company="New Co")]) == \
        [app("new:2", company="New Co")]


def test_a_drafted_note_is_never_overwritten_and_duplicates_say_dont(ostore):
    row = _ready(ostore)
    o.draft(ostore, row["listing_id"], lambda *a: "DRAFT-0000000000000077")
    ostore.save({**o._base_row(app()), "status": o.READY})      # a racing redo
    assert ostore.get(row["listing_id"])["status"] == o.DRAFTED
    dup = o.prepare(ostore, app("ats:greenhouse:acmesemiconductor:3"), ME,
                    get=fake_get, research=researcher(candidate()))
    text = o.render(dup)
    assert "don't contact them again" in text and "Subject:" not in text


def test_cli_prepare_reports_an_unknown_job_without_a_traceback(ostore, monkeypatch, capsys):
    monkeypatch.setenv("AJAP_OUTREACH_DB", ostore.path)
    monkeypatch.setattr(o, "get_source", lambda *a, **k: {
        "apps": [app()], "profile": PROFILE, "background": BACKGROUND})
    assert o.cli(["prepare", "--name", "Alex", "nope:1"]) == 1
    assert "prepare: none of those" in capsys.readouterr().out


def test_hyphenated_name_with_initials_address_next_to_it():
    page = ("If you have any questions about the position contact Dr. Mei-Lin Chang "
            "at mlchang@initech.example . He received his PhD from State University.")
    assert o.email_is_theirs("mlchang@initech.example", "Mei-Lin Chang", page)



# ------------------------------------------------------------ round 3 findings
@pytest.mark.parametrize("email,name", [
    ("lisa.chen@initech.example", "Wei Chen"), ("john.smith@x.com", "John Doe"),
    ("doe.jones@x.com", "John Doe"), ("dana.rao@acme.example", "Dana Whitaker"),
    ("djohnson@acme.example", "Dana Whitaker"), ("dpjobs@acme.example", "Dana Whitaker"),
    ("a.smith@x.com", "John Smith"), ("joanne.smith@x.com", "Ann Lee")])
def test_a_colleagues_address_next_to_the_name_is_never_theirs(email, name):
    page = f"{name} leads the team. Contact {email} for details."
    assert not o.email_is_theirs(email, name, page)


def test_a_name_resolving_to_a_private_address_or_redirecting_there_is_not_fetched():
    def resolve(host, port):
        ip = {"localtest.me": "127.0.0.1", "public.example": "93.184.216.34",
              "inside.example": "10.1.2.3"}[host]
        return [(2, 1, 6, "", (ip, port))]
    assert not o._public_url("http://localtest.me:9000/", resolve)
    assert not o._public_url("http://inside.example/", resolve)
    assert o._public_url("https://public.example/", resolve)
    hops = []

    def get(url, **_):
        hops.append(url)
        return Resp("<p>ok</p>")
    o.RESOLVE = resolve
    assert o._get_public("http://inside.example/x", get) is None and hops == []


def test_company_at_the_end_of_a_sentence_and_hyphenated_names_still_verify():
    PAGES["https://example.org/acme"] = Resp(
        "<p>Jane Roe is Engineering Manager at Acme. Mei Lin Chang too.</p>")
    c = candidate(name="Jane Roe", sources=[{"url": "https://example.org/acme"}])
    assert o.verify(c, "Acme", get=fake_get)["person_verified"]
    assert o.name_on_page("Mei-Lin Chang", "Mei Lin Chang too")


@pytest.mark.parametrize("company", ["Rolls-Royce", "T-Mobile", "Hewlett-Packard",
                                     "Coca-Cola Company", "Mercedes-Benz"])
def test_hyphenated_companies_still_verify(company):
    PAGES["https://example.org/hy"] = Resp(f"<p>Jane Roe is a manager at {company}.</p>")
    c = candidate(name="Jane Roe", sources=[{"url": "https://example.org/hy"}])
    assert o.verify(c, company, get=fake_get)["person_verified"]



def test_name_spelling_check_stays_fast_on_ambiguous_letters():
    import time as _t
    start = _t.time()
    assert not o.local_fits_name("j" * 60 + "x@x.com", "J. Smith")
    o.local_fits_name("j" * 60 + "@x.com", "J Jj")
    assert _t.time() - start < 1.0


def test_honorifics_are_not_part_of_the_name(ostore):
    assert o.person_name("Dr. Mei-Lin Chang") == "Mei-Lin Chang"
    assert o.person_name("Prof Jane Roe, PhD") == "Jane Roe"
    row = o.prepare(ostore, app(), ME, get=fake_get, composer=composer(),
                    research=researcher(candidate(name="Dr. Dana Whitaker")))
    assert row["contact_name"] == "Dana Whitaker" and row["status"] == o.LINKEDIN_ONLY


def test_real_redirects_to_a_private_host_are_not_followed(monkeypatch):
    import requests
    hops = []

    class R:
        def __init__(self, status, loc=""):
            self.status_code, self.headers, self.text = status, {"location": loc}, "ok"
    answers = {"https://public.example/a": R(302, "http://inside.example/secret"),
               "https://public.example/b": R(301, "/c"),
               "https://public.example/c": R(200)}

    def fake_get(url, **kw):
        assert kw.get("allow_redirects") is False
        hops.append(url)
        return answers[url]
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(o, "RESOLVE", lambda host, port: [(2, 1, 6, "", (
        {"public.example": "93.184.216.34", "inside.example": "10.0.0.9"}[host], port))])
    assert o._get_public("https://public.example/a") is None
    assert hops == ["https://public.example/a"]          # the private hop never fetched
    assert o._get_public("https://public.example/b").status_code == 200
