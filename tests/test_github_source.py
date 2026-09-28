"""Tests for ajap.github_source — every fetch is served from inline fixtures."""
import json

import pytest

from ajap import github_source as gh

RAW = "https://raw.githubusercontent.com/acme/{repo}/{branch}/{path}"


class FakeResponse:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text

    def json(self):
        return json.loads(self.text)


class FakeSession:
    """Serves {url: text}; everything else is a 404. Records what was asked."""

    def __init__(self, files):
        self.files = files
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if url in self.files:
            return FakeResponse(200, self.files[url])
        return FakeResponse(404)


def _raw(repo, branch, path):
    return RAW.format(repo=repo, branch=branch, path=path)


# --------------------------------------------------------------- repo URLs

@pytest.mark.parametrize("url,expected", [
    ("https://github.com/SimplifyJobs/New-Grad-Positions", ("SimplifyJobs", "New-Grad-Positions")),
    ("github.com/a/b.git", ("a", "b")),
    ("https://github.com/a/b/tree/dev/README.md", ("a", "b")),
    ("https://gitlab.com/a/b", None),
    ("", None),
])
def test_parse_repo_url(url, expected):
    assert gh.parse_repo_url(url) == expected


def test_repo_name_implies_a_job_type():
    assert gh.repo_job_type("New-Grad-Positions") == "new_grad"
    assert gh.repo_job_type("Summer2027-Internships") == "internship"
    assert gh.repo_job_type("Coop-List") == "coop"
    assert gh.repo_job_type("jobs") == ""


def test_a_bare_season_takes_the_repo_year():
    assert gh.dated_season("Summer", 2027) == "Summer 2027"
    assert gh.dated_season("Fall", 2027) == "Fall 2026"      # the autumn before
    assert gh.dated_season("Summer 2026", 2027) == "Summer 2026"
    assert gh.dated_season("Summer", 0) == "Summer"


# ------------------------------------------------------------ listings.json

LISTINGS = [
    {"id": "1", "company_name": "Acme", "title": "SWE Intern",
     "url": "https://jobs.lever.co/acme/1", "season": "Summer",
     "locations": ["NYC"], "sponsorship": "Other", "date_posted": 1788000000,
     "active": True, "is_visible": True, "degrees": ["Bachelor's"]},
    {"id": "2", "company_name": "Gone", "title": "Old Intern",
     "url": "https://x.com/2", "active": False},
]


def test_listings_json_is_preferred():
    session = FakeSession({_raw("Summer2027-Internships", "main",
                                gh.LISTINGS_PATH): json.dumps(LISTINGS)})
    out = gh.fetch("https://github.com/acme/Summer2027-Internships", session)
    assert len(out) == 1
    l = out[0]
    assert l["id"] == "github:acme/Summer2027-Internships:1"
    assert l["source"] == "github:acme/Summer2027-Internships"
    assert l["season"] == "Summer 2027"
    assert l["job_type"] == "internship"
    assert l["degrees"] == ["Bachelor's"]
    # dev was tried first, then main
    assert session.calls[:2] == [
        _raw("Summer2027-Internships", "dev", gh.LISTINGS_PATH),
        _raw("Summer2027-Internships", "main", gh.LISTINGS_PATH)]


# ------------------------------------------------------------- README tables

MARKDOWN_README = """
# Jobs

| Company | Role | Location | Application/Link | Date Posted |
| ------- | ---- | -------- | ---------------- | ----------- |
| **[Acme](https://acme.com)** | Software Engineer Intern 🛂 | NYC | <a href="https://boards.greenhouse.io/acme/jobs/1"><img src="https://i.imgur.com/x.png" alt="Apply"></a> | Aug 21 |
| ↳ | Data Intern 🇺🇸 | Remote | [Apply](https://jobs.lever.co/acme/2) | Aug 21 |
| Zeta | ML Intern 🎓 | SF | <a href="https://jobs.ashbyhq.com/zeta/3">Apply</a> | Aug 20 |
| Closed Co | Robotics Intern | Boston | 🔒 | Aug 19 |
| NoLink | Intern | Boston | | Aug 19 |
"""


def test_markdown_table_with_continuation_rows_and_markers():
    out = gh.parse_markdown_tables(MARKDOWN_README, "p", "src", "internship")
    assert [(l["company"], l["title"]) for l in out] == [
        ("Acme", "Software Engineer Intern"), ("Acme", "Data Intern"),
        ("Zeta", "ML Intern")]
    assert out[0]["url"] == "https://boards.greenhouse.io/acme/jobs/1"
    assert out[1]["url"] == "https://jobs.lever.co/acme/2"
    assert out[0]["sponsorship"] == gh.NO_SPONSORSHIP
    assert out[1]["sponsorship"] == gh.CITIZENS_ONLY
    assert out[2]["degrees"] == ["Advanced degree"]
    assert out[0]["location"] == "NYC"
    assert all(l["job_type"] == "internship" for l in out)
    assert len({l["id"] for l in out}) == 3


HTML_README = """
<table>
<thead><tr><th>Company</th><th>Role</th><th>Location</th><th>Application</th><th>Age</th></tr></thead>
<tbody>
<tr>
<td><strong><a href="https://simplify.jobs/c/Acme">🔥 Acme</a></strong></td>
<td>Software Engineer, New Grad</td>
<td>NYC</br>Remote</td>
<td><div><a href="https://acme.wd1.myworkdayjobs.com/x/job/1?utm_source=Simplify"><img src="https://i.imgur.com/a.png" alt="Apply"></a> <a href="https://simplify.jobs/p/1"><img alt="Simplify"></a></div></td>
<td>0d</td>
</tr>
<tr>
<td>↳</td>
<td>Data Engineer &amp; Analyst</td>
<td>Austin, TX</td>
<td><a href="https://jobs.lever.co/acme/5">Apply</a></td>
<td>1d</td>
</tr>
<tr>
<td>Shut</td><td>Engineer</td><td>X</td><td>🔒</td><td>2d</td>
</tr>
</tbody>
</table>
"""


def test_html_table_skips_simplify_links_and_closed_rows():
    out = gh.parse_html_tables(HTML_README, "p", "src", "new_grad")
    assert [(l["company"], l["title"]) for l in out] == [
        ("Acme", "Software Engineer, New Grad"), ("Acme", "Data Engineer & Analyst")]
    assert out[0]["url"].startswith("https://acme.wd1.myworkdayjobs.com/x/job/1")
    assert out[0]["location"] == "NYC, Remote"
    assert out[1]["job_type"] == "new_grad"        # from the repo, not the title


def test_readme_is_used_when_there_is_no_listings_json():
    session = FakeSession({_raw("jobs", "master", "README.md"): MARKDOWN_README})
    out = gh.fetch("https://github.com/acme/jobs", session)
    assert len(out) == 3
    assert out[0]["source"] == "github:acme/jobs"


# ---------------------------------------------------------------------- CSV

CSV = ("company,title,url,location,season\n"
       "Acme,Robotics Intern,https://jobs.lever.co/acme/7,Boston,Summer\n"
       "Zeta,Co-op Engineer,https://jobs.lever.co/zeta/8,SF,Fall 2026\n")


def test_csv_under_data_is_the_last_resort():
    session = FakeSession({
        "https://api.github.com/repos/acme/Intern-2027/contents/data":
            json.dumps([{"name": "roles.csv", "path": "data/roles.csv"}]),
        _raw("Intern-2027", "main", "data/roles.csv"): CSV,
    })
    out = gh.fetch("https://github.com/acme/Intern-2027", session)
    assert [(l["company"], l["job_type"], l["season"]) for l in out] == [
        ("Acme", "internship", "Summer 2027"), ("Zeta", "coop", "Fall 2026")]


def test_an_unrecognised_repo_yields_nothing_rather_than_raising():
    assert gh.fetch("https://github.com/acme/empty", FakeSession({})) == []


def test_a_non_github_url_is_an_error():
    with pytest.raises(ValueError):
        gh.fetch("https://example.com/jobs", FakeSession({}))
