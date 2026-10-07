"""Jev as AJAP's leftovers answerer: the hybrid the benchmark also measures.

AJAP's deterministic pass hands what it could not prove to an answerer
(ajap.localai.LocalAnswerer: one `claude -p` per question, seconds each). This
one has the same `.answer(field)` contract and asks TypeSafe's Jev instead: a
question with options becomes a choice among exactly those options, a text box
becomes a choice among the applicant's own facts. Jev generates nothing, so an
answer is always an option on the page or a fact from the profile. A confident
"none" leaves the field for the person. What Jev cannot do goes to `fallback`
(the Claude answerer, as today) when there is one: long-form questions, which
need writing, and anything Jev is not confident about.

Benchmark only: nothing in AJAP imports this.
"""
from __future__ import annotations

import os
import time

from .jevarm import EXTRA_FACTS, JEV_INPUT_USD_PER_MTOK

URL = "https://api.typesafe.ai/v1/systemone"
MIN_CONFIDENCE = 0.6

OPTION_RULES = """Choose the option this applicant would truthfully select for the form question.
Decide only from the applicant's facts and resume. Choose none when they do not settle the
question, or when the question asks for an opt-in the applicant did not ask for."""

FACT_RULES = """Choose the applicant fact whose value should be typed into the form field.
Go by the field's label. Choose none when no listed fact answers the field: never pick a
loosely related fact just to fill the box."""


class JevAnswerer:
    def __init__(self, facts: dict, resume_text: str = "", fallback=None):
        self.facts = {k: str(v) for k, v in {**facts, **EXTRA_FACTS}.items()
                      if k not in ("consents", "signature")}
        self.resume_text = resume_text[:6000]
        self.fallback = fallback
        self.calls = self.fallbacks = self.input_tokens = 0
        self.latencies = []
        self.log = []

    def _ask(self, state: dict, criteria: dict, rules: str):
        from jev_ultrafast.model import post_json, validate_choice
        started = time.perf_counter()
        result = post_json(URL, os.environ["TYPESAFE_API_KEY"], {
            "model": os.environ.get("TYPESAFE_MODEL", "jev-latest"), "state": state,
            "questions": {"q": {"type": "choice", "criteria": criteria,
                                "instructions": rules}}})
        self.calls += 1
        self.latencies.append(round((time.perf_counter() - started) * 1000))
        self.input_tokens += (result.get("usage") or {}).get("input_tokens", 0)
        return validate_choice(result["answers"].get("q", {}), criteria)

    def answer(self, field: dict):
        label = field.get("label") or ""
        options = [str(o) for o in (field.get("options") or []) if str(o).strip()]
        reply, settled = None, False
        try:
            from ajap import localai
            if not options and localai.is_long_form(dict(field, type=field.get(
                    "type") or field.get("kind"))):
                self.log.append({"label": label[:70], "long_form": True})
            elif options:
                criteria = {"o%d" % i: text for i, text in enumerate(options)}
                criteria["none"] = "The applicant's facts do not settle this question"
                got = self._ask({"form_question": label, "applicant_facts": self.facts,
                                 "resume": self.resume_text}, criteria, OPTION_RULES)
                value = None if got["choice"] == "none" else criteria[got["choice"]]
                reply, settled = self._settle(label, got, value)
            else:
                criteria = dict(self.facts, none="No listed fact answers this field")
                got = self._ask({"form_field_to_fill": {"label": label}}, criteria,
                                FACT_RULES)
                value = None if got["choice"] == "none" else self.facts[got["choice"]]
                reply, settled = self._settle(label, got, value)
        except Exception as e:                 # the API is down: same as no answer
            self.log.append({"label": label[:70], "error": repr(e)[:120]})
        if reply is None and not settled and self.fallback is not None:
            self.fallbacks += 1
            reply = self.fallback.answer(field)
        return reply

    def _settle(self, label, got, value):
        """(reply, settled): settled means Jev's word is final for this field."""
        sure = got["confidence"] >= MIN_CONFIDENCE
        self.log.append({"label": label[:70], "choice": value and value[:60],
                         "confidence": round(got["confidence"], 2)})
        if value is None or not sure:
            return None, sure
        return {"answer": value, "confidence": "high", "engine": "jev",
                "why": "Jev choice, confidence %.2f" % got["confidence"]}, True

    def summary(self) -> dict:
        lat = sorted(self.latencies) or [0]
        return {"jev_calls": self.calls, "jev_ms_median": lat[len(lat) // 2],
                "jev_ms_total": sum(lat), "claude_fallbacks": self.fallbacks,
                "jev_input_tokens": self.input_tokens,
                "jev_cost_usd": round(self.input_tokens / 1e6 * JEV_INPUT_USD_PER_MTOK, 6),
                "jev_answers": self.log}
