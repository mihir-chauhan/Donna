"""donna._cap_signals: the published-signal lookup (Open Source Asset Pricing
catalog). No network: the download is faked with a small made-up catalog."""

import csv
import io
import os
import re

import pytest

from donna import _cap_signals as sig
from donna import brain, hotreload
from donna import capabilities as caps
from donna.settings import Settings

HEADER = ["Acronym", "Cat.Signal", "Predictability in OP", "Signal Rep Quality", "Authors", "Year",
          "LongDescription", "Journal", "Cat.Form", "Cat.Data", "Cat.Economic", "SampleStartYear",
          "SampleEndYear", "Acronym2", "Evidence Summary", "Key Table in OP", "Test in OP", "Sign",
          "Return", "T-Stat", "Stock Weight", "LS Quantile", "Quantile Filter", "Portfolio Period",
          "Start Month", "Filter", "Notes", "Detailed Definition", "GScholarCites202509"]


def _row(acr, kind="Predictor", ev="1_clear", authors="Someone", year="2000", title="", data="Accounting",
         theme="other", start="1970", end="1999", ret="", t="", sign="1.0", definition="", notes="",
         cites=""):
    r = dict.fromkeys(HEADER, "")
    r.update({"Acronym": acr, "Cat.Signal": kind, "Predictability in OP": ev, "Signal Rep Quality": "1_good",
              "Authors": authors, "Year": year, "LongDescription": title or acr, "Journal": "JF",
              "Cat.Form": "continuous", "Cat.Data": data, "Cat.Economic": theme, "SampleStartYear": start,
              "SampleEndYear": end, "Evidence Summary": f"t={t} long-short" if t else "", "Sign": sign,
              "Return": ret, "T-Stat": t, "Stock Weight": "EW", "LS Quantile": "0.1",
              "Portfolio Period": "3.0", "Filter": "", "Notes": notes,
              "Detailed Definition": definition or f"definition of {acr}", "GScholarCites202509": cites})
    return r


ROWS = [
    _row("MomA", title="Momentum (12 month)", authors="Alpha and Beta", year="1993", data="Price",
         theme="momentum", start="1964", end="1989", ret="1.31", t="3.74",
         definition="Stock return between months t-12 and t-1", notes="see MomB", cites="17341.0"),
    _row("MomB", title="Momentum (6 month)", authors="Alpha and Beta", year="1993", data="Price",
         theme="momentum", ret="0.84", t="2.44"),
    _row("MomStrong", title="Momentum of residuals", authors="Gamma", year="2011", data="Price",
         theme="momentum", ret="0.93", t="8.22"),
    _row("MomLikely", ev="2_likely", title="Momentum near the high", data="Price", theme="momentum", t="9.0"),
    _row("MomFake", kind="Placebo", ev="4_not", title="Momentum that failed", data="Price",
         theme="momentum", t="0.4"),
    _row("STrev", title="Short term reversal", authors="Alpha", year="1990", data="Price",
         theme="short-term reversal", ret="1.99", t="12.44", sign="-1.0"),
    _row("ShortInterest", ev="2_likely", title="Short Interest", data="Trading", theme="short sale constraints",
         ret="0.35"),
    _row("RecShortInterest", title="Recommendations and Short-Interest", data="Analyst", t="4.09"),
    _row("Accr", title="Accruals", authors="Delta", year="1996", theme="accruals", t="4.71", sign="-1.0",
         definition="Change in current assets minus change in cash, all divided by average total assets"),
    _row("Dropped", kind="Drop", ev="9_drop", title="A dropped momentum thing", data="Price"),
] + [_row(f"Filler{i:03d}", title=f"Filler ratio {i}", theme="valuation") for i in range(110)]


def _csv(rows=ROWS, header=HEADER) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return "﻿" + buf.getvalue()          # the real file starts with a BOM


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("DONNA_DATA_DIR", str(tmp_path / "data"))
    yield


@pytest.fixture
def net(monkeypatch):
    """A fake download: counts calls, returns net.text or raises net.error."""
    class Net:
        calls, text, error = 0, _csv(), None

        def __call__(self, timeout=20):
            self.calls += 1
            if self.error:
                raise self.error
            return self.text
    n = Net()
    monkeypatch.setattr(sig, "_download", n)
    return n


def look(**args):
    return caps.call("me", "lookup_trading_signal", args)


def listed(out: str) -> list[str]:
    """The numbered result lines of a list answer."""
    return [l for l in out.splitlines() if re.match(r"\d+\. ", l)]


# ------------------------------------------------------------ parsing
def test_parse_reads_the_real_header_and_normalises_fields():
    rows = sig.parse(_csv())
    assert len(rows) == len(ROWS)
    m = next(r for r in rows if r["acronym"] == "MomA")
    assert m["kind"] == "Predictor" and m["evidence"] == "clear" and m["quality"] == "good"
    assert (m["start"], m["end"], m["year"]) == ("1964", "1989", "1993")
    assert m["ret"] == 1.31 and m["tstat"] == 3.74 and m["sign"] == 1.0 and m["cites"] == 17341
    blank = next(r for r in rows if r["acronym"] == "ShortInterest")
    assert blank["tstat"] is None and blank["cites"] is None and blank["evidence"] == "likely"


@pytest.mark.parametrize("text", [
    "<html><body>404: Not Found</body></html>",
    "",
    _csv(header=[h for h in HEADER if h != "Detailed Definition"]),     # a renamed column
    _csv(rows=ROWS[:20]),                                              # far too short
])
def test_parse_refuses_what_is_not_the_catalog(text):
    with pytest.raises(ValueError):
        sig.parse(text)


def test_long_and_multiline_cells_are_flattened_and_cut():
    rows = ROWS + [_row("Messy", definition="line one\n\n  line two\t" + "x" * 5000, notes="a\nb")]
    m = next(r for r in sig.parse(_csv(rows)) if r["acronym"] == "Messy")
    assert "\n" not in m["definition"] and m["definition"].startswith("line one line two")
    assert len(m["definition"]) <= 1500 and m["notes"] == "a b"


# ------------------------------------------------------------ download + cache
def test_first_use_downloads_then_the_cache_is_used(net):
    assert "MomA" in look(query="MomA")
    assert net.calls == 1 and os.path.isfile(sig.cache_path())
    assert sig.cache_path().startswith(os.environ["DONNA_DATA_DIR"])
    net.error = RuntimeError("offline")              # fresh cache: the network isn't touched
    assert "MomA" in look(query="MomA") and net.calls == 1


def test_an_old_cache_is_refreshed(net):
    look()
    old = os.path.getmtime(sig.cache_path()) - sig.MAX_AGE - 60
    os.utime(sig.cache_path(), (old, old))
    net.text = _csv(ROWS + [_row("BrandNew", title="A new signal")])
    assert "BrandNew: A new signal" in look(query="BrandNew")
    assert net.calls == 2


def test_an_old_cache_is_kept_and_flagged_when_the_refresh_fails(net):
    look()
    old = os.path.getmtime(sig.cache_path()) - sig.MAX_AGE - 5 * 86400
    os.utime(sig.cache_path(), (old, old))
    net.error = RuntimeError("offline")
    out = look(query="MomA")
    assert out.startswith("MomA: Momentum (12 month)")
    assert "35 days old" in out and "refresh failed" in out and "offline" in out


def test_a_bad_download_never_replaces_a_good_cache(net):
    look()
    good = open(sig.cache_path(), encoding="utf-8").read()
    old = os.path.getmtime(sig.cache_path()) - sig.MAX_AGE - 60
    os.utime(sig.cache_path(), (old, old))
    net.text = "<html>rate limited</html>"
    assert "MomA" in look(query="MomA")
    assert open(sig.cache_path(), encoding="utf-8").read() == good
    assert not [f for f in os.listdir(os.path.dirname(sig.cache_path())) if f.endswith(".tmp")]


def test_no_cache_and_no_network_is_a_plain_error_not_a_guess(net):
    net.error = RuntimeError("offline")
    out = look(query="momentum")
    assert "lookup_trading_signal failed" in out and "couldn't download" in out
    assert sig.BROWSER in out and not os.path.exists(sig.cache_path())


def test_a_corrupt_cache_is_downloaded_again(net):
    os.makedirs(os.path.dirname(sig.cache_path()))
    with open(sig.cache_path(), "w") as f:
        f.write("garbage")
    assert "MomA" in look(query="MomA") and net.calls == 1
    assert len(sig.parse(open(sig.cache_path(), encoding="utf-8").read())) == len(ROWS)


def test_download_refuses_an_oversized_body(monkeypatch):
    class Resp:
        content = b"x" * (sig.MAX_BYTES + 1)

        def raise_for_status(self):
            pass
    monkeypatch.setattr(sig.requests, "get", lambda url, timeout: Resp())
    with pytest.raises(ValueError, match="bytes"):
        sig._download()


# ------------------------------------------------------------ search
def test_words_rank_by_match_then_evidence_and_hide_placebos(net):
    out = look(query="momentum")
    lines = listed(out)
    assert [l.split(": ")[0].split(". ")[1] for l in lines] == ["MomStrong", "MomA", "MomB", "MomLikely"]
    assert "4 signals match \"momentum\" (predictors only)" in out
    assert "MomFake" not in out and "Dropped" not in out
    assert "tested 1964-1989" in lines[1] and "1.31%/mo long-short, t=3.74" in lines[1]
    assert "evidence: likely" in lines[3]
    assert out.rstrip().endswith(sig.CAVEAT)


def test_placebos_show_only_when_asked_and_are_labelled(net):
    out = look(query="momentum", include_placebos=True)
    assert "predictors and placebos" in out
    fake = next(l for l in out.splitlines() if "MomFake" in l)
    assert "evidence: not a predictor [PLACEBO]" in fake
    assert out.index("MomLikely") < out.index("MomFake") < out.index("Dropped")


def test_every_word_must_match_and_a_joined_acronym_wins(net):
    out = look(query="short interest")
    lines = listed(out)
    assert len(lines) == 2 and lines[0].startswith("1. ShortInterest:")
    assert "STrev" not in out                       # "short" alone is not enough
    assert "1 signal matches" in look(query="short term reversal")


def test_author_and_definition_words_are_searched(net):
    assert "1. Accr:" in look(query="delta 1996")
    assert "1. Accr:" in look(query="current assets cash")


def test_data_filter_alone_and_with_words(net):
    out = look(data="price")
    assert "5 signals match data=price" in out and "1. STrev:" in out     # highest t-stat first
    assert "Filler" not in out
    assert "1. ShortInterest:" in look(query="short", data="Trading")
    none = look(query="momentum", data="Options")
    assert none.startswith("No signal matches") and "Accounting" in none and "Price" in none


def test_no_match_says_so_and_mentions_hidden_placebos(net):
    out = look(query="zzzqqq")
    assert out.startswith('No signal matches "zzzqqq"') and "include_placebos=true" in out
    assert "include_placebos=true" not in look(query="zzzqqq", include_placebos=True)
    assert look(query="???").startswith("No signal matches")      # not "everything matches"


def test_limit_is_clamped_and_reported(net):
    out = look(query="filler", limit=3)
    assert "110 signals match" in out and "showing 3" in out
    assert len(listed(out)) == 3
    assert len(listed(look(query="filler", limit=500))) == 25
    assert len(listed(look(query="filler", limit=0))) == 8
    assert len(listed(look(query="filler", limit="lots"))) == 8


# ------------------------------------------------------------ one signal
def test_an_acronym_gives_the_full_entry(net):
    out = look(query="moma")                          # case-insensitive
    assert out.splitlines()[0] == "MomA: Momentum (12 month)"
    assert "Paper: Alpha and Beta 1993, JF (about 17,341 citations)" in out
    assert "Kind: Predictor" in out and "Evidence in the paper: clear" in out
    assert "Needs: Price data" in out and "Tested on: US stocks, 1964-1989" in out
    assert "Original result: 1.31%/mo long-short, t=3.74 (equal-weighted, top vs bottom 10%, " \
           "rebalanced every 3 mo)" in out
    assert "Direction: high values -> higher later returns" in out
    assert "Definition: Stock return between months t-12 and t-1" in out
    assert "Library notes: see MomB" in out
    assert "/Signals/pyCode/Predictors (usually MomA.py" in out and sig.BROWSER in out
    assert out.rstrip().endswith(sig.CAVEAT)


def test_a_placebo_entry_is_found_by_acronym_and_says_it_is_one(net):
    out = look(query="MomFake")
    assert "Kind: PLACEBO (the paper did NOT show it predicts returns" in out
    assert "/Signals/pyCode/Placebos" in out
    assert "LOWER later returns" in look(query="STrev")


def test_no_arguments_gives_an_overview(net):
    out = look()
    assert f"{len(ROWS)} signals from published papers (Predictor 118, Drop 1, Placebo 1)" in out
    assert "Price 5" in out and "Trading 1" in out and "momentum 4" in out
    assert out.rstrip().endswith(sig.CAVEAT)


# ------------------------------------------------------------ wiring
def test_tool_is_registered_read_only_and_hot_reloadable():
    assert "lookup_trading_signal" in {t.name for t in caps.tools("me")}
    assert not caps.needs_approval("lookup_trading_signal", {"query": "momentum"})
    assert any("lookup_trading_signal".startswith(r) for r in brain.READ_ONLY)   # not logged as an action
    gated = [g.lower() for g in Settings().gated_tools]
    assert brain.gate_kind("mcp__donna__lookup_trading_signal", {"query": "buy"}, gated, caps) is None
    front = hotreload.FRONT
    assert front.index("donna._cap_signals") < front.index("donna.capabilities")
