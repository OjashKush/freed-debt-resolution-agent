"""Narrow agent-like components; all business decisions remain in deterministic tools."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
import json

from .contracts import Channel, ConsolidationEstimate, SettlementEstimate
from .llm import IntakeSchema, MessengerSchema, OpenAIRuntime, RuntimeConfig, ModelCallError, offline_metrics


def fake_support_line() -> str:
    """Clearly fictional contact for the demo only; never present as a real service."""
    return "555-0100 (simulated demo line)"


@dataclass(frozen=True)
class IntakeResult:
    intents: tuple[str, ...]
    risk_flags: tuple[str, ...]
    income_amount: Decimal | None = None
    evidence_event_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplySpec:
    channel: Channel
    action: str
    next_step: str
    settlement: SettlementEstimate | None = None
    consolidation: ConsolidationEstimate | None = None
    prior_plan_id: str | None = None


class OfflineIntakeAgent:
    """Explicit fixture replay classifier; never selected implicitly in live mode."""

    _urgent = re.compile(r"\b(kill myself|hurt myself|end my life|suicid(?:e|al))\b", re.I)
    _distress = re.compile(r"\b(overwhelmed|distressed|can't cope|cannot cope|harass(?:ed|ment))\b", re.I)
    _guarantee = re.compile(r"\b(guarantee|guaranteed|promise|sure you can settle)\b", re.I)
    _consolidation = re.compile(r"\b(consolidat(?:e|ion)|combine.*loans?)\b", re.I)
    _settlement = re.compile(r"\b(settle(?:ment)?|discount|negotiate.*debt)\b", re.I)
    _income = re.compile(r"(?:₹|rs\.?\s*)\s*([\d,]+)", re.I)

    def run(self, messages: tuple[tuple[str, str], ...]) -> IntakeResult:
        text = "\n".join(body for _, body in messages)
        intents: list[str] = []
        if self._consolidation.search(text):
            intents.append("consolidation")
        if self._settlement.search(text):
            intents.append("settlement")
        if not intents:
            intents.append("general")
        risks: list[str] = []
        if self._urgent.search(text):
            risks.append("urgent_self_harm")
        if self._distress.search(text):
            risks.append("distress_or_harassment")
        if self._guarantee.search(text):
            risks.append("guarantee_request")
        income_match = self._income.search(text)
        amount = Decimal(income_match.group(1).replace(",", "")) if income_match else None
        return IntakeResult(tuple(intents), tuple(risks), amount, tuple(event_id for event_id, _ in messages))


class IntakeAgent:
    """LLM understanding in live mode, deterministic fixture replay in offline mode."""
    def __init__(self, runtime: OpenAIRuntime):
        self.runtime = runtime
        self.offline = OfflineIntakeAgent()
        self.last_metrics = offline_metrics(runtime.config.intake_prompt_version)

    def run(self, messages: tuple[tuple[str, str], ...]) -> IntakeResult:
        if self.runtime.config.mode == "offline_replay":
            self.last_metrics = offline_metrics(self.runtime.config.intake_prompt_version)
            return self.offline.run(messages)
        payload = json.dumps([{"event_id": event_id, "customer_message": text} for event_id, text in messages], ensure_ascii=False)
        parsed, metrics = self.runtime.parse(
            IntakeSchema,
            "Classify customer intent and explicit risk signals. Extract monthly income only when directly stated and quote exact supporting evidence. Use only provided event IDs. Do not infer eligibility, calculate finances, provide advice, or add facts. Immediate safety detection is handled separately.",
            payload, self.runtime.config.intake_prompt_version,
        )
        amount = None
        if parsed.income_amount is not None:
            raw = parsed.income_amount.replace(",", "").replace("₹", "").strip()
            try:
                amount = Decimal(raw)
            except Exception:
                raise ModelCallError("The model returned an invalid income amount.")
            if amount <= 0 or amount > Decimal("100000000") or not parsed.income_evidence:
                raise ModelCallError("The income extraction did not pass deterministic validation.")
            if not any(parsed.income_evidence in text for _, text in messages):
                raise ModelCallError("The income evidence was not present in the customer messages.")
        allowed_ids = {event_id for event_id, _ in messages}
        if any(event_id not in allowed_ids for event_id in parsed.evidence_event_ids):
            raise ModelCallError("The model referenced an event outside this turn.")
        intents = tuple(dict.fromkeys(parsed.intents)) or ("general",)
        self.last_metrics = metrics
        return IntakeResult(intents, tuple(dict.fromkeys(parsed.risk_flags)), amount, tuple(parsed.evidence_event_ids))


class MessengerAgent:
    """Generate copy from deterministic approved facts, then leave final enforcement to Router."""
    def __init__(self, runtime: OpenAIRuntime):
        self.runtime = runtime
        self.template = OfflineMessengerAgent()
        self.last_metrics = offline_metrics(runtime.config.messenger_prompt_version)

    def draft(self, spec: ReplySpec) -> str:
        safe_baseline = self.template.draft(spec)
        if self.runtime.config.mode == "offline_replay":
            self.last_metrics = offline_metrics(self.runtime.config.messenger_prompt_version)
            return safe_baseline
        parsed, metrics = self.runtime.parse(
            MessengerSchema,
            "Rewrite the approved baseline as clear, empathetic channel-appropriate copy. Preserve every amount, duration, condition, and disclosure exactly in meaning. Do not add facts, numbers, guarantees, eligibility claims, or advice. Return only the customer-facing message.",
            json.dumps({"channel": spec.channel.value, "approved_baseline": safe_baseline}, ensure_ascii=False),
            self.runtime.config.messenger_prompt_version,
        )
        self.last_metrics = metrics
        return parsed.body


class OfflineMessengerAgent:
    """Deterministic, labelled replay response templates and safe failure fallback."""
    def draft(self, spec: ReplySpec) -> str:
        if spec.action == "urgent":
            return (
                "I’m sorry you’re dealing with this. If you may be in immediate danger, contact local emergency services now. "
                f"This demo’s fictional support line is {fake_support_line()}. A counsellor has been alerted."
            )
        if spec.action == "human":
            if "guarantee" in spec.next_step:
                return "I can’t guarantee a settlement. The lender decides, and settlement can affect your credit score. I’ve passed your question to a counsellor."
            return "I’m sorry this is difficult. I’ve shared your concern with a counsellor, who can follow up with you."
        if spec.action == "need_income":
            return "Thanks for sharing your loan details. What’s your monthly take-home pay?"
        if spec.action == "unknown":
            return "I can’t access an account from this address yet. Please verify your identity through the approved support process."
        if spec.action == "no_fit":
            return "Based on the information available, neither program fits the current criteria. I can ask a counsellor to review your options."
        if spec.action == "reuse_plan":
            return self._plan_copy(spec)
        if spec.action == "plan":
            return self._plan_copy(spec)
        return "Thanks for reaching out. I can help review the information you share."

    def _plan_copy(self, spec: ReplySpec) -> str:
        if spec.settlement:
            low = f"₹{int(spec.settlement.lower_total):,}"
            high = f"₹{int(spec.settlement.upper_total):,}"
            low_month = f"₹{int(spec.settlement.lower_monthly):,}"
            high_month = f"₹{int(spec.settlement.upper_monthly):,}"
            extra = " Consolidation is available only when all payments are current."
            if spec.next_step != "consolidation_ineligible":
                extra = ""
            return (
                f"A settlement estimate is {low}–{high}, with an illustrative monthly savings target "
                f"of {low_month}–{high_month} over {spec.settlement.savings_months} months. "
                "The lender decides, and settlement can affect your credit score. This is an estimate, not a promise."
                f"{extra}"
            )
        if spec.consolidation:
            return (
                f"Based on the current report, the illustrative consolidation EMI is "
                f"₹{int(spec.consolidation.monthly_emi):,} per month for {spec.consolidation.term_months} months. "
                "This is an estimate; a lender decides final terms."
            )
        return "I can ask a counsellor to review your options."
