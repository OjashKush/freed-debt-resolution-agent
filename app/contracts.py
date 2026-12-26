"""Typed records shared by the simulator and deterministic decision tools."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class Channel(StrEnum):
    SMS = "sms"
    WHATSAPP = "whatsapp"
    EMAIL = "email"
    WEB_CHAT = "web_chat"


class Program(StrEnum):
    RESOLUTION = "resolution"
    CONSOLIDATION = "consolidation"
    NO_FIT = "no_fit"
    NEED_INFO = "need_info"
    REVIEW = "review"


@dataclass(frozen=True)
class Loan:
    loan_id: str
    lender: str
    loan_type: str
    secured: bool
    outstanding: Decimal
    emi: Decimal
    dpd: int | None


@dataclass(frozen=True)
class CreditReport:
    report_ref: str
    loans: tuple[Loan, ...]
    version: int = 1


@dataclass(frozen=True)
class IncomeRecord:
    amount: Decimal | None
    source: str | None
    version: int = 1
    verified: bool = False


@dataclass(frozen=True)
class ProfileDecision:
    program: Program
    reason_code: str
    eligible_loan_ids: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()
    report_ref: str | None = None
    income_ref: str | None = None
    policy_version: str = "assessment-v1"


@dataclass(frozen=True)
class SettlementEstimate:
    lower_total: Decimal
    upper_total: Decimal
    lower_monthly: Decimal
    upper_monthly: Decimal
    savings_months: int
    eligible_loan_ids: tuple[str, ...]


@dataclass(frozen=True)
class ConsolidationEstimate:
    principal: Decimal
    monthly_emi: Decimal
    annual_rate: Decimal
    term_months: int


@dataclass(frozen=True)
class Plan:
    plan_id: str
    program: Program
    tool_result_id: str
    report_ref: str
    policy_version: str = "assessment-v1"


@dataclass(frozen=True)
class HumanCase:
    case_id: str
    customer_id: str | None
    priority: str
    reason: str
    summary: str
    source_event_id: str
    owner: str = "counsellor_queue"
    prior_plan_id: str | None = None


@dataclass(frozen=True)
class InboundEvent:
    event_id: str
    channel: Channel
    sender: str
    body: str
    timestamp: str
    subject: str | None = None
