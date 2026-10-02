"""Lookup over published stock-return signals (no API keys, no sign-up).

The catalog is the Chen-Zimmermann Open Source Asset Pricing library (the
"Signal Browser" at openassetpricing.com): about 330 signals from published
papers, each with its definition, the sample the paper tested, the original
t-stat and whether the paper actually showed it predicts returns (Predictor)
or not (Placebo).

Source: SignalDoc.csv in github.com/OpenSourceAP/CrossSection (GPL-2.0). It is
not vendored: downloaded on first use, cached under Donna's data dir and
refreshed monthly; an old copy is used when the download fails.

lookup(): words -> a ranked list; an acronym -> the full entry; nothing -> an
overview of what is in the catalog.
"""

from __future__ import annotations

import csv
import io
import os
import re
import time

import requests

from ._cap_browser import data_root

URL = "https://raw.githubusercontent.com/OpenSourceAP/CrossSection/master/SignalDoc.csv"
BROWSER = "https://www.openassetpricing.com/SignalDoc-Browser.html"
CODE = "https://github.com/OpenSourceAP/CrossSection/tree/master/Signals/pyCode"
MAX_AGE = 30 * 24 * 3600
MAX_BYTES = 5_000_000
MIN_ROWS = 100                      # fewer than this is not the catalog
NEEDED = ("Acronym", "Cat.Signal", "LongDescription", "Detailed Definition")
EVIDENCE = {"1_clear": "clear", "2_likely": "likely", "4_not": "not a predictor",
            "indirect": "indirect only", "9_drop": "dropped"}
_EV_RANK = {"clear": 0, "likely": 1, "indirect only": 2, "not a predictor": 3, "dropped": 4}
_KIND_RANK = {"Predictor": 0, "Placebo": 1, "Drop": 2}
CAVEAT = ("These are US-stock results from the original papers (mostly monthly long-short sorts "
          "across thousands of stocks); many weaken after publication and costs are ignored. "
          "Ideas to backtest, not proof.")


def cache_path() -> str:
    return os.path.join(data_root(), "signals", "SignalDoc.csv")


def _download(timeout: float = 20) -> str:
    r = requests.get(URL, timeout=timeout)
    r.raise_for_status()
    if len(r.content) > MAX_BYTES:
        raise ValueError(f"catalog is {len(r.content):,} bytes; expected under {MAX_BYTES:,}")
    return r.content.decode("utf-8-sig", errors="replace")


def _one_line(s, cap: int = 0) -> str:
    s = " ".join(str(s or "").split())
    return s[: cap - 1] + "…" if cap and len(s) > cap else s


def _num(s) -> float | None:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _year(s) -> str:
    n = _num(s)
    return str(int(n)) if n else ""


def parse(text: str) -> list[dict]:
    """SignalDoc.csv text -> one dict per signal. Raises ValueError when the
    text isn't the catalog (an error page, a renamed header)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    missing = [c for c in NEEDED if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"not the signal catalog (no {', '.join(missing)} column)")
    cites_col = next((c for c in reader.fieldnames if c.startswith("GScholarCites")), "")
    out = []
    for r in reader:
        acr = _one_line(r.get("Acronym"))
        if not acr:
            continue
        cites = _num(r.get(cites_col)) if cites_col else None
        out.append({
            "acronym": acr[:40],
            "kind": _one_line(r.get("Cat.Signal"), 20),
            "evidence": EVIDENCE.get(_one_line(r.get("Predictability in OP")),
                                     _one_line(r.get("Predictability in OP"), 30)),
            "quality": re.sub(r"^\d_", "", _one_line(r.get("Signal Rep Quality"), 30)).replace("_", " "),
            "authors": _one_line(r.get("Authors"), 80),
            "year": _year(r.get("Year")),
            "journal": _one_line(r.get("Journal"), 30),
            "title": _one_line(r.get("LongDescription"), 120),
            "form": _one_line(r.get("Cat.Form"), 30),
            "data": _one_line(r.get("Cat.Data"), 30),
            "theme": _one_line(r.get("Cat.Economic"), 40),
            "start": _year(r.get("SampleStartYear")),
            "end": _year(r.get("SampleEndYear")),
            "summary": _one_line(r.get("Evidence Summary"), 200),
            "test": _one_line(r.get("Test in OP"), 80),
            "sign": _num(r.get("Sign")),
            "ret": _num(r.get("Return")),
            "tstat": _num(r.get("T-Stat")),
            "weight": _one_line(r.get("Stock Weight"), 10),
            "quantile": _num(r.get("LS Quantile")),
            "hold": _num(r.get("Portfolio Period")),
            "filter": _one_line(r.get("Filter"), 80),
            "notes": _one_line(r.get("Notes"), 700),
            "definition": _one_line(r.get("Detailed Definition"), 1500),
            "cites": int(cites) if cites else None,
        })
    if len(out) < MIN_ROWS:
        raise ValueError(f"not the signal catalog (only {len(out)} rows)")
    return out


def load(now: float | None = None) -> tuple[list[dict], str]:
    """(signals, note). Uses the cached copy while it is fresh; otherwise
    downloads, checks and saves a new one. note is '' or why the copy is old."""
    path = cache_path()
    now = time.time() if now is None else now
    cached = None
    try:
        with open(path, encoding="utf-8") as f:
            cached = parse(f.read())
        age = now - os.path.getmtime(path)
    except (OSError, ValueError):
        age = None
    if cached is not None and age is not None and age < MAX_AGE:
        return cached, ""
    try:
        text = _download()
        rows = parse(text)                       # checked before it replaces the cache
    except Exception as e:
        if cached is not None:
            return cached, (f"(Catalog copy is {int(age // 86400)} days old; the refresh failed: "
                            f"{_one_line(e, 120)})")
        raise RuntimeError(f"couldn't download the signal catalog ({_one_line(e, 160)}). "
                           f"Browse it at {BROWSER}") from e
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    return rows, ""


# ------------------------------------------------------------------ search
def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def _score(row: dict, words: list[str]) -> int:
    """How well a signal matches: every word must appear somewhere (else 0)."""
    acr = row["acronym"].lower()
    fields = ((5, " ".join(_words(row["title"]))), (4, " ".join(_words(row["theme"]))),
              (3, " ".join(_words(row["authors"])) + " " + row["year"]),
              (2, " ".join(_words(row["data"]))), (1, " ".join(_words(row["definition"]))))
    total = 10 if "".join(words) == acr else 0      # "short interest" -> ShortInterest
    for w in words:
        best = 6 if w in acr else 0
        for weight, text in fields:
            if weight > best and re.search(rf"\b{re.escape(w)}", text):
                best = weight
        if not best:
            return 0
        total += best
    return total


def _rank_key(row: dict):
    return (_KIND_RANK.get(row["kind"], 3), _EV_RANK.get(row["evidence"], 5),
            -abs(row["tstat"] or 0), row["acronym"].lower())


def search(rows: list[dict], query: str = "", data: str = "",
           include_placebos: bool = False) -> list[dict]:
    """Matching signals, best first (stronger original evidence breaks ties)."""
    words = _words(query)
    if (query or "").strip() and not words:         # "???": nothing to match on
        return []
    want = (data or "").strip().lower()
    hits = []
    for r in rows:
        if not include_placebos and r["kind"] != "Predictor":
            continue
        if want and r["data"].lower() != want:
            continue
        s = _score(r, words) if words else 1
        if s:
            hits.append((-s, _rank_key(r), r))
    hits.sort(key=lambda h: h[:2])
    return [h[2] for h in hits]


# ------------------------------------------------------------------ format
def _paper(r: dict) -> str:
    return f"{r['authors']} {r['year']}".strip() + (f", {r['journal']}" if r["journal"] else "")


def _result(r: dict) -> str:
    bits = []
    if r["ret"] is not None:
        bits.append(f"{r['ret']:.2f}%/mo long-short")
    if r["tstat"] is not None:
        bits.append(f"t={r['tstat']:.2f}")
    return ", ".join(bits)


def fmt_line(r: dict) -> str:
    bits = [f"{r['acronym']}: {r['title']} ({_paper(r)})", f"data: {r['data'] or '?'}"]
    if r["theme"]:
        bits.append(r["theme"])
    if r["start"] and r["end"]:
        bits.append(f"tested {r['start']}-{r['end']}")
    if _result(r):
        bits.append(_result(r))
    bits.append(f"evidence: {r['evidence']}" + ("" if r["kind"] == "Predictor" else f" [{r['kind'].upper()}]"))
    return " | ".join(bits)


def fmt_detail(r: dict) -> str:
    lines = [f"{r['acronym']}: {r['title']}",
             f"Paper: {_paper(r)}" + (f" (about {r['cites']:,} citations)" if r["cites"] else "")]
    kind = {"Predictor": "Predictor (the paper showed it predicts returns)",
            "Placebo": "PLACEBO (the paper did NOT show it predicts returns; don't trade it as an edge)",
            "Drop": "DROPPED from the library"}.get(r["kind"], r["kind"])
    lines.append(f"Kind: {kind}. Evidence in the paper: {r['evidence']}."
                 + (f" Replication quality: {r['quality']}." if r["quality"] else ""))
    lines.append(f"Needs: {r['data'] or '?'} data" + (f" | theme: {r['theme']}" if r["theme"] else "")
                 + (f" | form: {r['form']}" if r["form"] else ""))
    if r["start"] and r["end"]:
        lines.append(f"Tested on: US stocks, {r['start']}-{r['end']}")
    res = _result(r)
    if res:
        how = []
        if r["weight"]:
            how.append({"EW": "equal-weighted", "VW": "value-weighted"}.get(r["weight"], r["weight"]))
        if r["quantile"]:
            how.append(f"top vs bottom {r['quantile'] * 100:.0f}%")
        if r["hold"]:
            how.append(f"rebalanced every {r['hold']:.0f} mo")
        lines.append(f"Original result: {res}" + (f" ({', '.join(how)})" if how else "")
                     + (f". Paper's test: {r['summary']}" if r["summary"] else ""))
    elif r["summary"]:
        lines.append(f"Evidence note: {r['summary']} (no return or t-stat recorded)")
    if r["sign"] is not None:
        lines.append("Direction: " + ("high values -> higher later returns" if r["sign"] > 0
                                      else "high values -> LOWER later returns (short the high end)"))
    if r["filter"]:
        lines.append(f"Stock filter: {r['filter']}")
    lines.append(f"Definition: {r['definition'] or '(none given)'}")
    if r["notes"]:
        lines.append(f"Library notes: {r['notes']}")
    sub = "Predictors" if r["kind"] == "Predictor" else "Placebos"
    lines.append(f"Code: {CODE}/{sub} (usually {r['acronym']}.py; a few signals share a file). "
                 f"Browser: {BROWSER}")
    return "\n".join(lines)


def _overview(rows: list[dict]) -> str:
    def counts(key, only_predictors=True):
        c: dict[str, int] = {}
        for r in rows:
            if only_predictors and r["kind"] != "Predictor":
                continue
            c[r[key] or "?"] = c.get(r[key] or "?", 0) + 1
        return ", ".join(f"{k} {v}" for k, v in sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))
    return "\n".join([
        f"Open Source Asset Pricing signal library (Chen & Zimmermann): {len(rows)} signals from "
        f"published papers ({counts('kind', False)}).",
        f"Predictors by data needed: {counts('data')}. 'Price' and 'Trading' need only prices and "
        "volume (free data); the rest need accounting, analyst or options data.",
        f"Predictor themes: {counts('theme')}.",
        "Search with words (\"momentum\", \"52 week high\", an author), filter with data=\"Price\", "
        "or give an acronym for the full definition.",
        CAVEAT])


def lookup(query: str = "", data: str = "", include_placebos: bool = False, limit: int = 8) -> str:
    """Text for the model: an overview, a ranked list, or one full entry."""
    rows, note = load()
    q = (query or "").strip()
    tail = [note] if note else []
    exact = [r for r in rows if r["acronym"].lower() == q.lower()] if q else []
    if exact:
        return "\n".join([fmt_detail(exact[0]), CAVEAT] + tail)
    if not q and not (data or "").strip():
        return "\n".join([_overview(rows)] + tail)
    try:
        limit = max(1, min(int(limit or 8), 25))
    except (TypeError, ValueError):
        limit = 8
    hits = search(rows, q, data, include_placebos)
    scope = ("predictors and placebos" if include_placebos else "predictors only")
    what = " ".join(x for x in (f'"{q}"' if q else "", f"data={data.strip()}" if (data or "").strip() else "") if x)
    if not hits:
        kinds = sorted({r["data"] for r in rows if r["data"]})
        extra = "" if include_placebos else " Placebos are hidden; pass include_placebos=true to see them."
        return "\n".join([f"No signal matches {what} ({scope}).{extra} data can be: {', '.join(kinds)}. "
                          "Try fewer or different words."] + tail)
    head = (f"{len(hits)} signal{'s match' if len(hits) != 1 else ' matches'} {what} ({scope}), strongest "
            f"match and evidence first" + (f"; showing {limit}" if len(hits) > limit else "") + ":")
    body = [f"{i}. {fmt_line(r)}" for i, r in enumerate(hits[:limit], 1)]
    return "\n".join([head] + body + [f"Give an acronym (e.g. \"{hits[0]['acronym']}\") for the full "
                                      "definition and code.", CAVEAT] + tail)
