"""Deterministic fictional eligibility and estimate tools."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from collections.abc import Mapping

from .contracts import (
    ConsolidationEstimate,
    CreditReport,
    IncomeRecord,
    Loan,
    ProfileDecision,
    Program,
    SettlementEstimate,
)


POLICY_VERSION = "assessment-v1"
ANNUAL_RATE = Decimal("0.16")
CONSOLIDATION_TERM_MONTHS = 48
SETTLEMENT_SAVINGS_MONTHS = 12


def get_credit_report(customer_id: str) -> CreditReport | None:
    """Return a synthetic report fixture or None when the customer is unknown."""
    return fake_credit_reports().get(customer_id)


def get_income(
    customer_id: str,
    records: Mapping[str, IncomeRecord] | None = None,
) -> IncomeRecord:
    """Return the supplied point-in-time income record, including explicit missing."""
    if records is not None and customer_id in records:
        return records[customer_id]
    return IncomeRecord(amount=None, source=None, version=1, verified=False)


def record_self_reported_income(
    amount: Decimal,
    source_event_id: str,
    current: IncomeRecord | None = None,
) -> IncomeRecord:
    if amount <= 0:
        raise ValueError("self-reported income must be positive")
    return IncomeRecord(
        amount=amount,
        source=f"self_reported:{source_event_id}",
        version=(current.version + 1) if current else 1,
        verified=False,
    )


def incomes_conflict(first: IncomeRecord, second: IncomeRecord) -> bool:
    """Flag differing values when both sources apply to the same decision period."""
    return first.amount is not None and second.amount is not None and first.amount != second.amount


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def profile_customer(
    report: CreditReport | None,
    income: IncomeRecord | None,
) -> ProfileDecision:
    """Apply the assessment's ordered policy, preserving missing data as unknown."""
    if report is None or not report.loans:
        return ProfileDecision(
            Program.NEED_INFO,
            "missing_or_empty_report",
            missing_fields=("credit_report",),
            policy_version=POLICY_VERSION,
        )

    if any(loan.dpd is None or loan.dpd < 0 for loan in report.loans):
        return ProfileDecision(
            Program.REVIEW,
            "missing_or_invalid_dpd",
            missing_fields=tuple(
                f"dpd:{loan.loan_id}" for loan in report.loans if loan.dpd is None or loan.dpd < 0
            ),
            report_ref=report.report_ref,
            policy_version=POLICY_VERSION,
        )

    qualifying = tuple(
        loan.loan_id
        for loan in report.loans
        if not loan.secured and loan.dpd is not None and loan.dpd >= 90
    )
    if qualifying:
        return ProfileDecision(
            Program.RESOLUTION,
            "unsecured_loan_at_least_90_dpd",
            eligible_loan_ids=qualifying,
            report_ref=report.report_ref,
            policy_version=POLICY_VERSION,
        )

    if all(loan.dpd == 0 for loan in report.loans):
        if income is None or income.amount is None:
            return ProfileDecision(
                Program.NEED_INFO,
                "income_required_for_current_loans",
                missing_fields=("income",),
                report_ref=report.report_ref,
                policy_version=POLICY_VERSION,
            )
        if income.amount <= 0:
            return ProfileDecision(
                Program.REVIEW,
                "income_must_be_positive",
                missing_fields=("income",),
                report_ref=report.report_ref,
                income_ref=income.source,
                policy_version=POLICY_VERSION,
            )
        total_emi = sum((loan.emi for loan in report.loans), Decimal("0"))
        if total_emi * 2 > income.amount:
            return ProfileDecision(
                Program.CONSOLIDATION,
                "emi_burden_over_50_percent",
                eligible_loan_ids=tuple(loan.loan_id for loan in report.loans),
                report_ref=report.report_ref,
                income_ref=income.source,
                policy_version=POLICY_VERSION,
            )
        return ProfileDecision(
            Program.NO_FIT,
            "emi_burden_at_or_below_50_percent",
            report_ref=report.report_ref,
            income_ref=income.source,
            policy_version=POLICY_VERSION,
        )

    return ProfileDecision(
        Program.NO_FIT,
        "past_due_below_resolution_threshold",
        report_ref=report.report_ref,
        policy_version=POLICY_VERSION,
    )


def settlement_estimate(
    report: CreditReport,
    eligible_loan_ids: tuple[str, ...],
    savings_months: int = SETTLEMENT_SAVINGS_MONTHS,
) -> SettlementEstimate:
    if savings_months <= 0:
        raise ValueError("savings_months must be positive")
    selected = tuple(loan for loan in report.loans if loan.loan_id in eligible_loan_ids)
    if len(set(eligible_loan_ids)) != len(eligible_loan_ids) or len(selected) != len(eligible_loan_ids):
        raise ValueError("eligible loan IDs must be unique and present in the report")
    if any(loan.secured or loan.dpd is None or loan.dpd < 90 for loan in selected):
        raise ValueError("only unsecured loans at 90 or more DPD can be estimated")

    low_total = Decimal("0")
    high_total = Decimal("0")
    for loan in selected:
        low_pct, high_pct = (
            (Decimal("0.40"), Decimal("0.50"))
            if loan.dpd >= 180
            else (Decimal("0.50"), Decimal("0.60"))
        )
        low_total += loan.outstanding * low_pct
        high_total += loan.outstanding * high_pct

    return SettlementEstimate(
        lower_total=_money(low_total),
        upper_total=_money(high_total),
        lower_monthly=_money(low_total / savings_months),
        upper_monthly=_money(high_total / savings_months),
        savings_months=savings_months,
        eligible_loan_ids=tuple(loan.loan_id for loan in selected),
    )


def consolidation_estimate(
    report: CreditReport,
    annual_rate: Decimal = ANNUAL_RATE,
    term_months: int = CONSOLIDATION_TERM_MONTHS,
) -> ConsolidationEstimate:
    if annual_rate < 0 or term_months <= 0:
        raise ValueError("annual_rate must be nonnegative and term_months positive")
    principal = sum((loan.outstanding for loan in report.loans), Decimal("0"))
    monthly_rate = annual_rate / Decimal("12")
    if monthly_rate == 0:
        emi = principal / term_months
    else:
        emi = principal * monthly_rate / (
            Decimal("1") - (Decimal("1") + monthly_rate) ** (-term_months)
        )
    return ConsolidationEstimate(
        principal=_money(principal),
        monthly_emi=_money(emi),
        annual_rate=annual_rate,
        term_months=term_months,
    )


def fake_credit_reports() -> dict[str, CreditReport]:
    """Independent, named synthetic fixtures used by scenarios and CLI seeding."""
    return {
        "rahul": CreditReport("report-rahul-v1", (
            Loan("rahul-u1", "Lender A", "personal_loan", False, Decimal("100000"), Decimal("0"), 200),
            Loan("rahul-u2", "Lender B", "personal_loan", False, Decimal("50000"), Decimal("0"), 200),
            Loan("rahul-c1", "Lender C", "personal_loan", False, Decimal("80000"), Decimal("4500"), 0),
            Loan("rahul-c2", "Lender D", "credit_card", False, Decimal("40000"), Decimal("2500"), 0),
        )),
        "neha": CreditReport("report-neha-v1", (
            Loan("neha-1", "Lender A", "personal_loan", False, Decimal("350000"), Decimal("20000"), 0),
            Loan("neha-2", "Lender B", "personal_loan", False, Decimal("250000"), Decimal("14000"), 0),
        )),
        "sana": CreditReport("report-sana-v1", (
            Loan("sana-1", "Lender A", "personal_loan", False, Decimal("100000"), Decimal("0"), 120),
        )),
        "karan": CreditReport("report-karan-v1", (
            Loan("karan-1", "Card Bank", "credit_card", False, Decimal("90000"), Decimal("16000"), 60),
            Loan("karan-2", "Loan Bank", "personal_loan", False, Decimal("120000"), Decimal("10000"), 0),
        )),
        "vikram": CreditReport("report-vikram-v1", (
            Loan("vikram-1", "Lender A", "personal_loan", False, Decimal("120000"), Decimal("0"), 180),
        )),
        "mixed-ageing": CreditReport("report-mixed-v1", (
            Loan("mixed-179", "Lender A", "personal_loan", False, Decimal("100000"), Decimal("0"), 179),
            Loan("mixed-180", "Lender B", "credit_card", False, Decimal("100000"), Decimal("0"), 180),
            Loan("mixed-secured", "Lender C", "secured_loan", True, Decimal("250000"), Decimal("0"), 240),
        )),
        "conflict": CreditReport("report-conflict-v1", (
            Loan("conflict-1", "Lender A", "personal_loan", False, Decimal("250000"), Decimal("20000"), 0),
            Loan("conflict-2", "Lender B", "personal_loan", False, Decimal("180000"), Decimal("15000"), 0),
        )),
    }
