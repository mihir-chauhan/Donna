"""Jobs from any GitHub repo that lists them.

The internship and new-grad lists people pass around are GitHub repos, and they
come in three shapes: Simplify's structured `.github/scripts/listings.json`
(also used by its many forks), a README with a Markdown or HTML table, or a CSV
under `data/`. `fetch(repo_url)` tries them in that order, because the
structured file is the most faithful and a README table is the most common.

README tables follow shared conventions worth decoding rather than dropping:
"↳" in the company column means "same company as the row above", 🔒 marks a
closed posting, and 🛂 / 🇺🇸 / 🎓 flag no-sponsorship, citizenship-required and
advanced-degree-required roles.
"""
from __future__ import annotations


import csv
import hashlib
import html
import io
import logging
import re
from urllib.parse import urlsplit

import requests

from . import filters
from .db import normalize_url

log = logging.getLogger("ajap.github_source")

UA = {"User-Agent": "AJAP/0.1 (personal job application assistant)"}
TIMEOUT = 25
RAW = "https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{path}"
BRANCHES = ("dev", "main", "master")
LISTINGS_PATH = ".github/scripts/listings.json"
CSV_GUESSES = ("data/internships.csv", "data/jobs.csv", "data/listings.csv",
               "data/new_grad.csv")

NO_SPONSORSHIP = "Does Not Offer Sponsorship"
CITIZENS_ONLY = "U.S. Citizenship is Required"

# Column-name fragments, matched against lowercased header text.
_COLUMNS = {
    "company": ("company", "employer", "organization"),
    "title": ("role", "position", "title", "job"),
    "location": ("location", "city"),
    "url": ("application", "apply", "link", "posting", "url"),
    "season": ("season", "term"),
    "posted_at": ("date", "posted", "age"),
}
# Links in an apply cell that are not the application itself.
_NOT_APPLY_HOSTS = ("simplify.jobs", "imgur.com", "shields.io",
                    "githubusercontent.com")
_HREF_RE = re.compile(r"""<a\s[^>]*href\s*=\s*["']([^"']+)["']""", re.I)
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")
_BARE_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_TAG_RE = re.compile(r"<[^>]+>")
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍]+")
_CONTINUATION = "↳"


# ------------------------------------------------------------------ helpers

def parse_repo_url(url: str) -> tuple[str, str] | None:
    """(owner, repo) from a GitHub URL, or None if it is not one."""
    m = re.match(r"(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)",
                 (url or "").strip())
    if not m:
        return None
    return m.group(1), re.sub(r"\.git$", "", m.group(2))


def repo_job_type(repo: str) -> str:
    """What a repo lists, judged by its name: the fallback job type."""
    name = repo.lower()
    if re.search(r"new[-_ ]?grad", name):
        return "new_grad"
    if re.search(r"co[-_ ]?op", name):
        return "coop"
    if "intern" in name:
        return "internship"
    return ""


def _repo_year(repo: str) -> int:
    years = set(re.findall(r"20\d\d", repo))
    return int(years.pop()) if len(years) == 1 else 0


def dated_season(season: str, repo_year: int) -> str:
    """Give a bare season ("Summer") the year its repo implies.

    Forks of the Simplify list write "Summer" / "Fall" with no year, the year
    being in the repo's name ("Summer2027-Internships"). Such a repo covers one
    recruiting cycle: Fall is the autumn before, Winter/Spring/Summer the year
    itself. Without this every one of their rows reads as season-unknown.
    """
    if not season or not repo_year or re.search(r"\d", season):
        return season
    def year_for(m):
        word = m.group(0)
        year = repo_year - 1 if word.lower() in ("fall", "autumn") else repo_year
        return f"{word} {year}"
    return re.sub(r"\b(spring|summer|fall|autumn|winter)\b", year_for, season,
                  flags=re.I)


def _listing_id(prefix: str, url: str, fallback: str) -> str:
    key = normalize_url(url) or fallback
    return f"{prefix}:{hashlib.sha1(key.encode()).hexdigest()[:16]}"


def _job_type(title: str, season: str, default: str) -> str:
    return filters.classify_job_type(title, season) or default


# ------------------------------------------------------ Simplify listings.json

def listings_from_simplify(items, source: str, id_prefix: str = "",
                           job_type: str = "", repo_year: int = 0) -> list[dict]:
    """Listings from Simplify's listings.json format (and its forks')."""
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if not item.get("is_visible", True) or not item.get("active", True):
            continue
        title = item.get("title", "")
        season = dated_season(
            ", ".join(item.get("terms") or []) or item.get("season", "") or "",
            repo_year)
        listing = {
            "id": f"{id_prefix or source}:{item.get('id', '')}",
            "source": source,
            "company": item.get("company_name", ""),
            "title": title,
            "url": item.get("url", ""),
            "season": season,
            "location": ", ".join(item.get("locations") or []),
            "sponsorship": item.get("sponsorship", ""),
            "posted_at": str(item.get("date_posted", "")),
            "job_type": _job_type(title, season, job_type),
        }
        if item.get("degrees"):
            listing["degrees"] = list(item["degrees"])
        if item.get("category"):
            listing["category"] = item["category"]
        out.append(listing)
    return out


# ------------------------------------------------------------ README tables

def _cell_links(raw: str) -> list[str]:
    """Links in a cell: <a href>, [text](url), or a bare URL (CSV cells)."""
    links = _HREF_RE.findall(raw) + [u for _t, u in _MD_LINK_RE.findall(raw)]
    if not links:
        links = _BARE_URL_RE.findall(raw)
    return [html.unescape(u) for u in links if u.startswith("http")]


def _cell_text(raw: str) -> str:
    text = _MD_LINK_RE.sub(r"\1", raw)
    text = re.sub(r"<br\s*/?>|</br>", ", ", text, flags=re.I)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text).replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", text).strip(" ,")


def _apply_link(cell: str) -> str:
    for link in _cell_links(cell):
        host = urlsplit(link).netloc.lower()
        if not any(h in host for h in _NOT_APPLY_HOSTS):
            return link
    return ""


def _map_columns(headers: list[str]) -> dict:
    """{field: column index} from header text; first match wins per field."""
    found = {}
    for i, header in enumerate(h.lower() for h in headers):
        for field, keys in _COLUMNS.items():
            if field not in found and any(k in header for k in keys):
                found[field] = i
                break
    return found


def _rows_to_listings(headers, rows, prefix: str, source: str,
                      default_type: str, repo_year: int = 0) -> list[dict]:
    cols = _map_columns([_cell_text(h) for h in headers])
    if "company" not in cols or "title" not in cols:
        return []
    out, company = [], ""

    def cell(row, field):
        i = cols.get(field)
        return row[i] if i is not None and i < len(row) else ""

    for row in rows:
        raw_company, raw_title = cell(row, "company"), cell(row, "title")
        name = _EMOJI_RE.sub("", _cell_text(raw_company)).strip()
        if name != _CONTINUATION and _CONTINUATION not in raw_company:
            company = name
        if "🔒" in "".join(row):
            continue  # closed
        url = _apply_link(cell(row, "url")) or _apply_link(raw_title)
        title_text = _cell_text(raw_title)
        if not url or not company or not title_text:
            continue
        flags = "".join(row)
        sponsorship = ""
        if "🇺🇸" in flags:
            sponsorship = CITIZENS_ONLY
        elif "🛂" in flags:
            sponsorship = NO_SPONSORSHIP
        title = _EMOJI_RE.sub("", title_text).strip(" -")
        season = dated_season(_cell_text(cell(row, "season")), repo_year)
        listing = {
            "id": _listing_id(prefix, url, f"{company}|{title}"),
            "source": source, "company": company, "title": title, "url": url,
            "season": season, "location": _cell_text(cell(row, "location")),
            "sponsorship": sponsorship,
            "posted_at": _cell_text(cell(row, "posted_at")),
            "job_type": _job_type(title, season, default_type),
        }
        if "🎓" in flags:
            listing["degrees"] = ["Advanced degree"]
        out.append(listing)
    return out


def _split_md_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip() for c in line.split("|")]


def parse_markdown_tables(text: str, prefix: str, source: str,
                          default_type: str = "", repo_year: int = 0) -> list[dict]:
    """Listings from every pipe table in a Markdown document."""
    out, lines, i = [], (text or "").splitlines(), 0
    while i < len(lines) - 1:
        if lines[i].lstrip().startswith("|") and \
                re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            headers = _split_md_row(lines[i])
            rows, i = [], i + 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(_split_md_row(lines[i]))
                i += 1
            out += _rows_to_listings(headers, rows, prefix, source,
                                     default_type, repo_year)
        else:
            i += 1
    return out


_TABLE_RE = re.compile(r"<table\b.*?</table>", re.I | re.S)
_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)
_TH_RE = re.compile(r"<th\b[^>]*>(.*?)</th>", re.I | re.S)
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.I | re.S)


def parse_html_tables(text: str, prefix: str, source: str,
                      default_type: str = "", repo_year: int = 0) -> list[dict]:
    """Listings from every <table> in a document (Simplify's README style)."""
    out = []
    for table in _TABLE_RE.findall(text or ""):
        headers, rows = [], []
        for tr in _TR_RE.findall(table):
            ths = _TH_RE.findall(tr)
            if ths and not headers:
                headers = ths
            elif not ths:
                rows.append(_TD_RE.findall(tr))
        if headers:
            out += _rows_to_listings(headers, rows, prefix, source,
                                     default_type, repo_year)
    return out


def parse_csv(text: str, prefix: str, source: str,
              default_type: str = "", repo_year: int = 0) -> list[dict]:
    """Listings from a CSV whose header names company / title / url columns."""
    reader = csv.reader(io.StringIO(text or ""))
    try:
        headers = next(reader)
    except StopIteration:
        return []
    return _rows_to_listings(headers, [r for r in reader if r], prefix, source,
                             default_type, repo_year)


# -------------------------------------------------------------------- fetch

def _get(url: str, session) -> requests.Response | None:
    try:
        resp = session.get(url, headers=UA, timeout=TIMEOUT)
    except requests.RequestException as e:
        log.debug("GET %s failed: %s", url, e)
        return None
    return resp if resp.status_code == 200 else None


def _first(owner: str, repo: str, path: str, session):
    """(branch, response) for the first branch that has `path`."""
    for branch in BRANCHES:
        resp = _get(RAW.format(owner=owner, repo=repo, branch=branch, path=path),
                    session)
        if resp is not None:
            return branch, resp
    return None, None


def _csv_paths(owner: str, repo: str, session) -> list[str]:
    """CSV files under data/, via the contents API, else the usual names."""
    resp = _get(f"https://api.github.com/repos/{owner}/{repo}/contents/data",
                session)
    try:
        names = [f["path"] for f in resp.json()
                 if f.get("name", "").endswith(".csv")] if resp else []
    except (ValueError, TypeError, AttributeError):
        names = []
    return names or list(CSV_GUESSES)


def fetch(repo_url: str, session=requests) -> list[dict]:
    """Every open listing in a GitHub repo. Raises ValueError for a non-repo URL.

    Returns [] (rather than raising) when the repo has no recognisable listing
    format, so one odd repo in the list does not fail the poll.
    """
    parsed = parse_repo_url(repo_url)
    if not parsed:
        raise ValueError(f"not a GitHub repository URL: {repo_url}")
    owner, repo = parsed
    source = f"github:{owner}/{repo}"
    default_type, year = repo_job_type(repo), _repo_year(repo)

    _branch, resp = _first(owner, repo, LISTINGS_PATH, session)
    if resp is not None:
        try:
            out = listings_from_simplify(resp.json(), source, source,
                                         default_type, year)
        except ValueError:
            out = []
        if out:
            return out

    _branch, resp = _first(owner, repo, "README.md", session)
    if resp is not None:
        out = (parse_html_tables(resp.text, source, source, default_type, year)
               + parse_markdown_tables(resp.text, source, source, default_type,
                                       year))
        if out:
            return out

    for path in _csv_paths(owner, repo, session):
        _branch, resp = _first(owner, repo, path, session)
        if resp is not None:
            out = parse_csv(resp.text, source, source, default_type, year)
            if out:
                return out
    log.warning("%s: no listings.json, README table or data/*.csv found", repo_url)
    return []
