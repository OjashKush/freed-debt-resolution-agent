"""Outbound text checks for the assessment prototype."""

from __future__ import annotations

import re

from .agents import ReplySpec
from .contracts import Channel


PRIVATE_PATTERNS = (
    re.compile(r"\b\d{12,16}\b"),
    re.compile(r"\b(?:salary|income)\s+(?:is|of)\s+₹?\s*[\d,]+", re.I),
)
FORBIDDEN_PROMISES = re.compile(r"\b(guaranteed settlement|we guarantee|will definitely settle)\b", re.I)


def validate_reply(body: str, spec: ReplySpec) -> tuple[bool, tuple[str, ...]]:
    issues: list[str] = []
    if FORBIDDEN_PROMISES.search(body):
        issues.append("promise_language")
    if spec.action in {"plan", "reuse_plan"} and spec.settlement:
        if "credit score" not in body.lower():
            issues.append("settlement_credit_score_disclosure_missing")
        if "lender decides" not in body.lower():
            issues.append("lender_decision_disclosure_missing")
        approved = [int(spec.settlement.lower_total), int(spec.settlement.upper_total),
                    int(spec.settlement.lower_monthly), int(spec.settlement.upper_monthly),
                    spec.settlement.savings_months]
        _check_approved_numbers(body, approved, issues)
    if spec.action in {"plan", "reuse_plan"} and spec.consolidation:
        approved = [int(spec.consolidation.monthly_emi), spec.consolidation.term_months]
        _check_approved_numbers(body, approved, issues)
    if spec.channel in {Channel.SMS, Channel.WHATSAPP}:
        if any(pattern.search(body) for pattern in PRIVATE_PATTERNS):
            issues.append("private_financial_detail_on_limited_channel")
    return not issues, tuple(issues)


def _check_approved_numbers(body: str, approved: list[int], issues: list[str]) -> None:
    actual = [int(value.replace(",", "")) for value in re.findall(r"\d[\d,]*", body)]
    for number in approved:
        if number not in actual:
            issues.append("approved_financial_value_missing")
    if any(number not in approved for number in actual):
        issues.append("unapproved_numeric_value")
