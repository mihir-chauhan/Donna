"""Decide whether a discovered listing should be queued for application.

Everything here is deterministic keyword work — no model calls — because it runs
over tens of thousands of postings per poll. The bar is deliberately asymmetric:
a wrong skip costs a job, a wrong keep costs a few seconds of the operator's
review, so anything ambiguous stays queued.
"""
from __future__ import annotations


import re
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

def _words(*terms: str) -> re.Pattern:
    return re.compile(r"\b(" + "|".join(terms) + r")\b", re.I)


# ---------------------------------------------------------------- job types

INTERN_RE = re.compile(
    r"\b(interns?(hips?)?|summer\s+(analyst|associate)s?)\b", re.I)
COOP_RE = re.compile(r"\bco[- ]?ops?\b", re.I)
NEW_GRAD_RE = re.compile(
    r"\b(new[- ]?grad(uate)?s?|recent[- ]grad(uate)?s?|university[- ]grad(uate)?s?"
    r"|college[- ]grad(uate)?s?|early[- ]career|entry[- ]level|campus[- ]hire"
    r"|university[- ]hire|graduate\s+(program|scheme|engineer|software|developer"
    r"|analyst|rotational)|class\s+of\s+20\d\d)\b", re.I)

# Sources whose every listing is an internship by construction; their titles
# are often bare ("Software Engineer") because the repo, not the title, says so.
INTERNSHIP_SOURCES = {"simplify", "zshah"}

JOB_TYPE_LABELS = {"internship": "internship", "new_grad": "new-grad",
                   "coop": "co-op"}

# A staff job that runs an internship program is not an internship: the
# intern word is the object of the role ("Internship Placement Coordinator",
# "Recruiter, Internships", "Manager of Intern Programs"), not the role itself.
_STAFF = (r"(coordinator|manager|director|recruiter|specialist|administrator"
          r"|supervisor|advis[eo]r|officer|lead|partner|mentor|liaison"
          r"|consultant)")
_PROGRAM_WORD = (r"(internships|interns|co-?ops"
                 r"|(intern(ship)?|co-?op)\s+programs?)")
_INTERN_STAFF_RE = re.compile(
    # "Internship Placement Coordinator", "Intern Program Manager"
    r"\b(internships?|" + _PROGRAM_WORD + r")\b[\w\s&/]{0,30}?\b" + _STAFF + r"\b"
    # "Recruiter, Internships", "Coordinator for University Interns"
    r"|\b" + _STAFF + r"\b[\s,:\-\u2013\u2014]*((of|for)\s+)?(the\s+)?"
    r"((university|campus|student|early[- ]career|summer)\s+)?"
    + _PROGRAM_WORD + r"\b", re.I)


def is_intern_staff_role(title: str) -> bool:
    """Whether a title is a staff job about interns rather than an intern role.

    Cutting the staff phrase out must leave no intern/co-op word behind, so
    "Internship Program Coordinator Intern" is still an intern.
    """
    title = title or ""
    if not _INTERN_STAFF_RE.search(title):
        return False
    rest = _INTERN_STAFF_RE.sub(" ", title)
    return not (INTERN_RE.search(rest) or COOP_RE.search(rest))


def classify_job_type(title: str, season: str = "") -> str:
    """"internship" | "new_grad" | "coop" | "" from a title and season text.

    Co-op wins over internship ("Intern/Co-op" is usually a co-op term), and
    internship over new-grad ("New Grad Intern" is still an internship).
    """
    if is_intern_staff_role(title):
        return ""
    text = f"{title or ''} {season or ''}"
    if COOP_RE.search(text):
        return "coop"
    if INTERN_RE.search(title or ""):
        return "internship"
    if NEW_GRAD_RE.search(title or ""):
        return "new_grad"
    return ""


def listing_job_type(listing: dict) -> str:
    """The job type a listing carries, classifying it when it carries none."""
    jt = listing.get("job_type") or classify_job_type(
        listing.get("title", ""), listing.get("season", ""))
    if not jt and listing.get("source") in INTERNSHIP_SOURCES:
        jt = "internship"
    return jt


# ------------------------------------------------------------------ seasons

_SEASON_RE = re.compile(r"(spring|summer|fall|autumn|winter)", re.I)
# A year written as 2027 OR an apostrophe-shorthand like ’27 / '27.
_YEAR_RE = re.compile(r"20(\d{2})|['’](\d{2})")
_YEAR_WINDOW = 28  # max chars between a season word and its year


def _canon_season(word: str) -> str:
    w = word.lower()
    return "Fall" if w == "autumn" else w.title()


def seasons_in_text(text: str) -> set[str]:
    """Extract {"Summer 2027", ...} from messy title text.

    Handles apostrophe-year shorthand ("'27" -> 2027) and combined forms
    ("Spring/Summer '27", "Fall '26 & Spring/Summer '27") by pairing each season
    word with the nearest year that follows it (falling back to the nearest year
    before it). A season word with no nearby year yields nothing, so such a
    listing reads as ambiguous rather than as a false match.
    """
    text = text or ""
    years = [(m.start(), m.end(), "20" + (m.group(1) or m.group(2)))
             for m in _YEAR_RE.finditer(text)]
    if not years:
        return set()
    out = set()
    for sm in _SEASON_RE.finditer(text):
        s_start, s_end = sm.start(), sm.end()
        after = [(ys - s_end, yr) for (ys, _ye, yr) in years
                 if ys >= s_end and ys - s_end <= _YEAR_WINDOW]
        before = [(s_start - ye, yr) for (_ys, ye, yr) in years
                  if ye <= s_start and s_start - ye <= _YEAR_WINDOW]
        pick = min(after) if after else (min(before) if before else None)
        if pick:
            out.add(f"{_canon_season(sm.group(1))} {pick[1]}")
    return out


def detect_seasons(listing: dict) -> set[str]:
    """Lowercased season set from a listing's season field and title."""
    text = "%s %s" % (listing.get("season", ""), listing.get("title", ""))
    return {s.lower() for s in seasons_in_text(text)}


def _new_grad_year(cfg) -> int:
    """The graduating class a new-grad search targets: the latest term year."""
    years = [int(y) for t in (cfg.terms or []) for y in re.findall(r"20\d\d", t)]
    return max(years) if years else 0


def _new_grad_mismatch(listing: dict, cfg) -> str | None:
    """Why a new-grad posting is for a class the operator is not in, if it is.

    A title that names only earlier years ("2026 New Grad") is the previous
    class. Undated postings are judged by when they went up: hiring for the
    class of Y opens the summer before, so one posted before July of Y-1 is
    last year's cycle still listed as active.
    """
    target = _new_grad_year(cfg)
    if not target:
        return None
    years = {int(y) for y in re.findall(r"\b(20\d\d)\b", listing.get("title", ""))}
    if years:
        return None if max(years) >= target else f"new-grad class of {max(years)}"
    posted = posted_epoch(listing.get("posted_at", ""))
    if posted and posted < datetime(target - 1, 7, 1).timestamp():
        return "new-grad posting from a previous hiring cycle"
    return None


# ------------------------------------------------------------ posting dates

_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
     "nov", "dec"), 1)}
_MONTH_DAY_RE = re.compile(r"^([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?$", re.I)
_AGE_RE = re.compile(r"^(\d+)\s*(mo|m|w|d|h)\w*(\s+ago)?$", re.I)
_AGE_SECS = {"h": 3600, "d": 86400, "w": 7 * 86400, "mo": 30 * 86400,
             "m": 30 * 86400}


def posted_epoch(value, now: float = None) -> float:
    """When a posting went up, as epoch seconds; 0 if unknown.

    Sources disagree on the format: Simplify sends epoch seconds, Ashby epoch
    milliseconds, Greenhouse/zshah ISO timestamps, JobFinder bare dates, and
    README tables "Sep 08" or an age like "3d". A date without a zone is UTC.
    """
    text = str(value or "").strip()
    if not text:
        return 0.0
    now = time.time() if now is None else now
    if text.isdigit():
        n = float(text)
        return n / 1000 if n > 1e11 else n
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.timestamp()
    except ValueError:
        pass
    age = _AGE_RE.match(text)
    if age:
        return now - int(age.group(1)) * _AGE_SECS[age.group(2).lower()]
    if text.lower() == "today":
        return now
    md = _MONTH_DAY_RE.match(text)
    if md and md.group(1).lower() in _MONTHS:
        month, day = _MONTHS[md.group(1).lower()], int(md.group(2))
        this_year = datetime.fromtimestamp(now, timezone.utc).year
        year = int(md.group(3) or this_year)
        try:
            stamp = datetime(year, month, day, tzinfo=timezone.utc)
        except ValueError:
            return 0.0
        if not md.group(3) and stamp.timestamp() > now + 86400:
            stamp = stamp.replace(year=year - 1)   # "Dec 20" seen in January
        return stamp.timestamp()
    return 0.0


def normalize_posted(value, now: float = None) -> str:
    """posted_at as a sortable UTC 'YYYY-MM-DDTHH:MM:SS', or '' if unknown."""
    epoch = posted_epoch(value, now)
    if epoch <= 0:
        return ""
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


# ------------------------------------------------------------------ location

_US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut",
    "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida",
    "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri",
    "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio",
    "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "PR": "Puerto Rico"}
# A two-letter state code standing as its own comma/space-separated part
# ("Austin, TX", "Irvine CA", "USA VA Falls Church"); case-sensitive, so the
# word "in" or "or" never reads as a state.
_US_CODE_RE = re.compile(
    r"(?:^|[,;|/(]\s*|\s)(" + "|".join(_US_STATES) + r")(?=\s*(?:$|[,;|/)]|\s))")
_US_WORD_RE = _words(
    r"usa?", r"u\.s\.a?\.?", r"united states( of america)?",
    *(re.escape(n) for n in _US_STATES.values()),
    r"nyc", r"sf", r"south sf", r"la", r"bay area", r"silicon valley",
    r"new york( city)?", r"san francisco", r"los angeles", r"chicago", r"seattle",
    r"boston", r"austin", r"denver", r"atlanta", r"dallas", r"houston",
    r"san diego", r"san jose", r"palo alto", r"mountain view", r"sunnyvale",
    r"pittsburgh", r"philadelphia", r"miami", r"detroit", r"minneapolis",
    r"phoenix", r"portland", r"redmond", r"bellevue")
# "LA" and "US" as words are ambiguous in lowercase text; the regex above is
# case-insensitive, so they count only when written in capitals.
_US_UPPER_ONLY = {"la", "us"}
_NON_US_RE = _words(
    # countries and regions
    r"canada", r"uk", r"u\.k\.", r"united kingdom", r"england", r"scotland",
    r"wales", r"ireland", r"germany", r"france", r"netherlands", r"belgium",
    r"switzerland", r"austria", r"spain", r"portugal", r"italy", r"poland",
    r"czech( republic)?", r"czechia", r"hungary", r"romania", r"greece",
    r"sweden", r"denmark", r"norway", r"finland", r"estonia", r"ukraine",
    r"serbia", r"turkey", r"israel", r"uae", r"united arab emirates",
    r"saudi arabia", r"egypt", r"india", r"pakistan", r"china", r"hong kong",
    r"taiwan", r"japan", r"korea", r"singapore", r"malaysia", r"indonesia",
    r"thailand", r"vietnam", r"philippines", r"australia", r"new zealand",
    r"mexico", r"brazil", r"argentina", r"chile", r"colombia", r"costa rica",
    r"peru", r"south africa", r"nigeria", r"kenya", r"luxembourg",
    r"emea", r"apac", r"latam", r"europe",
    # Canadian provinces
    r"ontario", r"quebec", r"british columbia", r"alberta", r"manitoba",
    r"nova scotia", r"saskatchewan",
    # cities that appear without their country
    r"toronto", r"montr[eé]al", r"vancouver", r"ottawa", r"waterloo",
    r"calgary", r"edmonton", r"markham", r"mississauga", r"kitchener",
    r"winnipeg", r"halifax", r"london", r"dublin", r"edinburgh", r"glasgow",
    r"manchester", r"berlin", r"munich", r"hamburg", r"paris", r"amsterdam",
    r"zurich", r"geneva", r"madrid", r"barcelona", r"lisbon", r"milan",
    r"stockholm", r"copenhagen", r"oslo", r"helsinki", r"warsaw", r"krak[oó]w",
    r"prague", r"tel aviv", r"haifa", r"dubai", r"bangalore", r"bengaluru",
    r"hyderabad", r"pune", r"chennai", r"mumbai", r"delhi", r"gurgaon",
    r"gurugram", r"noida", r"tokyo", r"seoul", r"beijing", r"shanghai",
    r"shenzhen", r"taipei", r"sydney", r"melbourne")
# Canadian province codes, the same shape as the US state codes above.
_NON_US_CODE_RE = re.compile(
    r"(?:^|,\s*)(ON|QC|BC|AB|MB|NS|NB|NL|PE|SK)(?=\s*(?:$|,))")
# State codes that are also country codes ("Munich, DE", "Pune, IN"): they
# only count as US when nothing in the text says otherwise.
_AMBIGUOUS_CODES = {"DE", "IN"}


def is_us_location(location: str) -> bool:
    """Whether a posting's location is in the United States.

    A listing with any US place counts as US ("Toronto, ON; Austin, TX" is
    a US job you could take). "Remote" with no country is US — the sources
    are US job lists. Unknown or blank is US too: us_first only demotes a
    posting that clearly names somewhere else.
    """
    text = (location or "").strip()
    if not text:
        return True
    words = [m.group(0) for m in _US_WORD_RE.finditer(text)
             if m.group(0).lower() not in _US_UPPER_ONLY or m.group(0).isupper()]
    codes = {m.group(1) for m in _US_CODE_RE.finditer(text)}
    foreign = bool(_NON_US_RE.search(text) or _NON_US_CODE_RE.search(text))
    if words or (codes - _AMBIGUOUS_CODES):
        return True
    if codes and not foreign:
        return True
    return not foreign


# ------------------------------------------------------------ technical screen

# Any of these in a title makes it technical, whatever else it says:
# "Software Engineer Intern, Sales Platform" is a software role.
TECH_RE = _words(
    r"software", r"swe", r"sde", r"developer", r"programm(er|ing)", r"coding",
    r"data", r"machine learning", r"ml", r"ai", r"artificial intelligence",
    r"deep learning", r"computer vision", r"nlp", r"llms?", r"robot(s|ics)?",
    r"autonom(y|ous)", r"perception", r"research(ers?)?", r"scientists?",
    r"computer", r"computing", r"firmware", r"embedded", r"hardware",
    r"electrical", r"electronics?", r"fpga", r"asic", r"silicon", r"chips?",
    r"back[- ]?end", r"front[- ]?end", r"full[- ]?stack", r"web", r"mobile",
    r"ios", r"android", r"cloud", r"devops", r"sre", r"site reliability",
    r"infrastructure", r"platform", r"systems?", r"security", r"cyber\w*",
    r"quant(itative)?", r"algorithm(s|ic)?", r"compilers?", r"gpu", r"simulation",
    r"controls", r"mechatronics", r"rf", r"wireless", r"signal processing", r"dsp",
    r"analytics", r"informatics", r"bioinformatics")

# Role families nobody asked for, unless wanted_roles names them. Keyed by the
# word that, appearing in wanted_roles, opts the family back in.
UNWANTED_FAMILIES = {
    "communications": _words(r"communications?", r"public relations", r"pr",
                             r"journalism", r"editorial", r"copywrit\w*",
                             r"content", r"social media", r"events?"),
    "people": _words(r"people (partner|operations|team|(&|and) culture)",
                     r"human resources",
                     r"hr", r"talent", r"recruit\w*", r"learning (&|and) development",
                     r"payroll", r"benefits"),
    "finance": _words(r"asset management", r"wealth management",
                      r"investment banking", r"private equity", r"finance",
                      r"financial analyst", r"accounting", r"accountant", r"audit",
                      r"tax", r"treasury", r"actuarial", r"underwriting",
                      r"credit analyst", r"real estate"),
    "marketing": _words(r"marketing", r"brand", r"sales", r"advertising"),
    "legal": _words(r"legal", r"paralegal", r"compliance"),
    "admin": _words(r"administrative", r"receptionist", r"clerk", r"office assistant",
                    r"customer (service|success|experience)", r"facilities"),
    "civil": _words(r"civil", r"structural", r"geotechnical", r"construction",
                    r"surveying", r"roadway", r"highway",
                    r"bridge (engineer\w*|design)",
                    r"transportation engineer\w*", r"water resources",
                    r"(storm|waste)water", r"plumbing", r"land development",
                    r"architectural engineer\w*", r"fire protection", r"coastal"),
    "environmental": _words(r"environmental", r"sustainability", r"ehs",
                            r"health (&|and) safety"),
    "chemical": _words(r"chemical", r"petroleum", r"midstream", r"mining", r"coal",
                       r"metallurg\w*"),
    "quality": _words(r"quality"),
}


# Company job boards (Greenhouse/Lever/Ashby) list every job a company has, and
# LinkedIn (jobfinder) searches are just as broad — unlike the curated repos,
# whose lists are technical by construction. From these a title must show a
# technical signal of its own to be queued. Engineering in general counts
# here (a "Mechanical Engineering Intern" is an engineering role); the
# excluded-role and family screens have already removed Sales/Support/Civil
# engineers by the time this runs.
BOARD_SOURCE_PREFIXES = ("ats:", "jobfinder")
BOARD_TECH_RE = re.compile(r"(?<![\w+&])(" + "|".join((
    r"\w*engineer(s|ing)?", r"technical", r"technology", r"technologist",
    r"r&d", r"scien(ce|tific)", r"physics", r"math(ematics|ematical)?",
    r"statistic(s|al)?", r"mechanical", r"aerospace", r"aeronautic(s|al)",
    r"astronautic(s|al)", r"propulsion", r"avionics", r"gnc", r"guidance",
    r"navigation", r"optic(s|al)", r"photonics?", r"semiconductors?", r"vlsi",
    r"rtl", r"dft", r"physical design", r"verification", r"circuits?",
    r"automation", r"python", r"java", r"c\+\+", r"rust", r"golang",
    r"react( native)?", r"javascript", r"typescript", r"sql",
    r"computational", r"supercomputing", r"inference", r"world models?",
    r"performance (modeling|tools)", r"sensors?", r"integration (&|and) test",
    # hardware engineering disciplines that often go without "engineer"
    r"thermal", r"thermofluids?", r"fluids?", r"turbomachinery", r"combustion",
    r"mechanisms?", r"payloads?", r"satellites?", r"spacecraft", r"rockets?",
    r"mission design", r"naval architect(ure)?", r"additive manufacturing",
)) + r")(?![\w+&])", re.I)
# Phrases whose tech word is not what the job is about: "Market Research
# Intern" is a business role; "Data Entry" is clerical.
_FALSE_TECH_RE = _words(
    r"(market|equity|investment|credit|policy|legal|user|ux|consumer) research",
    r"data entry", r"business systems")


def is_board_source(source: str) -> bool:
    return (source or "").startswith(BOARD_SOURCE_PREFIXES)


def lacks_technical_signal(title: str) -> bool:
    """Whether a title names nothing technical at all (the board-source bar)."""
    title = _FALSE_TECH_RE.sub(" ", title or "")
    return not (TECH_RE.search(title) or BOARD_TECH_RE.search(title))


def role_excluded(title: str, exclude_roles) -> str | None:
    """Return the excluded role term a title is really about, else None.

    Whole-word match so 'IT' doesn't fire on 'digital'; short all-caps terms
    (IT, QA, SDET) are matched case-sensitively since they're acronyms and the
    lowercase words ('it') appear in normal titles. A title that is still
    technical once the excluded terms are cut out of it is kept: "Software
    Engineer Intern - IT" is a software role that happens to sit in IT, while
    "Software Engineer in Test" leaves nothing technical behind.
    """
    hit, rest = None, title or ""
    for term in exclude_roles or []:
        flags = 0 if (term.isupper() and len(term) <= 4) else re.I
        pattern = re.compile(r"\b" + re.escape(term) + r"\b", flags)
        if pattern.search(rest):
            hit = hit or term
            rest = pattern.sub(" ", rest)
    if hit and TECH_RE.search(rest):
        return None
    return hit


def non_technical_family(title: str, wanted_roles: str = "") -> str | None:
    """The unwanted role family a title belongs to, or None to keep it.

    A technical keyword anywhere keeps the title ("Environmental Data Intern"
    is a data role). Otherwise a title naming an unwanted family is dropped —
    unless wanted_roles mentions that family, which opts it back in. Titles that
    match neither ("Operations Intern", "Mechanical Engineering Co-op") stay
    queued for the operator to judge.
    """
    if not wanted_roles or TECH_RE.search(title or ""):
        return None
    wanted = wanted_roles.lower()
    for family, pattern in UNWANTED_FAMILIES.items():
        if family in wanted:
            continue
        if pattern.search(title or ""):
            return family
    return None


# -------------------------------------------------------------- degree level

_GRAD_TITLE_RE = re.compile(
    r"\b(ph\.?d\.?|doctoral|doctorate|postdoc\w*|mba|master'?s|masters|m\.s\.|"
    r"graduate students?|grad students?)\b", re.I)
_MS_RE = re.compile(r"\bMS\b")  # case-sensitive: "MS" the degree, not "ms"
_UNDERGRAD_RE = re.compile(
    r"\b(bachelor'?s|bs|b\.s\.|ba|ug|undergrad\w*|associate'?s)\b", re.I)
_UNDERGRAD_DEGREES = {"bachelor's", "associate's", "certificate", "high school"}


def graduate_only(listing: dict) -> str | None:
    """Why a listing is for graduate students only, if it is.

    Uses Simplify's `degrees` field when present (a list with no bachelor's or
    associate's entry is graduate-only), else the title — where a mention of
    both levels ("BS/MS") is not graduate-only.
    """
    degrees = listing.get("degrees")
    if isinstance(degrees, (list, tuple)) and degrees:
        if not {str(d).strip().lower() for d in degrees} & _UNDERGRAD_DEGREES:
            return "graduate-only role (%s)" % ", ".join(degrees)
        return None
    title = listing.get("title", "") or ""
    if (_GRAD_TITLE_RE.search(title) or _MS_RE.search(title)) and \
            not _UNDERGRAD_RE.search(title):
        return "graduate-level role"
    return None


# -------------------------------------------------------------- companies

_COMPANY_SUFFIX_RE = re.compile(
    r"\b(inc|llc|ltd|corp|corporation|co|company|plc|gmbh|group)\b\.?", re.I)


def company_key(name: str) -> str:
    """Comparable form of a company name: "Goldman Sachs, Inc." == "goldmansachs"."""
    name = _COMPANY_SUFFIX_RE.sub("", name or "")
    return re.sub(r"[^a-z0-9]", "", name.lower())


# ---------------------------------------------------------- work eligibility

def _sponsorship_text(listing: dict) -> str:
    return re.sub(r"[-_]+", " ", (listing.get("sponsorship") or "").lower())


_CLEARANCE_RE = re.compile(
    r"\b(clearance|ts\s*/\s*sci|ts-sci|top\s+secret|secret"
    r"|polygraph|u\.?s\.?\s+citizens?(hip)?)\b", re.I)
_YES = {"yes", "y", "true", "1"}


def needs_sponsorship(profile) -> bool:
    """Whether the profile says you will need visa sponsorship."""
    value = (profile or {}).get("needs_sponsorship", "")
    return value is True or str(value).strip().lower() in _YES


def citizenship_required(listing: dict) -> str | None:
    """Why a listing is closed to non-citizens, if it says so.

    The curated lists mark it (Simplify "U.S. Citizenship is Required", zshah
    "citizens-only", a 🇺🇸 flag); defense postings say it in the title
    ("Secret clearance", "TS/SCI", "US Citizen").
    """
    title = listing.get("title", "") or ""
    if "citizen" in _sponsorship_text(listing) or "\U0001f1fa\U0001f1f8" in title:
        return "requires U.S. citizenship"
    hit = _CLEARANCE_RE.search(title)
    if hit:
        return "requires U.S. citizenship" if "citizen" in hit.group(0).lower() \
            else "requires a security clearance"
    return None


# ------------------------------------------------------------ unsupported ATS

WORKDAY_REASON = "Workday not supported yet"
_WORKDAY_HOST_RE = re.compile(
    r"(^|\.)(myworkdayjobs\.com|myworkdaysite\.com|myworkday\.com)$", re.I)


def is_workday(url: str) -> bool:
    """Whether a link is a Workday posting (*.myworkdayjobs.com and kin)."""
    try:
        host = urlsplit(url or "").hostname or ""
    except ValueError:
        return False
    return bool(_WORKDAY_HOST_RE.search(host))


# ------------------------------------------------------------------ verdict

def matches(listing: dict, cfg, profile: dict = None) -> tuple[bool, str]:
    """Return (should_queue, reason). Reason explains a rejection.

    `profile` is the stored profile (Store.profile_all()); its
    needs_sponsorship answer decides the citizenship/clearance screen.
    """
    title = listing.get("title", "") or ""
    company = listing.get("company", "") or ""

    if is_intern_staff_role(title):
        return False, "staff role for an internship program, not an internship"
    job_type = listing_job_type(listing)
    if not job_type:
        return False, "not an internship, co-op or new-grad title"
    wanted_types = set(getattr(cfg, "job_types", None) or ["internship"])
    if job_type not in wanted_types:
        return False, f"{JOB_TYPE_LABELS.get(job_type, job_type)} roles not wanted"

    excluded = {company_key(c) for c in cfg.exclude_companies}
    if company_key(company) in excluded - {""}:
        return False, f"excluded company: {company}"

    for kw in cfg.exclude_keywords:
        if kw.lower() in title.lower():
            return False, f"excluded keyword: {kw}"

    bad_role = role_excluded(title, getattr(cfg, "exclude_roles", None))
    if bad_role:
        return False, f"excluded role ({bad_role})"

    family = non_technical_family(title, getattr(cfg, "wanted_roles", ""))
    if family:
        return False, f"non-technical role ({family})"

    # Only when wanted_roles is set, like the family screen: clearing it is how
    # the operator asks for every role.
    if getattr(cfg, "wanted_roles", "") and \
            is_board_source(listing.get("source")) and lacks_technical_signal(title):
        where = "company board" if listing["source"].startswith("ats:") \
            else "job search"
        return False, f"not a technical role ({where})"

    if cfg.include_keywords and not any(
            kw.lower() in title.lower() for kw in cfg.include_keywords):
        return False, "no include keyword matched"

    season_note = "matched"
    if job_type == "new_grad":
        mismatch = _new_grad_mismatch(listing, cfg)
        if mismatch:
            return False, mismatch
    elif cfg.terms:
        wanted = {t.strip().lower() for t in cfg.terms}
        listing_seasons = detect_seasons(listing)
        if listing_seasons and not (listing_seasons & wanted):
            # A confidently-detected season that isn't wanted (e.g. only
            # "Fall 2026") is the one case we filter up front.
            return False, f"season mismatch: {listing.get('season') or title}"
        if not listing_seasons:
            # Ambiguous / unstated season: keep it queued. The application page
            # almost always states the term, so the agent confirms it there and
            # skips only if it's clearly the wrong season (verify-at-open).
            season_note = "season unconfirmed (verify at apply)"

    if cfg.undergrad_only:
        grad = graduate_only(listing)
        if grad:
            return False, grad

    # Citizens-only and clearance postings are skipped when you need
    # sponsorship; skip_citizens_only forces the skip whatever the profile says.
    if needs_sponsorship(profile) or cfg.skip_citizens_only:
        closed = citizenship_required(listing)
        if closed:
            return False, closed
    if cfg.skip_no_sponsorship and any(p in _sponsorship_text(listing) for p in (
            "does not offer sponsorship", "no sponsorship", "no visa")):
        return False, "no visa sponsorship"

    # Last, so the reason reads "this would be queued, but it is Workday".
    if getattr(cfg, "skip_workday", False) and is_workday(listing.get("url", "")):
        return False, WORKDAY_REASON

    return True, season_note


def is_sticky_reason(reason: str) -> bool:
    """Whether a filtered row was filtered for something matches() cannot
    re-derive from the stored row — the ledger, or Simplify's degrees list,
    which is not persisted — so re-running the filters must leave it alone."""
    reason = reason or ""
    return reason.startswith("already applied") or \
        reason.startswith("graduate-only role (")
