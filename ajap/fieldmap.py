"""Deterministic field mapping: form fields -> profile values.

The extension extracts a description of every form control and posts it here;
this module decides what to type or select, and the extension applies it. All
the judgment lives in Python so it can be unit-tested without a browser, and
the content script stays a dumb pair of hands.

Design rules that matter:
  * `autocomplete` wins over label text. It's a spec'd machine-readable hint;
    labels are prose and lie ("Name" might be first, full, or preferred name).
  * A choice field is only filled when an option matches *exactly* after
    normalization. A near-miss on a dropdown is how you end up applying from
    the wrong University campus, so we hand ambiguity to the model instead.
    `closest_match=True` relaxes this to a scored best guess for the `autofill`
    engine, which never submits — every approximate pick is flagged and has to
    clear human review, so the near-miss is caught by eye instead of by rule.
  * Anything not confidently mapped is reported as unfilled, with its label,
    options and required flag, so the agent knows precisely what's left.
"""
from __future__ import annotations


import difflib
import re

# --- profile-derived values ------------------------------------------------


def derived_profile(profile: dict) -> dict:
    """Profile plus the split-name and convenience keys forms ask for."""
    out = dict(profile or {})
    full = (out.get("full_name") or "").strip()
    if full and "first_name" not in out:
        parts = full.split()
        out["first_name"] = parts[0]
        out["last_name"] = " ".join(parts[1:]) if len(parts) > 1 else ""
    # "Location" is asked for as one string far more often than as separate
    # city and state boxes, and nothing in the profile answered it.
    if not out.get("location"):
        city, state = out.get("city", "").strip(), out.get("state", "").strip()
        if city and state:
            out["location"] = f"{city}, {state}"
        elif city or state:
            out["location"] = city or state
    # Standing answers a profile set up before they were asked for may lack.
    # Your own answer (or a saved Q&A answer for the question) always wins.
    for key, value in PROFILE_DEFAULTS.items():
        if not str(out.get(key) or "").strip():
            out[key] = value
    # A "country code" box used to be answered with the country; it still is
    # when the profile has no dialing code of its own.
    if not str(out.get("phone_country_code") or "").strip() and out.get("country"):
        out["phone_country_code"] = out["country"]
    return out


# The same defaults setup offers a new profile (gui/screens/setup.py), for the
# screening questions nearly every Workday form requires, plus the phone kind:
# the number AJAP gives is the one you carry.
PROFILE_DEFAULTS = {"how_did_you_hear": "LinkedIn", "previously_employed": "No",
                    "phone_type": "Mobile"}
# The ones that are statements about you: when the default is what gets
# used, the answer is flagged for your review and never counts as confident.
FLAGGED_DEFAULTS = ("how_did_you_hear", "previously_employed")


# --- field -> profile key --------------------------------------------------

# autocomplete token -> profile key. Highest-confidence signal available.
AUTOCOMPLETE_MAP = {
    "given-name": "first_name",
    "additional-name": None,
    "family-name": "last_name",
    "name": "full_name",
    "email": "email",
    "tel": "phone",
    "tel-national": "phone",
    "street-address": "address",
    "address-line1": "address",
    "address-level2": "city",
    "address-level1": "state",
    "postal-code": "zip",
    "country": "country",
    "country-name": "country",
    "organization": None,
    "url": "website",
}

# (profile key, [label patterns]) in priority order. Patterns are matched
# against the label, name, id and placeholder, lowercased.
LABEL_RULES = [
    ("first_name", [r"\bfirst[\s_-]*name\b", r"\bgiven[\s_-]*name\b", r"\bfname\b"]),
    ("last_name", [r"\blast[\s_-]*name\b", r"\bfamily[\s_-]*name\b", r"\bsurname\b",
                   r"\blname\b"]),
    ("full_name", [r"\bfull[\s_-]*name\b", r"^name$", r"\byour name\b",
                   r"\blegal name\b"]),
    ("email", [r"\be-?mail\b"]),
    # Before "phone": Workday asks for the kind of phone and its country code
    # beside the number, and the number is the right answer to neither.
    ("phone_type", [r"\bphone (?:device )?type\b", r"\btype of phone\b",
                    r"\bphone kind\b"]),
    ("phone_country_code", [r"\bcountry (?:phone |dialing |calling )?code\b",
                            r"\bphone (?:country )?code\b", r"\bdial(?:ing)? code\b"]),
    # Blank unless the profile has one: the number itself is not an extension.
    ("phone_extension", [r"\b(?:phone|telephone) ext(?:ension|n)?\b",
                         r"^ext(?:ension|n)?\b"]),
    ("phone", [r"\bphone\b", r"\bmobile\b", r"\btelephone\b", r"\bcell\b"]),
    ("linkedin", [r"\blinked-?in\b"]),
    ("github", [r"\bgit-?hub\b"]),
    ("website", [r"\bwebsite\b", r"\bportfolio\b", r"\bpersonal site\b",
                 r"\bblog\b"]),
    ("school", [r"\bschool\b", r"\buniversity\b", r"\bcollege\b",
                r"\binstitution\b", r"\balma mater\b"]),
    ("degree", [r"\bdegree\b", r"\bqualification\b"]),
    ("major", [r"\bmajor\b", r"\bfield of study\b", r"\bdiscipline\b",
               r"\bconcentration\b"]),
    ("gpa", [r"\bgpa\b", r"\bgrade point\b"]),
    ("grad_date", [r"\bgraduat\w*\b", r"\bexpected (grad|completion)\b",
                   r"\bend date\b"]),
    # Before the place rules: "Are you legally authorized to work ... in the
    # country for which you are applying?" is not asking for your country.
    ("work_authorization", [r"\bauthoriz\w*\b.*\bwork\b", r"\bwork\b.*\bauthoriz\w*\b",
                            r"\blegally (authorized|entitled)\b"]),
    ("needs_sponsorship", [r"\bsponsor\w*\b", r"\bvisa\b.*\bsupport\b"]),
    # Before the plain location rule: "preferred location" is a question about
    # where you want to work, not where you are, and answering it with your home
    # address is a different (wrong) answer.
    ("location_preference", [r"\b(?:preferred|desired|target)\b[^.]*\blocation",
                             r"\blocation preference\b",
                             r"\bwhere would you like to work\b"]),
    ("location", [r"\bcurrent location\b", r"\byour location\b", r"\blocation\b",
                  r"\bcity\s*[,/]\s*state\b", r"\bwhere are you (?:based|located)\b"]),
    ("city", [r"\bcity\b", r"\btown\b"]),
    ("state", [r"\bstate\b", r"\bprovince\b", r"\bregion\b"]),
    ("zip", [r"\bzip\b", r"\bpostal\b", r"\bpost code\b"]),
    ("country", [r"\bcountry\b"]),
    ("address", [r"\baddress\b", r"\bstreet\b"]),
    ("gender", [r"\bgender\b"]),
    ("race", [r"\brace\b", r"\bethnic\w*\b"]),
    ("veteran_status", [r"\bveteran\b", r"\bprotected veteran\b"]),
    ("disability_status", [r"\bdisabilit\w*\b"]),
]

# Fields we must never fill deterministically even if a rule matches: the
# answer is a judgment call, or getting it wrong is expensive.
NEVER_AUTOFILL = {"salary", "compensation", "why", "cover letter", "essay",
                  "describe", "tell us", "referral", "referred"}

# Matched on word boundaries, not as bare substrings. "referred" inside
# "preferred name" is not a referral question, and testing with `in` meant every
# field labelled "Preferred ..." was silently excluded from autofill.
_NEVER_AUTOFILL_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(p) for p in sorted(NEVER_AUTOFILL)) + r")\b")

# The two NEVER_AUTOFILL words that stop being judgment calls once the profile
# says whether you were referred (see SCREENING_RULES).
_REFERRAL_WORDS = {"referral", "referred"}


# --- screening questions -----------------------------------------------------
#
# The yes/no questions nearly every application asks, answered from the
# profile's "preferences" section. They are matched before LABEL_RULES — "Are
# you able to work onsite at our New York location?" is about the arrangement,
# not your location — and each rule is narrow on purpose: "Have you ever worked
# with Python?" is not a question about former employment.

_NOT_ELIGIBILITY = r"^(?!.*\b(?:sponsor\w*|visa|authoriz\w*|legally|citizen\w*)\b)"

SCREENING_RULES = [
    ("how_did_you_hear", [
        r"\bhow did you (?:hear|learn|find out|find|come across|discover)\b",
        r"\bwhere did you (?:hear|find|learn|see)\b",
        r"\b(?:candidate|lead|application|job) source\b"]),
    ("referred", [
        r"\b(?:were|was|are|have) you (?:been )?referred\b",
        r"\breferred by (?:a|an|any|one of|someone)\b",
        r"\bdid you (?:receive|get|have) a referral\b",
        r"\bemployee referral\b"]),
    # The *name* of whoever referred you: blank unless you were referred.
    ("referrer", [
        r"\bwho referred\b", r"\breferr(?:er|ing employee)\b",
        r"\breferral(?: s)? (?:name|e ?mail|full name)\b",
        r"\bname of (?:the |your )?(?:referr\w+|person|employee)\b.*\breferr",
        r"\breferred by\b"]),
    ("previously_employed", [
        r"\b(?:previously|formerly|ever)\b (?:been )?(?:employed|worked) "
        r"(?:by|for|at) (?!a |an |any )",
        r"\b(?:current or former|former or current|former|past) "
        r"(?:employee|intern|contractor)s?\b",
        r"\bworked (?:here|for us) before\b",
        r"\bprior employment (?:with|at)\b"]),
    ("relatives_at_company", [
        r"\brelatives?\b",
        r"\bfamily members?\b.*\b(?:work|works|employed)\b",
        r"\b(?:related to|relationship with)\b.*\b(?:employee|anyone|director)",
        r"\bclose personal relationship\b"]),
    ("non_compete", [
        r"\bnon ?compete\b", r"\bnon ?solicit\w*\b", r"\brestrictive covenants?\b",
        r"\b(?:agreement|contract|obligation)s?\b.*\b(?:prevent|prohibit|restrict)\w*\b"]),
    ("over_18", [
        r"\b(?:18|eighteen)\b.*\b(?:years?|yrs|older|age)\b",
        r"\bage of (?:18|eighteen|majority)\b", r"\bat least (?:18|eighteen)\b",
        r"\blegal (?:working )?age\b"]),
    ("start_date", [
        r"\b(?:earliest|desired|preferred|expected|available|possible|"
        r"internship|co op|intended)\b.*\bstart(?:ing)? date\b",
        r"\bwhen (?:can|could|would|are) you (?:be )?(?:able to |available to )?"
        r"(?:start|begin)\b",
        r"\bavailab\w+ to (?:start|begin)\b", r"\bstart availability\b"]),
    ("willing_to_relocate", [
        r"^(?!.*\b(?:assistance|package|reimburse\w*|stipend|bonus)\b).*\brelocat\w*\b"]),
    ("work_arrangement", [
        r"\bwork (?:arrangement|model|setting)\b",
        _NOT_ELIGIBILITY + r"(?=.*\b(?:on ?site|in office|office|in person|"
        r"hybrid|remote(?:ly)?)\b)(?=.*\b(?:willing|able|comfortable|open to|"
        r"available|commit|agree|okay)\b)"]),
    ("pronouns", [r"\bpronouns?\b"]),
]
_SCREENING_RE = [(key, [re.compile(p) for p in patterns])
                 for key, patterns in SCREENING_RULES]

# Answered "No" from the profile by default — and flagged for review when the
# resume suggests the answer might be yes (see company_mentioned).
SCREENING_NO_KEYS = ("previously_employed", "relatives_at_company", "referred",
                     "non_compete")

# "How did you hear about us?" when LinkedIn is not an option: the nearest
# honest description of finding a posting online.
HEAR_FALLBACKS = ("Job posting", "Job board", "Online job board",
                  "Online job posting", "Job Board / Website", "Company website",
                  "Corporate website", "Company career site", "Career site")

# Social profiles the profile may not have. Blank beats invented: a model once
# put a GitHub URL in a Twitter field.
_SOCIAL_RE = re.compile(
    r"\b(twitter|instagram|facebook|clipcast|snapchat|mastodon|bluesky|youtube|"
    r"threads|reddit|discord|telegram|dribbble|behance)\b")
_X_LABEL_RE = re.compile(r"^x(?: (?:formerly twitter|handle|profile|url|username|"
                         r"account|link))*$")


def social_network(field: dict) -> str | None:
    """The social network a field asks for ("twitter" for X), or None."""
    label = _norm(field.get("label"))
    if _X_LABEL_RE.match(label):
        return "twitter"
    found = _SOCIAL_RE.search(_haystack(field))
    return found.group(1) if found else None


# Words in a company name that say what kind of company it is, not which one:
# "Kestrel Capital Partners" is "Kestrel" on a resume.
_COMPANY_FILLER = {
    "inc", "incorporated", "llc", "llp", "lp", "ltd", "limited", "corp",
    "corporation", "co", "company", "plc", "gmbh", "ag", "sa", "the", "and",
    "group", "holdings", "partners", "capital", "management", "technologies",
    "technology", "tech", "labs", "systems", "solutions", "global", "services",
    "international", "investments", "financial", "securities", "advisors",
    "software", "consulting", "ventures", "industries", "enterprises", "us",
    "usa", "america", "americas", "north"}

# A lone first word this common is no evidence of the company on its own.
_COMMON_WORDS = {"general", "american", "united", "first", "national", "new",
                 "global", "data", "digital", "smart", "open", "bright", "blue",
                 "red", "green", "two", "one", "next", "true", "prime", "apex"}


def company_mentioned(resume_text: str, company: str) -> str:
    """The form of `company` the resume mentions ("Kestrel" for "Kestrel Capital
    Partners"), or "" when it does not.

    Whole words only, after dropping corporate filler. A multi-word core must
    appear as a phrase unless its first word is distinctive enough on its own.
    """
    words = _norm(resume_text).split()
    if not words or not company:
        return ""
    name = _norm(company).split()
    core = [w for w in name if w not in _COMPANY_FILLER] or name
    if _is_subsequence(core, words):
        return " ".join(core)
    first = core[0]
    if len(core) > 1 and len(first) >= 4 and first not in _COMMON_WORDS \
            and first in words:
        return first
    return ""


# --- consent checkboxes -----------------------------------------------------
#
# The "I agree to the terms" box that every application ends with, and that
# blocks submission until it is ticked. Safe to tick here only because this
# engine never submits: you see the agreed box on the form before you send it,
# and every one is listed in review by its own wording.
#
# The hard part is not recognising agreement — it is refusing everything else
# wearing the same control. Two kinds must never be ticked automatically:
# marketing opt-ins (agreeing to be emailed is not agreeing to apply) and
# assertions of fact about you (veteran status, work authorisation, age), where
# a tick is a claim AJAP has no standing to make.

CONSENT_PATTERNS = [
    r"\bi (?:have )?(?:read|reviewed)\b.*\b(?:and|&)\b.*\b(?:agree|accept|understand)\b",
    r"\bi agree\b", r"\bi accept\b", r"\bi consent\b", r"\bi acknowledge\b",
    r"\bi certify\b", r"\bi confirm\b", r"\bi declare\b",
    r"\bagree to the\b.*\b(?:terms|conditions|policy)\b",
    r"\bterms (?:of|and)\b.*\b(?:service|use|conditions)\b",
    r"\bprivacy (?:policy|notice|statement)\b",
    r"\bcode of conduct\b",
    r"\b(?:true|accurate) and complete\b",
    r"\bto the best of my knowledge\b",
    r"\bunderstand and agree\b",
    r"\bdata (?:processing|protection|retention)\b",
    r"\bgdpr\b", r"\bccpa\b",
]

# Checked against the same text; any hit disqualifies the box entirely.
NEVER_CHECK_PATTERNS = [
    # Marketing and mailing lists.
    r"\bsubscribe\b", r"\bnewsletter\b", r"\bmarketing\b", r"\bpromotional\b",
    r"\bjob alerts?\b", r"\btalent (?:community|network|pool)\b",
    r"\bfuture (?:roles|opportunities|openings)\b",
    r"\bcontact me about\b", r"\bkeep me (?:posted|informed|updated)\b",
    r"\bsend me\b", r"\bsign me up\b",
    # Assertions of fact about the applicant.
    r"\bveteran\b", r"\bdisabilit", r"\bsponsor", r"\bvisa\b", r"\bcitizen",
    r"\bauthoriz\w*\b.*\bwork\b", r"\bwork\b.*\bauthoriz",
    r"\b(?:18|16|21) years\b", r"\bage of\b", r"\bfelony\b", r"\bconvict",
    r"\bnon-?compete\b", r"\brelocat", r"\bwilling to\b", r"\bable to\b",
    r"\bdo you\b", r"\bhave you (?:ever|previously)\b",
    r"\bpreviously (?:worked|employed|applied)\b",
    r"\bcurrently employed\b", r"\bdrug (?:test|screen)",
    # Explicit refusals to answer: a real choice, and not ours to make.
    r"\bdo not wish\b", r"\bdecline to\b", r"\bprefer not to\b",
    r"\bchoose not to\b",
]

# Questions whose answer is always no, whatever the checkbox mode says.
#
# SMS consent is the one that matters: it is not an agreement to apply, ticking
# it is irreversible in practice (the messages start), and unlike a marketing
# email it reaches a phone. So it is not merely "don't tick" — where the form
# asks as a Yes/No it is actively answered No, because leaving it blank on a
# required question parks the whole application.
ALWAYS_NO_PATTERNS = [
    r"\btext messages?\b", r"\bsms\b", r"\btexts?\b(?!\s*(?:box|area|field))",
    r"\btext me\b", r"\bmessage me\b", r"\bautodial", r"\bshort ?code\b",
    r"\bmessage (?:and|&) data rates\b",
]

# A lone optional box that only reveals more boxes when ticked.
_OPTIONAL_TOGGLE_RE = re.compile(r"\bi have an? (?:preferred|different|other) name\b")

_CONSENT_RE = [re.compile(p, re.I) for p in CONSENT_PATTERNS]
_NEVER_CHECK_RE = [re.compile(p, re.I) for p in NEVER_CHECK_PATTERNS]
_ALWAYS_NO_RE = [re.compile(p, re.I) for p in ALWAYS_NO_PATTERNS]


def field_text(field: dict) -> str:
    """Everything the field says about itself, including its option labels."""
    text = _haystack(field)
    for option in field.get("options") or []:
        text += " " + _norm(option.get("text") or option.get("value") or "")
    return text


def is_always_no(field: dict) -> bool:
    """Whether this question should be answered no regardless of anything else."""
    return any(rx.search(field_text(field)) for rx in _ALWAYS_NO_RE)


def is_lone_checkbox(field: dict) -> bool:
    """A single yes/no box, as opposed to a pick-many group.

    A group of several boxes under one name is a "tick all that apply" question
    — race categories, how you heard about us, which locations suit you. Ticking
    every option there does not answer the question faster, it answers it
    incoherently, so groups are excluded from automatic ticking in every mode.
    """
    return ((field.get("type") or "").lower() == "checkbox"
            and len(field.get("options") or []) <= 1)


def should_check(field: dict, mode: str = "consent") -> bool:
    """Whether to tick this box automatically.

    "all"     — every standalone checkbox, whatever it says.
    "consent" — acknowledgements only (see is_consent_checkbox).
    "off"     — none; every checkbox is left for you.

    "all" is the operator's call and it is not a safe default: a box reading
    "I certify that I am a protected veteran" gets ticked the same as one
    reading "I accept the terms". Nothing is submitted without a human, and
    every tick is listed in review, which is what makes it recoverable — but it
    is recoverable by *noticing*, not by the rules here.
    """
    if mode == "off" or not is_lone_checkbox(field):
        return False
    # Outranks "all": leaving an SMS box unticked IS the answer no.
    if is_always_no(field):
        return False
    if mode == "all":
        return True
    return is_consent_checkbox(field)


def is_consent_checkbox(field: dict) -> bool:
    """Whether this is an acknowledgement box that may be ticked unattended.

    Requires a lone checkbox: a group of several is a "tick everything that
    applies" question, which is a judgment call about how to present yourself
    rather than a single yes-or-no acknowledgement.
    """
    ftype = (field.get("type") or "").lower()
    if ftype != "checkbox":
        return False
    if len(field.get("options") or []) > 1:
        return False
    text = _haystack(field)
    # The option's own text is often where the agreement wording lives, with the
    # group label saying only "Acknowledgement".
    for option in field.get("options") or []:
        text += " " + _norm(option.get("text") or option.get("value") or "")
    if not text.strip():
        return False
    if any(rx.search(text) for rx in _NEVER_CHECK_RE):
        return False
    return any(rx.search(text) for rx in _CONSENT_RE)


def _haystack(field: dict) -> str:
    parts = [field.get("label"), field.get("name"), field.get("id"),
             field.get("placeholder"), field.get("aria_label")]
    text = " ".join(p for p in parts if p).lower()
    # `_` is a word character, so \bfirst\b never matches inside
    # "candidate_first_name" — the exact shape real ATS field names take.
    return re.sub(r"[_\-.]+", " ", text)


def profile_key_for(field: dict, known_keys=None) -> str | None:
    """Which profile key (if any) this field wants.

    `known_keys` are the keys actually present in the profile. They are matched
    by name as a last resort, after the spec'd hint and the hand-written rules
    have both failed. That is what lets a key added to profile.json — a
    `preferred_name`, a `hispanic_or_latino` — start answering its own question
    without a rule being written for it here first.
    """
    text = _haystack(field)
    judgment = {m.group(0) for m in _NEVER_AUTOFILL_RE.finditer(text)}
    if judgment - _REFERRAL_WORDS:
        return None
    for key, patterns in _SCREENING_RE:
        if any(rx.search(text) for rx in patterns):
            return key
    if judgment:
        return None

    auto = (field.get("autocomplete") or "").strip().lower()
    for token in auto.split():
        if token in AUTOCOMPLETE_MAP:
            key = AUTOCOMPLETE_MAP[token]
            if key:
                return key

    for key, patterns in LABEL_RULES:
        for pattern in patterns:
            if re.search(pattern, text):
                return key

    # A label that says nothing but "Name" means the full name, and anchored
    # rules cannot see that once the field's name and id ("_systemfield_name"
    # on Ashby) are part of the text.
    if _norm(field.get("label")) in ("name", "full name"):
        return "full_name"

    return key_by_name(text, known_keys)


def key_by_name(text: str, known_keys=None) -> str | None:
    """Match a field's wording against the profile's own key names.

    `hispanic_or_latino` becomes the words "hispanic or latino", which appear
    verbatim inside "Are you Hispanic or Latino?". Whole-word containment again,
    and again only when exactly one key qualifies — several keys matching means
    the question is asking about something more specific than any of them.

    Single-word keys are ignored: "state", "race" and "phone" are too common as
    ordinary English to identify a field on their own, and the hand-written
    rules above already cover them with proper context.
    """
    if not known_keys or not text:
        return None
    words = _norm(text).split()
    hits = []
    for key in known_keys:
        parts = _norm(key.replace("_", " ")).split()
        if len(parts) < 2:
            continue
        if _is_subsequence(parts, words):
            hits.append((len(parts), key))
    if not hits:
        return None
    hits.sort(reverse=True)
    # A longer key match is strictly more specific, so a tie only matters
    # between keys of the same length.
    if len(hits) > 1 and hits[0][0] == hits[1][0]:
        return None
    return hits[0][1]


# --- option matching -------------------------------------------------------


def _norm(text: str) -> str:
    """Fold case, punctuation and spacing so 'U.S.A' == 'usa'."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


# A phone country picker lists "United States +1": the country is the answer,
# the calling code is decoration.
_DIAL_CODE = re.compile(r"\s*\(?\+\d{1,4}\)?\s*$")

YES_NO = {
    "yes": {"yes", "y", "true", "1", "i am", "i do", "authorized"},
    "no": {"no", "n", "false", "0", "i am not", "i do not", "not authorized"},
}


def match_option(value: str, options: list, priority: list = None,
                 allow_unique_substring: bool = False):
    """Pick the option whose text equals `value`, or None when unsure.

    `priority` is an ordered list of preferred exact option texts (the school
    campus list). Deliberately strict: substring matching is what selects
    "State University - Eastfield" for "State University".

    `allow_unique_substring` relaxes that to "exactly one option contains this
    text" — safe only because it refuses the moment two options qualify. It is
    enabled for the agent's own fill_field calls, where a short search term like
    "University" is the natural thing to send and the agent sees and can correct the
    result; it stays off for the unattended autofill pass.
    """
    if not options:
        return None
    by_norm, by_compact = {}, {}
    for opt in options:
        text = opt.get("text") or opt.get("value") or ""
        by_norm.setdefault(_norm(text), opt)
        # "U.S.A." and "USA" are the same answer; spacing is not a distinction
        # any form intends to draw.
        by_compact.setdefault(_norm(text).replace(" ", ""), opt)
    # Registered after every full text, so an option that really is spelled
    # "United States" still wins over one that only is once its code is gone.
    for opt in options:
        bare = _DIAL_CODE.sub("", opt.get("text") or opt.get("value") or "")
        by_norm.setdefault(_norm(bare), opt)

    def lookup(candidate):
        norm = _norm(candidate)
        return by_norm.get(norm) or by_compact.get(norm.replace(" ", ""))

    for preferred in (priority or []):
        hit = lookup(preferred)
        if hit is not None:
            return hit

    target = _norm(value)
    if not target:
        return None
    hit = lookup(value)
    if hit is not None:
        return hit

    # Yes/no questions are phrased a dozen ways; treat them as a closed set.
    for canonical, synonyms in YES_NO.items():
        if target == canonical:
            for norm_text, opt in by_norm.items():
                if norm_text in synonyms or norm_text.startswith(canonical + " "):
                    return opt

    if allow_unique_substring:
        hits = [opt for norm_text, opt in by_norm.items() if target in norm_text]
        if len(hits) == 1:
            return hits[0]
    return None


# Closest-match thresholds. A candidate has to be both good on its own and
# clearly better than the runner-up, because the dangerous case is not a bad
# match — it is two plausible ones, where "State University" sits between
# "State University" and "State University - Eastfield" and picking wrong
# means applying from the wrong campus.
CLOSEST_MIN_SCORE = 0.82
CLOSEST_MIN_MARGIN = 0.08


def contained_option(value: str, options: list):
    """The one option that is a less specific way of saying the same answer.

    Character similarity is the wrong tool for the case that actually comes up:
    "Southeast Asian" against an EEO list offering only "Asian" scores about
    0.53, nowhere near the closest-match bar, yet it is obviously the intended
    answer. Whole-word containment catches it for the right reason — the option
    is literally part of what you said.

    Only that direction. An option *contained in* your answer generalises it,
    which is what a fixed-category dropdown asks you to do. An option that
    *contains* your answer does the opposite: it adds a qualifier you never
    said, and "State University" becoming "State University Online" is a
    different institution, not a rounder version of the same one.

    Unique, too: several matching options means the form is drawing a
    distinction this function cannot see. Word boundaries throughout, so "Asian"
    cannot match "Caucasian".
    """
    target = _norm(value)
    if not target:
        return None
    target_words = target.split()
    hits = [opt for opt in options
            if _is_subsequence(
                _norm(opt.get("text") or opt.get("value") or "").split(),
                target_words)]
    return hits[0] if len(hits) == 1 else None


def _is_subsequence(needle: list, haystack: list) -> bool:
    """Whether `needle` appears as a run of whole words inside `haystack`."""
    if not needle or len(needle) > len(haystack):
        return False
    for start in range(len(haystack) - len(needle) + 1):
        if haystack[start:start + len(needle)] == needle:
            return True
    return False


def closest_option(value: str, options: list, priority: list = None,
                   min_score: float = CLOSEST_MIN_SCORE,
                   min_margin: float = CLOSEST_MIN_MARGIN):
    """Best approximate option, or None when the choice isn't clear-cut.

    Only reached after `match_option` has failed to find an exact match. Returns
    (option, score) so the caller can mark the fill as approximate — every
    option chosen this way has to be reviewed by a human before submitting,
    which is the only reason relaxing the exact rule is safe at all.

    Refuses on a near-tie by design: two candidates within `min_margin` of each
    other means the form is drawing a distinction this function cannot see.
    """
    if not options:
        return None
    target = _norm(value)
    if not target:
        return None

    scored = []
    for opt in options:
        text = opt.get("text") or opt.get("value") or ""
        norm = _norm(text)
        if not norm:
            continue
        ratio = difflib.SequenceMatcher(None, target, norm).ratio()
        # A whole-word prefix is a stronger signal than raw character overlap:
        # "Bachelor of Science" against "Bachelor of Science in CS" scores
        # poorly on ratio alone but is obviously the same answer.
        if norm.startswith(target + " ") or target.startswith(norm + " "):
            ratio = max(ratio, 0.9)
        scored.append((ratio, opt))
    if not scored:
        return None

    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best = scored[0]
    if best_score < min_score:
        return None
    if len(scored) > 1 and best_score - scored[1][0] < min_margin:
        return None  # too close to call — hand it back rather than guess
    return best, best_score


# --- value normalization ----------------------------------------------------

# A profile value and an option can mean the same thing in different words:
# "USA" vs "United States", "B.S." vs "Bachelor's Degree", "May 2028" vs "2028".
# Exact matching is still the rule — these just supply the other spellings to
# try, so the strictness costs correct answers rather than protecting them.
VALUE_ALIASES = {
    "country": {
        "usa": ["United States", "United States of America", "USA", "U.S.",
                "US", "United States (USA)"],
        "us": ["United States", "United States of America", "USA"],
        "united states": ["United States of America", "USA", "US",
                          "United States (USA)"],
        "united states of america": ["United States", "USA", "US"],
    },
    "phone_type": {"mobile": ["Mobile", "Cell", "Cell Phone", "Mobile Phone",
                              "Personal Mobile"]},
    "veteran_status": {"no": ["I am not a veteran", "I am not a protected veteran",
                              "Not a veteran", "Not a Protected Veteran"]},
    "degree": {
        "b s": ["Bachelor's Degree", "Bachelors Degree", "Bachelor's", "Bachelors",
                "Bachelor of Science", "BS", "B.S.", "Bachelor of Science (BS)",
                "Undergraduate"],
        "bs": ["Bachelor's Degree", "Bachelor's", "Bachelor of Science",
               "Bachelor of Science (BS)"],
        "ba": ["Bachelor's Degree", "Bachelor's", "Bachelor of Arts"],
        "m s": ["Master's Degree", "Master's", "Master of Science"],
    },
    "work_authorization": {"yes": ["Yes", "Authorized", "I am authorized"]},
    # Ranked most-specific-first. A form that actually offers a Southeast Asian
    # category should get it; the large majority only carry the EEOC's
    # aggregate categories, and those should land on "Asian" deliberately
    # rather than arriving there through a fuzzy near-miss that gets flagged
    # for review on every single application.
    "race": {
        "southeast asian": ["Southeast Asian", "Asian",
                            "Asian (Not Hispanic or Latino)",
                            "Asian or Pacific Islander"],
        "asian": ["Asian", "Asian (Not Hispanic or Latino)",
                  "Asian or Pacific Islander"],
    },
}


US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana",
    "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}


def _place_spellings(value: str) -> list:
    """A "City, ST" location the way location pickers spell it: Greenhouse's
    offers "Springfield, Illinois, United States" and nothing shorter."""
    match = re.fullmatch(r"\s*([^,]+?)\s*,\s*([A-Za-z]{2})\s*", value or "")
    state = match and US_STATES.get(match.group(2).upper())
    if not state:
        return []
    city, code = match.group(1), match.group(2).upper()
    return [f"{city}, {state}", f"{city}, {state}, United States",
            f"{city}, {state}, USA", f"{city}, {code}, USA",
            f"{city}, {code}, United States"]


def expand_value(key: str, value: str) -> list:
    """Other spellings of `value` worth trying against a field's options."""
    candidates = [value]
    aliases = list(VALUE_ALIASES.get(key, {}).get(_norm(value), []))
    if key == "location":
        aliases += _place_spellings(value)
    if key == "state" and US_STATES.get((value or "").strip().upper()):
        # "IN" on the profile, "Indiana" in the list.
        aliases.append(US_STATES[value.strip().upper()])
    if key == "how_did_you_hear":
        aliases += HEAR_FALLBACKS
    for alias in aliases:
        if alias not in candidates:
            candidates.append(alias)
    if key == "grad_date":
        # "May 2028" has to match a bare-year option.
        year = re.search(r"(19|20)\d{2}", value or "")
        if year and year.group(0) not in candidates:
            candidates.append(year.group(0))
    return candidates


_RANGE_RE = re.compile(r"(\d(?:\.\d+)?)\s*(?:-|–|to)\s*(\d(?:\.\d+)?)")


def match_numeric_range(value: str, options: list):
    """Pick the band a number falls in — GPA is nearly always offered as ranges."""
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    best = None
    for opt in options:
        text = opt.get("text") or opt.get("value") or ""
        found = _RANGE_RE.search(text)
        if found:
            low, high = float(found.group(1)), float(found.group(2))
            if low <= number <= high:
                # Prefer the tightest band that contains the value.
                if best is None or (high - low) < best[0]:
                    best = (high - low, opt)
            continue
        above = re.search(r"(?:above|over|at least|\u2265|>=)\s*(\d(?:\.\d+)?)", text, re.I)
        if above and number >= float(above.group(1)) and best is None:
            best = (99.0, opt)
    return best[1] if best else None


# --- planning --------------------------------------------------------------

def hear_option(value: str, options: list):
    """The "how did you hear about us" option: your answer (LinkedIn), the one
    option naming it ("Social media - LinkedIn"), else a job-board/posting-like
    option. None when nothing fits."""
    for candidate in (value,) + HEAR_FALLBACKS:
        option = match_option(candidate, options, allow_unique_substring=True)
        if option is not None:
            return option
    return None


def _screening_value(key: str, value: str, field: dict, values: dict):
    """What a screening key actually answers on this field: the profile value,
    "Yes" for a yes/no arrangement question, BLANK, or None (left for review)."""
    if key == "referrer":
        referred = _norm(values.get("referred"))
        return BLANK if referred in ("", "no") else None
    if key == "work_arrangement" and field.get("options"):
        # "Onsite, hybrid or remote" says yes to any one arrangement, but is
        # not itself one of a list of arrangements to pick from.
        return "Yes" if match_option("Yes", field["options"]) else None
    return value


def _iso_date(value: str) -> str | None:
    """A date typed as prose ("May 20, 2027"), as a date input wants it."""
    import datetime
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%B %Y",
                "%b %Y", "%m/%Y", "%Y-%m"):
        try:
            return datetime.datetime.strptime(value.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


# A field left empty on purpose (see social_network). Distinct from "" (the
# profile simply has no answer), which goes on to Q&A memory and the model.
BLANK = object()

TEXTUAL = {"text", "email", "tel", "url", "search", "textarea", "number"}
CHOICE = {"select", "radio", "checkbox"}


def is_typeahead(field: dict) -> bool:
    """A search-as-you-type widget with no <option> elements of its own.

    These are the ones that quietly break: typing into the box leaves the text
    visible but selects nothing, so the form submits an empty school. They have
    to be typed into, then chosen from the popup that appears.
    """
    if field.get("is_typeahead"):
        return True
    if (field.get("type") or "").lower() == "combobox":
        return True
    return bool(field.get("role") == "combobox" and not field.get("options"))


# Every file input on a Greenhouse form carries the same chrome — "Attach,
# Dropbox, Google Drive, or enter manually" — so "attach" says nothing about
# WHICH document is wanted. Matching on it put the resume in the Cover Letter
# field on every Greenhouse application.
_UPLOAD_CHROME = re.compile(
    r"attach|dropbox|google\s*drive|enter\s*manually|upload|choose\s*file|"
    r"drag\s*and\s*drop|browse|or|,|\*|required|optional|\(|\)", re.I)
_IS_RESUME = re.compile(r"r[eé]sum|\bcv\b|curriculum\s*vitae", re.I)
_NOT_RESUME = re.compile(
    r"cover\s*letter|transcript|portfolio|writing\s*sample|other\s*document|"
    r"photo|headshot|certificat|reference\s*letter|"
    # Ashby's "Autofill from resume" drop zone: the site reads the file and
    # rewrites the form, racing the values AJAP is putting in.
    r"auto-?fill", re.I)


def wants_resume(field: dict, resume_path: str) -> bool:
    """Whether this file input is the one the resume belongs in.

    Deliberately conservative: attaching the resume to the wrong slot is worse
    than leaving a slot empty, because the employer sees a cover-letter field
    containing a resume and the agent has no way to notice it did that.
    """
    if not resume_path:
        return False
    haystack = _haystack(field)
    if _NOT_RESUME.search(haystack):
        return False
    if _IS_RESUME.search(haystack):
        return True
    # Nothing but generic upload chrome: a lone unlabelled file input is the
    # resume on the overwhelming majority of forms.
    return not _UPLOAD_CHROME.sub("", haystack).strip()


def plan(fields: list, profile: dict, school_priority: list = None,
         resume_path: str = None, closest_match: bool = False,
         checkbox_mode: str = "consent", screening_note: str = "") -> dict:
    """Turn extracted fields into fill actions plus a list of what's left.

    Returns {"actions": [...], "unfilled": [...]} where an action is
    {"idx", "kind": "text"|"option"|"file", "value"|"option_value", "key"}.

    `closest_match` lets a choice field fall back to `closest_option` when no
    exact match exists. Those actions carry "approx": True and a score, and the
    caller is expected to surface them for review — see the module docstring.

    `checkbox_mode` is "all", "consent" or "off" — see `should_check`.

    `screening_note` ("resume mentions Acme") flags the SCREENING_NO_KEYS
    answers — former employee, relatives, referral, non-compete — when they
    come out "No": still answered from the profile, but read before sending.

    A leftover with "leave_blank" is empty on purpose (a social profile you do
    not have, a referrer when you were not referred): the engine must not ask
    the model to fill it.
    """
    values = derived_profile(profile)
    # Standing answers the profile itself does not hold (PROFILE_DEFAULTS):
    # used, but shown to you first — "No, never worked here" is yours to say.
    defaulted = {k for k in FLAGGED_DEFAULTS
                 if not str((profile or {}).get(k) or "").strip()}
    actions, unfilled = [], []

    for field in fields:
        idx = field.get("idx")
        ftype = (field.get("type") or field.get("tag") or "").lower()

        if ftype == "file":
            if wants_resume(field, resume_path):
                actions.append({"idx": idx, "kind": "file", "key": "resume",
                                "value": resume_path})
            else:
                unfilled.append(_leftover(field, "no matching document"))
            continue

        # An SMS question offered as Yes/No has to be answered, not skipped:
        # leaving a required one blank parks the application over a box you
        # never wanted ticked anyway.
        if is_always_no(field) and (field.get("options") or []):
            option = match_option("no", field.get("options") or [])
            if option is not None:
                actions.append({"idx": idx, "kind": "option", "key": "sms_opt_out",
                                "option_value": option.get("value"),
                                "option_text": option.get("text")})
                continue

        if should_check(field, checkbox_mode):
            option = (field.get("options") or [{}])[0]
            actions.append({
                "idx": idx, "kind": "check", "key": "consent",
                "option_value": option.get("value"),
                "option_text": option.get("text"),
                # Carried through the report so review can list, word for word,
                # what was ticked on your behalf.
                "consent_label": (field.get("label")
                                  or option.get("text") or "")[:200],
                # Distinguishes "this reads like an agreement" from "we ticked
                # it because the mode says tick everything", so review can put
                # the unrecognised ones first.
                "recognised": is_consent_checkbox(field),
            })
            continue

        if is_lone_checkbox(field) and not field.get("required") and (
                is_always_no(field) or _OPTIONAL_TOGGLE_RE.search(field_text(field))):
            # Unticked is the answer: an SMS opt-in nobody asked for, or
            # Workday's "I have a preferred name" (which only opens more
            # boxes). Not a question for review either.
            unfilled.append(_leftover(field, "left unticked on purpose",
                                      leave_blank=True))
            continue

        if field.get("multi"):
            # "Tick everything that applies" is a judgment call about how to
            # present the applicant, not a lookup — and it must be decided
            # before the profile-key step, which would otherwise discard the
            # group as simply unmatched.
            unfilled.append(_leftover(
                field, "multi-select — choose every option that is honestly true"))
            continue

        network = social_network(field)
        if network and not (values.get(network) or "").strip():
            unfilled.append(_leftover(field, f"no {network} in your profile",
                                      leave_blank=True))
            continue

        key = network or profile_key_for(field, known_keys=values.keys())
        if not key:
            unfilled.append(_leftover(field, "no confident profile match"))
            continue
        value = _screening_value(key, (values.get(key) or "").strip(), field,
                                 values)
        if value is BLANK:
            unfilled.append(_leftover(field, "you were not referred",
                                      leave_blank=True))
            continue
        if value is None:
            unfilled.append(_leftover(field, f"{key} needs your answer"))
            continue
        if not value:
            unfilled.append(_leftover(field, f"profile has no {key}",
                                      leave_blank=key in ("pronouns",
                                                          "phone_extension")))
            continue
        flag = {}
        if screening_note and key in SCREENING_NO_KEYS and _norm(value) == "no":
            flag = {"flagged": True, "note": screening_note}
        elif key in defaulted:
            flag = {"flagged": True,
                    "note": "a usual answer, not one from your profile — check it"}

        if is_typeahead(field):
            # Options don't exist until something is typed, so the decision has
            # to happen in the browser — hand over the value plus the ranked
            # preferences and let it come back to /match with what appeared.
            alternatives = expand_value(key, value)
            if key == "phone_country_code" and values.get("country"):
                # "+1" is ambiguous in a list of "Canada (+1)" and "United
                # States of America (+1)"; your country is not.
                alternatives += [c for c in expand_value("country", values["country"])
                                 if c not in alternatives]
            actions.append({"idx": idx, "kind": "combobox", "key": key,
                            "value": value,
                            "alternatives": alternatives[1:],
                            "priority": (school_priority if key == "school"
                                         else alternatives), **flag})
            continue

        if ftype in CHOICE or field.get("options"):
            priority = school_priority if key == "school" else None
            options = field.get("options") or []
            option = None
            if key == "how_did_you_hear":
                option = hear_option(value, options)
            for candidate in ([] if option else expand_value(key, value)):
                option = match_option(candidate, options, priority)
                if option is not None:
                    break
            if option is None and key == "gpa":
                option = match_numeric_range(value, options)
            score = None
            # Tried before the fuzzy pass: "the option is a word in my answer"
            # is a stronger and more explainable signal than a similarity score,
            # and it refuses ambiguity outright rather than by threshold.
            via = None
            if option is None:
                option = contained_option(value, options)
                if option is not None:
                    via = "contained"
            if option is None and closest_match:
                guess = closest_option(value, options, priority)
                if guess is not None:
                    option, score = guess
                    via = "closest"
            if option is None:
                why = (f"no option close enough to {key}={value!r}"
                       if closest_match
                       else f"no exact option matched {key}={value!r}")
                unfilled.append(_leftover(field, why))
            else:
                action = {"idx": idx, "kind": "option", "key": key,
                          "option_value": option.get("value"),
                          "option_text": option.get("text"), **flag}
                if via:
                    # Both are inferences rather than exact answers, so both go
                    # to review — but named differently, because "your answer
                    # contains this option" and "this option looks similar" are
                    # very different amounts of evidence.
                    action["approx"] = True
                    action["via"] = via
                    if score is not None:
                        action["score"] = round(score, 3)
                actions.append(action)
        elif ftype in TEXTUAL or ftype == "":
            actions.append({"idx": idx, "kind": "text", "key": key,
                            "value": value, **flag})
        elif ftype == "date" and _iso_date(value):
            actions.append({"idx": idx, "kind": "text", "key": key,
                            "value": _iso_date(value)})
        else:
            unfilled.append(_leftover(field, f"unsupported control type {ftype!r}"))

    return {"actions": actions, "unfilled": unfilled}


def _leftover(field: dict, why: str, leave_blank: bool = False) -> dict:
    """Compact description of a field the agent still has to deal with."""
    out = {
        "label": field.get("label") or field.get("name") or field.get("id") or "?",
        "type": field.get("type") or field.get("tag"),
        "required": bool(field.get("required")),
        "why": why,
    }
    if leave_blank:
        out["leave_blank"] = True
    # The page's own numbering, so a later pass can fill it without a lookup.
    if field.get("idx") is not None:
        out["index"] = field["idx"]
    options = field.get("options") or []
    if options:
        texts = [o.get("text") or o.get("value") for o in options][:12]
        out["options"] = texts
        if len(options) > 12:
            out["options_truncated"] = len(options)
    return out


def summarize(report: dict) -> str:
    """Short text block for the agent: what got filled, what's left."""
    filled = report.get("filled") or []
    unfilled = report.get("unfilled") or []
    lines = [f"An autofill pass already completed {len(filled)} field(s): "
             + ", ".join(sorted({f.get('key', '?') for f in filled})) + "."
             if filled else "An autofill pass filled nothing."]
    # A dropdown whose popup never closed may have text showing but nothing
    # actually selected — the agent has to re-check those on screen.
    shaky = [f for f in filled if f.get("kind") == "combobox"
             and f.get("committed") is False]
    if shaky:
        lines.append("These dropdowns may not have committed — verify each one "
                     "is really selected: "
                     + ", ".join(f.get("label") or f.get("key") for f in shaky))
    if unfilled:
        lines.append(f"{len(unfilled)} field(s) still need you:")
        for item in unfilled:
            star = " (REQUIRED)" if item.get("required") else ""
            opts = ""
            if item.get("options"):
                opts = " options: " + " | ".join(str(o) for o in item["options"])
            lines.append(f"  - {item['label']}{star} [{item.get('type')}]"
                         f" — {item.get('why')}.{opts}")
    lines.append("Verify the filled values on screen before submitting; the "
                 "autofill pass can be wrong.")
    return "\n".join(lines)
