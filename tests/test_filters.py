"""Tests for ajap.filters — listing match/reject decisions."""
import pytest

from ajap import filters


def _listing(**kw):
    base = {
        "id": "test:1",
        "source": "test",
        "company": "Acme",
        "title": "Software Engineering Intern - Summer 2027",
        "url": "https://boards.greenhouse.io/acme/jobs/1",
        "season": "",
        "location": "NYC",
        "sponsorship": "",
    }
    base.update(kw)
    return base


def test_intern_summer_2027_matches(cfg):
    ok, reason = filters.matches(_listing(), cfg)
    assert ok is True
    assert reason == "matched"


def test_season_field_alone_matches(cfg):
    listing = _listing(title="Software Engineering Intern", season="Summer 2027")
    ok, reason = filters.matches(listing, cfg)
    assert ok is True


def test_new_grad_role_follows_job_types(cfg):
    listing = _listing(title="Software Engineer, New Grad 2027")
    cfg.job_types = ["internship", "new_grad"]
    assert filters.matches(listing, cfg) == (True, "matched")
    cfg.job_types = ["internship"]
    ok, reason = filters.matches(listing, cfg)
    assert ok is False and reason == "new-grad roles not wanted"


def test_untyped_full_time_role_rejected(cfg):
    ok, reason = filters.matches(_listing(title="Senior Software Engineer"), cfg)
    assert ok is False
    assert reason == "not an internship, co-op or new-grad title"


def test_coop_counts_as_internship(cfg):
    listing = _listing(title="Software Co-op - Summer 2027")
    ok, _ = filters.matches(listing, cfg)
    assert ok is True


def test_phd_rejected_when_undergrad_only(cfg):
    cfg.exclude_keywords = []  # isolate the undergrad_only check
    cfg.undergrad_only = True
    listing = _listing(title="PhD Research Intern - Summer 2027")
    ok, reason = filters.matches(listing, cfg)
    assert ok is False
    assert reason == "graduate-level role"


def test_exclude_keywords_reject(cfg):
    listing = _listing(title="Machine Learning Intern (Master's) - Summer 2027")
    ok, reason = filters.matches(listing, cfg)  # default excludes "Master's"
    assert ok is False
    assert reason.startswith("excluded keyword")


def test_exclude_companies_reject(cfg):
    cfg.exclude_companies = ["Acme"]
    ok, reason = filters.matches(_listing(), cfg)
    assert ok is False
    assert "excluded company" in reason


def test_season_mismatch_rejected(cfg):
    cfg.terms = ["Summer 2027"]
    listing = _listing(title="Software Engineering Intern - Fall 2026")
    ok, reason = filters.matches(listing, cfg)
    assert ok is False
    assert reason.startswith("season mismatch")


def test_ambiguous_season_is_kept_not_filtered(cfg):
    # New rule: an undated listing is KEPT (queued) regardless of source — the
    # agent confirms the term on the application page at open time.
    for source in ("simplify", "zshah", "ats:greenhouse", "ats:ashby"):
        listing = _listing(title="Electrical Engineer Intern", season="",
                           source=source)
        ok, reason = filters.matches(listing, cfg)
        assert ok is True, source
        assert reason == "season unconfirmed (verify at apply)"


def test_confident_wrong_season_still_filtered(cfg):
    cfg.terms = ["Summer 2027"]
    listing = _listing(title="Fall 2026 Data Intern", source="ats:ashby")
    ok, reason = filters.matches(listing, cfg)
    assert ok is False and reason.startswith("season mismatch")


def test_season_parser_shorthand_and_combos():
    f = filters.seasons_in_text
    assert f("Summer 2027 SWE Intern") == {"Summer 2027"}
    assert f("Spring/Summer '27 Robotics Intern") == {"Spring 2027", "Summer 2027"}
    assert f("Engineering Intern (Fall '26 & Spring/Summer '27)") == {
        "Fall 2026", "Spring 2027", "Summer 2027"}
    assert f("2027 Summer Analyst") == {"Summer 2027"}
    assert f("Autumn '26 Intern") == {"Fall 2026"}       # autumn -> Fall
    assert f("Software Engineer Intern") == set()          # no year -> ambiguous
    assert f("Summer Analyst Intern") == set()             # season, no year


def test_skip_citizens_only(cfg):
    cfg.skip_citizens_only = True
    listing = _listing(sponsorship="U.S. Citizenship is required for this role")
    ok, reason = filters.matches(listing, cfg)
    assert ok is False
    assert reason == "requires U.S. citizenship"

    # off by default
    cfg.skip_citizens_only = False
    ok, _ = filters.matches(listing, cfg)
    assert ok is True


def test_seasons_in_text():
    assert filters.seasons_in_text("Summer 2027") == {"Summer 2027"}
    assert filters.seasons_in_text("summer 2027 or fall 2026") == {
        "Summer 2027", "Fall 2026"}
    assert filters.seasons_in_text("Summer2027") == {"Summer 2027"}  # \s* glue
    assert filters.seasons_in_text("no season here") == set()
    assert filters.seasons_in_text("") == set()
    assert filters.seasons_in_text(None) == set()


# ---- role exclusion (IT / QA) --------------------------------------------

def test_role_excluded_helper():
    from ajap import filters
    ex = ["IT", "QA", "Quality Assurance", "Help Desk", "Test Engineer"]
    assert filters.role_excluded("Summer 2027 IT Intern", ex) == "IT"
    assert filters.role_excluded("QA Engineering Intern", ex) == "QA"
    assert filters.role_excluded("Quality Assurance Intern", ex) == "Quality Assurance"
    assert filters.role_excluded("Help Desk Intern", ex) == "Help Desk"
    assert filters.role_excluded("Test Engineer Intern", ex) == "Test Engineer"
    # 'IT'/'QA' are whole-word, case-sensitive acronyms: must NOT hit these
    assert filters.role_excluded("Digital Systems Intern", ex) is None
    assert filters.role_excluded("Robotics Intern", ex) is None
    assert filters.role_excluded("Software Engineer Intern", ex) is None
    assert filters.role_excluded("Research Scientist Intern", ex) is None


def test_matches_excludes_it_and_qa(cfg):
    from ajap import filters
    for title in ("IT Support Intern", "QA Analyst Intern",
                  "Quality Assurance Engineering Intern", "SDET Intern"):
        ok, reason = filters.matches(
            {"title": title, "season": "Summer 2027", "source": "simplify"}, cfg)
        assert not ok and "excluded role" in reason, (title, reason)


def test_matches_allows_swe_robotics_research(cfg):
    from ajap import filters
    for title in ("Software Engineering Intern", "Robotics Software Intern",
                  "Machine Learning Research Intern", "Perception Engineer Intern"):
        ok, reason = filters.matches(
            {"title": title, "season": "Summer 2027", "source": "simplify"}, cfg)
        assert ok, (title, reason)


def test_excludes_non_technical_roles(cfg):
    for title in ("Digital Marketing Intern", "Payroll Clerk Internship",
                  "Sales Development Intern", "HR Intern",
                  "Human Resources Internship", "Recruiting Coordinator Intern",
                  "Staff Accountant Intern"):
        ok, reason = filters.matches(
            {"title": title, "season": "Summer 2027", "source": "simplify"}, cfg)
        assert not ok and "excluded role" in reason, (title, reason)


def test_keeps_technical_and_borderline_roles(cfg):
    for title in ("Robotics Software Intern", "ML Research Intern",
                  "Perception Engineer Intern", "Embedded Systems Intern",
                  "Product Intern", "Operations Intern", "Growth Intern"):
        ok, reason = filters.matches(
            {"title": title, "season": "Summer 2027", "source": "simplify"}, cfg)
        assert ok, (title, reason)


def test_word_boundary_no_false_positives(cfg):
    # 'Sales' must not hit 'Salesforce'; 'HR' is case-sensitive
    for title in ("Salesforce Platform Engineer Intern",
                  "Software Engineer Intern (Thread/Threads)"):
        ok, _ = filters.matches(
            {"title": title, "season": "Summer 2027", "source": "simplify"}, cfg)
        assert ok, title


# ---- job types -----------------------------------------------------------


@pytest.mark.parametrize("title,season,expected", [
    ("Software Engineering Intern", "", "internship"),
    ("2027 Summer Interns - Engineering", "", "internship"),
    ("Technology Summer Analyst", "", "internship"),
    ("Investment Banking Summer Associate", "", "internship"),
    ("Software Co-op", "", "coop"),
    ("Embedded Software Intern/Co-op", "", "coop"),
    ("Firmware Engineer", "Co-op, Fall 2026", "coop"),
    ("Software Engineer, New Grad", "", "new_grad"),
    ("Early Career Software Engineer", "", "new_grad"),
    ("Entry-Level Data Engineer", "", "new_grad"),
    ("Graduate Software Engineer", "", "new_grad"),
    ("Senior Software Engineer", "", ""),
    ("Internal Tools Engineer", "", ""),             # 'Internal' is not 'Intern'
    ("International Sales Manager", "", ""),
])
def test_classify_job_type(title, season, expected):
    assert filters.classify_job_type(title, season) == expected


@pytest.mark.parametrize("title", [
    "Internship Placement Coordinator",
    "Internship Program Manager",
    "Intern Program Coordinator",
    "Recruiter, Internships",
    "University Recruiter - Interns",
    "Manager of Internship Programs",
    "Coordinator for Campus Interns",
])
def test_staff_jobs_about_interns_are_not_internships(cfg, title):
    assert filters.classify_job_type(title) == ""
    ok, reason = filters.matches(_listing(title=title, source="simplify",
                                          job_type="internship"), cfg)
    assert not ok and reason.startswith("staff role for an internship program")


@pytest.mark.parametrize("title", [
    "Product Manager Intern",
    "Intern, Program Manager",
    "Program Manager Internship",
    "Technical Program Manager, Internship",
    "Internship Program Coordinator Intern",   # an intern who coordinates
    "Software Engineering Interns - Summer 2027",
])
def test_intern_roles_with_staff_words_stay_internships(title):
    assert filters.classify_job_type(title) == "internship"


def test_repo_internship_sources_need_no_intern_in_the_title(cfg):
    """Simplify and zshah list internships only; their titles are often bare."""
    for source in ("simplify", "zshah"):
        ok, _ = filters.matches(_listing(title="Software Engineer", source=source,
                                         season="Summer 2027"), cfg)
        assert ok, source
    ok, reason = filters.matches(_listing(title="Software Engineer",
                                          source="ats:greenhouse"), cfg)
    assert not ok


def test_explicit_job_type_wins_over_the_title(cfg):
    listing = _listing(title="Software Engineer I", job_type="new_grad",
                       posted_at="")
    cfg.job_types = ["internship"]
    assert filters.matches(listing, cfg)[0] is False
    cfg.job_types = ["new_grad"]
    assert filters.matches(listing, cfg)[0] is True


def test_new_grad_for_an_earlier_class_is_filtered(cfg):
    cfg.terms = ["Summer 2027", "Fall 2026"]
    ok, reason = filters.matches(_listing(title="2026 New Grad Software Engineer"), cfg)
    assert not ok and reason == "new-grad class of 2026"
    ok, _ = filters.matches(_listing(title="New Grad Software Engineer 2027"), cfg)
    assert ok


def test_undated_new_grad_is_judged_by_its_posting_date(cfg):
    cfg.terms = ["Summer 2027"]
    base = dict(title="Software Engineer I", job_type="new_grad")
    # posted in March 2026: the class of 2026's cycle
    ok, reason = filters.matches(_listing(posted_at="1774000000", **base), cfg)
    assert not ok and "previous hiring cycle" in reason
    # posted in September 2026, in ms and as ISO: this cycle
    assert filters.matches(_listing(posted_at="1788000000000", **base), cfg)[0]
    assert filters.matches(_listing(posted_at="2026-09-01T00:00:00Z", **base), cfg)[0]
    assert filters.matches(_listing(posted_at="", **base), cfg)[0]


# ---- graduate-only -------------------------------------------------------

def test_simplify_degrees_field_marks_graduate_only(cfg):
    for degrees in (["Master's"], ["PhD"], ["Master's", "PhD"], ["MBA"]):
        ok, reason = filters.matches(_listing(degrees=degrees), cfg)
        assert not ok and reason.startswith("graduate-only role"), degrees
    for degrees in (["Bachelor's"], ["Bachelor's", "Master's"], ["Associate's"], []):
        assert filters.matches(_listing(degrees=degrees), cfg)[0], degrees


def test_graduate_titles_without_the_exclude_keywords(cfg):
    cfg.exclude_keywords = []
    for title in ("ML Intern (Masters)", "Research Intern - MS Students",
                  "Postdoctoral Research Intern"):
        ok, reason = filters.matches(_listing(title=title + " - Summer 2027"), cfg)
        assert not ok and reason == "graduate-level role", title
    ok, _ = filters.matches(_listing(title="Software Intern (BS/MS) - Summer 2027"), cfg)
    assert ok


def test_graduate_reasons_that_cannot_be_rederived_are_sticky():
    assert filters.is_sticky_reason("graduate-only role (Master's)")
    assert filters.is_sticky_reason("already applied (ledger)")
    assert not filters.is_sticky_reason("graduate-level role")
    assert not filters.is_sticky_reason(None)


# ---- technical override and the non-technical screen ---------------------

@pytest.mark.parametrize("title", [
    "Software Engineer Intern - IT",
    "Software Engineer Intern, Sales Platform",
    "Talent Acquisition Data Engineering Intern",
    "Web Development Intern - Marketing & Communications",
    "Environmental Data Science Intern",
])
def test_a_technical_title_survives_an_excluded_word(cfg, title):
    ok, reason = filters.matches(_listing(title=title, season="Summer 2027"), cfg)
    assert ok, reason


def test_the_excluded_term_itself_is_not_technical_evidence():
    ex = ["Software Engineer in Test", "Test Engineer", "Sales"]
    assert filters.role_excluded("Software Engineer in Test Intern", ex) == \
        "Software Engineer in Test"
    assert filters.role_excluded("Sales Engineer Intern", ex) == "Sales"


@pytest.mark.parametrize("title,family", [
    ("Intern Communications", "communications"),
    ("People Partner Intern", "people"),
    ("Learning & Development Intern", "people"),
    ("Asset Management Intern", "finance"),
    ("Civil Engineering Intern", "civil"),
    ("Environmental Engineering Co-op", "environmental"),
    ("Coal and Coke Quality Co-op", "chemical"),
])
def test_non_technical_roles_are_screened_out(cfg, title, family):
    ok, reason = filters.matches(_listing(title=title, season="Summer 2027"), cfg)
    assert not ok and reason == f"non-technical role ({family})"


def test_wanted_roles_can_opt_a_family_back_in(cfg):
    cfg.wanted_roles = "software, civil engineering"
    assert filters.matches(_listing(title="Civil Engineering Intern",
                                    season="Summer 2027"), cfg)[0]
    cfg.wanted_roles = ""          # blank turns the screen off entirely
    assert filters.matches(_listing(title="Asset Management Intern",
                                    season="Summer 2027"), cfg)[0]


# ---- companies and sponsorship ------------------------------------------

def test_excluded_company_matches_a_board_token(cfg):
    cfg.exclude_companies = ["Goldman Sachs"]
    for company in ("goldmansachs", "Goldman Sachs, Inc.", "GOLDMAN-SACHS"):
        ok, reason = filters.matches(_listing(company=company), cfg)
        assert not ok and "excluded company" in reason, company
    assert filters.matches(_listing(company="Goldman Tech"), cfg)[0]


def test_no_sponsorship_spelled_with_a_hyphen(cfg):
    cfg.skip_no_sponsorship = True
    for text in ("no-sponsorship", "Does Not Offer Sponsorship", "no_sponsorship"):
        ok, reason = filters.matches(_listing(sponsorship=text), cfg)
        assert not ok and reason == "no visa sponsorship", text
    assert filters.matches(_listing(sponsorship="offers"), cfg)[0]


def test_citizens_only_spelled_zshah_style(cfg):
    cfg.skip_citizens_only = True
    ok, reason = filters.matches(_listing(sponsorship="citizens-only"), cfg)
    assert not ok and reason == "requires U.S. citizenship"


# ---- broad sources need a technical title ----------------------------------

@pytest.mark.parametrize("title", [
    "Supply Chain Intern - Fall Season",
    "Transportation Intern - Texas (Spring 2027)",
    "Internships - Expression of Interest",
    "Aviation Design Intern - Expression of Interest",
    "Business Development Intern",
    "Product Designer, Internship",
    "Market Research Intern",                 # research, but not that kind
    "Trading Operations Intern",
])
def test_company_boards_need_a_technical_title(cfg, title):
    for source in ("ats:greenhouse", "ats:lever", "ats:ashby"):
        ok, reason = filters.matches(_listing(title=title, source=source), cfg)
        assert not ok and reason == "not a technical role (company board)", \
            (title, source)
    ok, reason = filters.matches(_listing(title=title, source="jobfinder"), cfg)
    assert not ok and reason == "not a technical role (job search)"


@pytest.mark.parametrize("title", [
    "Software Engineering Intern",
    "Mechanical Engineering Co-op",
    "Neuroengineer Intern",
    "Applied Researcher Intern",
    "Quantitative Trader (Intern)",
    "GNC Intern",
    "Propulsion Intern",
    "RTL Intern",
    "Firmware Intern",
    "React Native Intern",
    "C++ Developer Intern",
    "Technology Intern - Singapore",
    "Integration & Test Intern",
    "Computational Biology Co-Op",
])
def test_company_boards_keep_technical_titles(cfg, title):
    ok, reason = filters.matches(_listing(title=title, source="ats:greenhouse"),
                                 cfg)
    assert ok, (title, reason)


def test_sales_engineers_stay_out_despite_the_engineering_signal(cfg):
    ok, reason = filters.matches(_listing(title="Sales Engineer Intern",
                                          source="ats:lever"), cfg)
    assert not ok and reason == "excluded role (Sales)"


def test_curated_sources_do_not_need_a_technical_title(cfg):
    for source in ("simplify", "simplify_newgrad", "zshah", "github:someone/repo"):
        assert filters.matches(_listing(title="Supply Chain Intern",
                                        source=source), cfg)[0], source
    ok, reason = filters.matches(_listing(title="Marketing Intern",
                                          source="simplify"), cfg)
    assert not ok and reason == "excluded role (Marketing)"


def test_blank_wanted_roles_lifts_the_board_screen(cfg):
    cfg.wanted_roles = ""
    assert filters.matches(_listing(title="Supply Chain Intern",
                                    source="ats:greenhouse"), cfg)[0]


def test_ug_ms_title_is_open_to_undergrads(cfg):
    listing = _listing(title="Campus Quantitative Researcher, UG/MS (Intern)")
    assert filters.graduate_only(listing) is None


# ---- posting dates ---------------------------------------------------------

def test_normalize_posted_handles_every_source_format():
    now = 1790000000.0                              # 2026-09-21T14:13:20Z
    assert filters.normalize_posted("1788000000") == "2026-08-29T10:40:00"
    assert filters.normalize_posted("1788000000000") == "2026-08-29T10:40:00"
    assert filters.normalize_posted("2026-08-13T15:16:39-04:00") == \
        "2026-08-13T19:16:39"
    assert filters.normalize_posted("2026-08-14T00:00:00Z") == "2026-08-14T00:00:00"
    assert filters.normalize_posted("2026-09-08") == "2026-09-08T00:00:00"
    assert filters.normalize_posted("Sep 08", now) == "2026-09-08T00:00:00"
    assert filters.normalize_posted("Dec 30", now) == "2025-12-30T00:00:00"
    assert filters.normalize_posted("Aug 1, 2025", now) == "2025-08-01T00:00:00"
    assert filters.normalize_posted("3d", now) == "2026-09-18T14:13:20"
    assert filters.normalize_posted("1mo", now) == "2026-08-22T14:13:20"
    for junk in ("", None, "soon", "Feb 30"):
        assert filters.normalize_posted(junk, now) == ""


# ---- location --------------------------------------------------------------

@pytest.mark.parametrize("location", [
    "", "San Jose, CA", "NYC", "SF", "Remote", "Remote in USA", "United States",
    "Chicago IL USA", "Irvine CA", "USA VA Falls Church", "Remote, US",
    "Boston, Massachusetts", "Chicago, New York City",
    "Toronto, ON, Canada; Austin, TX", "Paris, TX", "New Mexico",
    "Multiple Locations (Traveling Project Work)", "Pune, IN, Austin, TX"])
def test_us_locations(location):
    assert filters.is_us_location(location) is True


@pytest.mark.parametrize("location", [
    "London, UK", "Toronto", "Toronto, ON, Canada", "Remote - Canada",
    "Remote in Canada", "Montreal", "Singapore", "Amsterdam",
    "Waterloo, ON, Canada", "Munich, DE", "Bangalore, IN", "Calgary, AB"])
def test_non_us_locations(location):
    assert filters.is_us_location(location) is False


# ---- citizenship / clearance follows needs_sponsorship ---------------------

NEEDS = {"needs_sponsorship": "Yes"}


@pytest.mark.parametrize("listing, reason", [
    (dict(sponsorship="U.S. Citizenship is Required"), "requires U.S. citizenship"),
    (dict(sponsorship="citizens-only"), "requires U.S. citizenship"),
    (dict(title="Software Intern \U0001f1fa\U0001f1f8 - Summer 2027"),
     "requires U.S. citizenship"),
    (dict(title="Software Engineer Intern (US Citizen) - Summer 2027"),
     "requires U.S. citizenship"),
    (dict(title="Software Intern - Secret Clearance - Summer 2027"),
     "requires a security clearance"),
    (dict(title="Embedded Software Intern TS/SCI - Summer 2027"),
     "requires a security clearance"),
    (dict(title="Top Secret Software Intern - Summer 2027"),
     "requires a security clearance"),
])
def test_citizens_only_skipped_when_you_need_sponsorship(cfg, listing, reason):
    assert filters.matches(_listing(**listing), cfg, NEEDS) == (False, reason)
    assert filters.matches(_listing(**listing), cfg,
                           {"needs_sponsorship": "No"})[0] is True
    assert filters.matches(_listing(**listing), cfg)[0] is True


def test_skip_citizens_only_forces_the_skip_without_a_profile(cfg):
    cfg.skip_citizens_only = True
    listing = _listing(title="Software Intern - Secret Clearance - Summer 2027")
    assert filters.matches(listing, cfg, {"needs_sponsorship": "No"})[0] is False


def test_secrets_is_not_a_clearance(cfg):
    listing = _listing(title="Secrets Management Software Intern - Summer 2027")
    assert filters.matches(listing, cfg, NEEDS)[0] is True


def test_needs_sponsorship_reads_loose_answers():
    for yes in ("Yes", "yes", "Y", "true", True):
        assert filters.needs_sponsorship({"needs_sponsorship": yes})
    for no in ("No", "", None, False):
        assert not filters.needs_sponsorship({"needs_sponsorship": no})
    assert not filters.needs_sponsorship(None)


# ---- Workday ---------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/123",
    "https://wd3.myworkdaysite.com/recruiting/acme/External/job/1",
    "https://wd5.myworkday.com/acme/d/inst/1$9/job",
])
def test_workday_is_skipped(cfg, url):
    assert filters.is_workday(url)
    assert filters.matches(_listing(url=url), cfg) == \
        (False, "Workday not supported yet")
    cfg.skip_workday = False
    assert filters.matches(_listing(url=url), cfg)[0] is True


def test_workday_lookalikes_are_not_workday():
    for url in ("https://boards.greenhouse.io/workday/jobs/1",
                "https://myworkdayjobs.com.evil.example/x", "", "not a url"):
        assert not filters.is_workday(url)
