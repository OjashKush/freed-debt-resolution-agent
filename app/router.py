"""Deterministic turn orchestration over the simulator's persistent SQLite store."""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal

from .agents import IntakeAgent, MessengerAgent, OfflineMessengerAgent, ReplySpec
from .contracts import Channel, ConsolidationEstimate, InboundEvent, IncomeRecord, Program, SettlementEstimate
from .guardrails import validate_reply
from .llm import ModelCallError, OpenAIRuntime, RuntimeConfig
from .simulator import Simulator
from .tools import (
    consolidation_estimate,
    get_credit_report,
    incomes_conflict,
    profile_customer,
    record_self_reported_income,
    settlement_estimate,
)


class Router:
    _urgent = re.compile(r"\b(kill myself|hurt myself|end my life|suicid(?:e|al))\b", re.I)

    def __init__(self, simulator: Simulator, runtime_config: RuntimeConfig | None = None) -> None:
        self.simulator = simulator
        self.runtime = OpenAIRuntime(runtime_config or RuntimeConfig.from_env())
        self.intake = IntakeAgent(self.runtime)
        self.messenger = MessengerAgent(self.runtime)
        self.offline_messenger = OfflineMessengerAgent()
        self._locks: defaultdict[str, threading.RLock] = defaultdict(threading.RLock)

    def process_turn(self, events: tuple[InboundEvent, ...]) -> dict[str, object]:
        if not events:
            raise ValueError("a turn must contain at least one event")
        identity = self.simulator.connection.execute(
            "SELECT customer_id FROM identities WHERE channel = ? AND sender = ?",
            (events[0].channel.value, events[0].sender),
        ).fetchone()
        lock_key = identity["customer_id"] if identity else f"unknown:{events[0].channel.value}:{events[0].sender}"
        with self._locks[lock_key]:
            return self._process_turn_serialized(events)

    def process_events(self, events: tuple[InboundEvent, ...]) -> list[dict[str, object]]:
        return [self.process_turn(group) for group in group_turns(events)]

    def _process_turn_serialized(self, events: tuple[InboundEvent, ...]) -> dict[str, object]:
        if not events:
            raise ValueError("a turn must contain at least one event")
        accepted: list[InboundEvent] = []
        customer_id: str | None = None
        for event in events:
            result = self.simulator.receive(event)
            if result["duplicate"]:
                continue
            accepted.append(event)
            customer_id = result["customer_id"]  # type: ignore[assignment]
        if not accepted:
            return {"status": "duplicate", "actions": ["duplicate_ignored"]}

        channels = {event.channel for event in accepted}
        if len(channels) != 1:
            raise ValueError("one turn must use one channel")
        channel = accepted[-1].channel
        message_pairs = tuple((event.event_id, event.body) for event in accepted)
        # Urgent safety language is detected locally before any model call or business tool.
        if any(self._urgent.search(body) for _, body in message_pairs):
            self._trace(accepted[-1].event_id, "safety_detector", json.dumps({"matched": True, "mode": "immediate_rule_based"}))
            return self._handoff(
                accepted[-1], customer_id, channel, "urgent", "urgent_safety", "top",
                "Immediate safety concern; provide support and contact the customer promptly.",
                ("urgent_self_harm",),
            )
        try:
            intake = self.intake.run(message_pairs)
        except ModelCallError as exc:
            self._trace(accepted[-1].event_id, "intake_error", json.dumps({"safe_handoff": True, "error_type": type(exc).__name__,
                                                                             "llm": self.runtime.last_failure}))
            return self._handoff(accepted[-1], customer_id, channel, "human", "intake_unavailable", "high",
                                 "Message understanding failed after bounded retries; no financial action was taken.", (),
                                 action_sequence=["intake_error", "human_case", "messenger"])
        self._trace(accepted[-1].event_id, "intake", json.dumps({"intents": intake.intents, "risk_flags": intake.risk_flags}))
        self._trace(accepted[-1].event_id, "llm_usage", json.dumps({"agent": "intake", **self.intake.last_metrics}))

        # Safety signals preempt an existing owner, batching, credit tools, and plans.
        if "urgent_self_harm" in intake.risk_flags:
            return self._handoff(
                accepted[-1], customer_id, channel, "urgent", "urgent_safety", "top",
                "Immediate safety concern; provide support and contact the customer promptly.",
                intake.risk_flags,
            )

        if customer_id is None:
            return self._reply(accepted[-1], None, ReplySpec(channel, "unknown", "identity verification"), ["identity_check", "messenger"])

        owner = self.simulator.connection.execute(
            "SELECT owner FROM customers WHERE customer_id = ?", (customer_id,)
        ).fetchone()
        if owner and owner["owner"] == "human":
            with self.simulator.connection:
                self.simulator.connection.execute(
                    "UPDATE cases SET summary = summary || ? WHERE customer_id = ? AND status = 'open'",
                    (f"\nAdditional message: {accepted[-1].body}", customer_id),
                )
            self._trace(accepted[-1].event_id, "append_human_case", customer_id)
            return {"status": "human_owned", "actions": ["intake", "append_human_case"], "reply": None}

        if "distress_or_harassment" in intake.risk_flags or "guarantee_request" in intake.risk_flags:
            reason = "guarantee_request" if "guarantee_request" in intake.risk_flags else "distress_or_harassment"
            next_step = "guarantee request; counsellor may explain options but cannot promise an outcome" if reason == "guarantee_request" else "counsellor follow-up"
            return self._handoff(
                accepted[-1], customer_id, channel, "human", reason, "high",
                "Customer needs counsellor review. No program quote was generated.", intake.risk_flags,
                next_step,
            )

        current_income = self._read_income(customer_id)
        if intake.income_amount is not None:
            reported = record_self_reported_income(intake.income_amount, accepted[-1].event_id, current_income)
            if current_income and current_income.amount is not None and incomes_conflict(current_income, reported):
                conflict_report = get_credit_report(customer_id)
                conflict_decision = profile_customer(conflict_report, current_income)
                self._trace(accepted[-1].event_id, "profiler", json.dumps({
                    "outcome": "review", "reason_code": "conflicting_income",
                    "baseline_reason": conflict_decision.reason_code,
                    "report_ref": conflict_report.report_ref if conflict_report else None,
                }))
                return self._handoff(
                    accepted[-1], customer_id, channel, "human", "conflicting_income", "high",
                    f"Income sources conflict: {current_income.amount} from {current_income.source}; "
                    f"customer reports {reported.amount} from {reported.source}.", intake.risk_flags,
                    action_sequence=["intake", "profiler", "human_case", "messenger"],
                )
            self._save_income(customer_id, reported)
            current_income = reported

        report = get_credit_report(customer_id)
        if report is None:
            return self._handoff(
                accepted[-1], customer_id, channel, "human", "missing_report_fixture", "normal",
                "No synthetic report fixture is available for this customer.", intake.risk_flags,
            )

        decision = profile_customer(report, current_income)
        self._trace(accepted[-1].event_id, "profiler", json.dumps(asdict(decision), default=str))
        if decision.program == Program.NEED_INFO:
            reply = self._reply(accepted[-1], customer_id, ReplySpec(channel, "need_income", "request income"), ["intake", "profiler", "messenger"])
            return {**reply, "decision": decision.reason_code}
        if decision.program in {Program.REVIEW}:
            return self._handoff(accepted[-1], customer_id, channel, "human", decision.reason_code, "high", "Profile data needs review.", intake.risk_flags)
        if decision.program == Program.NO_FIT:
            reply = self._reply(accepted[-1], customer_id, ReplySpec(channel, "no_fit", "offer counsellor review"), ["intake", "profiler", "messenger"])
            return {**reply, "decision": decision.reason_code}

        existing_plan = self._latest_plan(customer_id)
        if existing_plan and any(word in accepted[-1].body.lower() for word in ("remind", "again", "old plan", "estimate")):
            spec = self._decode_plan(channel, existing_plan)
            result = self._reply(accepted[-1], customer_id, ReplySpec(
                channel, "reuse_plan", spec.next_step, spec.settlement, spec.consolidation,
                existing_plan["plan_id"],
            ), ["intake", "messenger"])
            return {**result, "plan_id": existing_plan["plan_id"], "calculation_reused": True}

        if decision.program == Program.RESOLUTION:
            estimate = settlement_estimate(report, decision.eligible_loan_ids)
            spec = ReplySpec(channel, "plan", "consolidation_ineligible" if "consolidation" in intake.intents else "next step", settlement=estimate)
            tool_result_id = f"tool:{uuid.uuid4().hex}"
        else:
            estimate = consolidation_estimate(report)
            spec = ReplySpec(channel, "plan", "next step", consolidation=estimate)
            tool_result_id = f"tool:{uuid.uuid4().hex}"
        plan_id = f"plan:{uuid.uuid4().hex}"
        payload = self._encode_plan(spec)
        with self.simulator.connection:
            self.simulator.connection.execute(
                "INSERT INTO plans(plan_id, customer_id, program, tool_result_id, report_ref, policy_version, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (plan_id, customer_id, decision.program.value, tool_result_id, report.report_ref,
                 decision.policy_version, json.dumps(payload), accepted[-1].timestamp),
            )
        self._trace(accepted[-1].event_id, "planner", json.dumps({"plan_id": plan_id, "tool_result_id": tool_result_id, "payload": payload}))
        result = self._reply(accepted[-1], customer_id, spec, ["intake", "profiler", "planner", "messenger"])
        return {**result, "decision": decision.program.value, "plan_id": plan_id}

    def _handoff(
        self, event: InboundEvent, customer_id: str | None, channel: Channel,
        action: str, reason: str, priority: str, summary: str,
        risk_flags: tuple[str, ...], next_step: str = "counsellor follow-up",
        action_sequence: list[str] | None = None,
    ) -> dict[str, object]:
        case_id = f"case:{uuid.uuid4().hex}"
        prior_plan = self._latest_plan(customer_id) if customer_id else None
        if prior_plan:
            summary = f"{summary} Prior plan reference: {prior_plan['plan_id']}."
        spec = ReplySpec(channel, action, next_step)
        try:
            reply = self.offline_messenger.draft(spec) if action == "urgent" else self.messenger.draft(spec)
            messenger_metrics = ({"mode": "immediate_rule_based", "model": "none", "prompt_version": "safety-template-v1",
                                  "attempts": 0, "total_tokens": 0, "latency_ms": 0, "fallback": False}
                                 if action == "urgent" else self.messenger.last_metrics)
        except ModelCallError as exc:
            reply = self.offline_messenger.draft(spec)
            messenger_metrics = {**self.runtime.last_failure, "mode": "live_safe_template_fallback",
                                 "fallback": True, "fallback_reason": type(exc).__name__}
        valid, issues = validate_reply(reply, spec)
        if not valid:
            reply = "I’ve shared your message with a counsellor for review."
            messenger_metrics = {**messenger_metrics, "fallback": True, "fallback_reason": "final_guardrail_rejection"}
        with self.simulator.connection:
            self.simulator.connection.execute(
                "INSERT INTO cases(case_id, customer_id, priority, reason, summary, source_event_id, owner, prior_plan_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (case_id, customer_id, priority, reason, summary, event.event_id, "counsellor_queue",
                 prior_plan["plan_id"] if prior_plan else None),
            )
            if customer_id:
                self.simulator.connection.execute("UPDATE customers SET owner = 'human' WHERE customer_id = ?", (customer_id,))
        self._trace(event.event_id, "human_case", json.dumps({"case_id": case_id, "reason": reason, "priority": priority, "risk_flags": risk_flags}))
        out = self.simulator.write_reply(event.event_id, reply, event.timestamp)
        self._trace(event.event_id, "messenger", json.dumps({
            "reply_id": out["reply_id"], "validation_passed": valid, "validation_issues": issues,
            "llm": messenger_metrics,
        }))
        actions = action_sequence or (["intake", "safety_template", "human_case", "messenger"] if action == "urgent"
                                      else ["intake", "human_case", "messenger"])
        return {"status": "handed_off", "actions": actions, "case_id": case_id, "priority": priority, "reply": out}

    def _reply(self, event: InboundEvent, customer_id: str | None, spec: ReplySpec, actions: list[str]) -> dict[str, object]:
        try:
            body = self.messenger.draft(spec)
            messenger_metrics = self.messenger.last_metrics
        except ModelCallError as exc:
            body = self.offline_messenger.draft(spec)
            messenger_metrics = {**self.runtime.last_failure, "mode": "live_safe_template_fallback",
                                 "fallback": True, "fallback_reason": type(exc).__name__}
        valid, issues = validate_reply(body, spec)
        if not valid:
            body = "I can ask a counsellor to review your options."
            messenger_metrics = {**messenger_metrics, "fallback": True, "fallback_reason": "final_guardrail_rejection"}
            self._trace(event.event_id, "guardrail_fallback", json.dumps(issues))
        out = self.simulator.write_reply(event.event_id, body, event.timestamp)
        self._trace(event.event_id, "messenger", json.dumps({
            "reply_id": out["reply_id"], "channel": spec.channel.value,
            "validation_passed": valid, "validation_issues": issues, "llm": messenger_metrics,
        }))
        return {"status": "replied", "actions": actions, "reply": out}

    def _read_income(self, customer_id: str) -> IncomeRecord | None:
        row = self.simulator.connection.execute("SELECT * FROM income_records WHERE customer_id = ?", (customer_id,)).fetchone()
        if not row:
            return None
        return IncomeRecord(Decimal(row["amount"]) if row["amount"] is not None else None,
                            row["source"], row["version"], bool(row["verified"]))

    def _save_income(self, customer_id: str, income: IncomeRecord) -> None:
        with self.simulator.connection:
            self.simulator.connection.execute(
                "INSERT INTO income_records(customer_id, amount, source, version, verified) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(customer_id) DO UPDATE SET amount=excluded.amount, source=excluded.source, "
                "version=excluded.version, verified=excluded.verified",
                (customer_id, str(income.amount) if income.amount is not None else None,
                 income.source, income.version, int(income.verified)),
            )

    def _latest_plan(self, customer_id: str):
        row = self.simulator.connection.execute(
            "SELECT * FROM plans WHERE customer_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1", (customer_id,)
        ).fetchone()
        return dict(row) if row else None

    def _encode_plan(self, spec: ReplySpec) -> dict[str, object]:
        if spec.settlement:
            return {"kind":"settlement", "lower_total":str(spec.settlement.lower_total), "upper_total":str(spec.settlement.upper_total),
                    "lower_monthly":str(spec.settlement.lower_monthly), "upper_monthly":str(spec.settlement.upper_monthly),
                    "months":spec.settlement.savings_months, "loan_ids":spec.settlement.eligible_loan_ids, "next_step":spec.next_step}
        if spec.consolidation:
            return {"kind":"consolidation", "principal":str(spec.consolidation.principal), "monthly_emi":str(spec.consolidation.monthly_emi),
                    "annual_rate":str(spec.consolidation.annual_rate), "term_months":spec.consolidation.term_months, "next_step":spec.next_step}
        raise ValueError("plan payload must contain a tool result")

    def _decode_plan(self, channel: Channel, row: dict[str, object]) -> ReplySpec:
        data = json.loads(row["payload"])
        if data["kind"] == "settlement":
            estimate = SettlementEstimate(Decimal(data["lower_total"]), Decimal(data["upper_total"]),
                Decimal(data["lower_monthly"]), Decimal(data["upper_monthly"]), data["months"], tuple(data["loan_ids"]))
            return ReplySpec(channel, "reuse_plan", data["next_step"], settlement=estimate)
        estimate = ConsolidationEstimate(Decimal(data["principal"]), Decimal(data["monthly_emi"]),
            Decimal(data["annual_rate"]), data["term_months"])
        return ReplySpec(channel, "reuse_plan", data["next_step"], consolidation=estimate)

    def _trace(self, event_id: str, action: str, detail: str) -> None:
        with self.simulator.connection:
            self.simulator.connection.execute(
                "INSERT INTO trace(event_id, action, detail) VALUES (?, ?, ?)", (event_id, action, detail)
            )


def group_turns(events: tuple[InboundEvent, ...], window_seconds: int = 5) -> tuple[tuple[InboundEvent, ...], ...]:
    """Group adjacent events from one resolved sender/channel within five seconds."""
    groups: list[list[InboundEvent]] = []
    group_keys: list[tuple[str, str]] = []
    first_times: list[datetime] = []
    for event in sorted(events, key=lambda item: item.timestamp):
        key = (event.channel.value, event.sender)
        timestamp = datetime.fromisoformat(event.timestamp.replace("Z", "+00:00"))
        if groups and key == group_keys[-1] and (timestamp - first_times[-1]).total_seconds() <= window_seconds:
            groups[-1].append(event)
        else:
            groups.append([event])
            group_keys.append(key)
            first_times.append(timestamp)
    return tuple(tuple(group) for group in groups)
