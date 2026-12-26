"""Streamlit agent playground and observability dashboard."""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import streamlit as st

from .contracts import Channel, InboundEvent, IncomeRecord
from .router import Router
from .llm import ConfigurationError, RuntimeConfig
from .simulator import Simulator
from .tools import fake_credit_reports


ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = ROOT / "fixtures" / "scenarios.json"
RESULTS_PATH = ROOT / "results" / "latest.json"
DB_PATH = ROOT / ".local" / "streamlit-playground.sqlite3"
CHANNEL_LABELS = {
    Channel.SMS: "SMS",
    Channel.WHATSAPP: "WhatsApp",
    Channel.EMAIL: "Email",
    Channel.WEB_CHAT: "Web chat",
}


st.set_page_config(page_title="FREED Agent Playground", page_icon="🧭", layout="wide")


def get_runtime(mode: str) -> tuple[Simulator, Router]:
    if "playground_simulator" not in st.session_state:
        simulator = Simulator(DB_PATH)
        simulator.seed_demo_identities()
        st.session_state.playground_simulator = simulator
    if st.session_state.get("playground_mode") != mode:
        st.session_state.playground_router = Router(st.session_state.playground_simulator, RuntimeConfig.from_env(mode))
        st.session_state.playground_mode = mode
    return st.session_state.playground_simulator, st.session_state.playground_router


def get_scenarios() -> list[dict[str, object]]:
    return json.loads(FIXTURE_PATH.read_text())["scenarios"]


def customer_rows(simulator: Simulator) -> list[tuple[str, str]]:
    return [tuple(row) for row in simulator.connection.execute(
        "SELECT customer_id, display_name FROM customers ORDER BY display_name"
    )]


def channel_sender(simulator: Simulator, customer_id: str, channel: Channel) -> str | None:
    row = simulator.connection.execute(
        "SELECT sender FROM identities WHERE customer_id = ? AND channel = ? ORDER BY sender LIMIT 1",
        (customer_id, channel.value),
    ).fetchone()
    return row["sender"] if row else None


def customer_memory(simulator: Simulator, customer_id: str) -> dict[str, object]:
    income = simulator.connection.execute(
        "SELECT amount, source, version, verified FROM income_records WHERE customer_id = ?", (customer_id,)
    ).fetchone()
    plan = simulator.connection.execute(
        "SELECT plan_id, program, report_ref, policy_version, created_at, payload "
        "FROM plans WHERE customer_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1", (customer_id,)
    ).fetchone()
    cases = [dict(row) for row in simulator.connection.execute(
        "SELECT case_id, priority, reason, status, owner, prior_plan_id "
        "FROM cases WHERE customer_id = ? ORDER BY rowid DESC", (customer_id,)
    )]
    return {"income": dict(income) if income else None, "plan": dict(plan) if plan else None, "cases": cases}


def trace_rows(simulator: Simulator, customer_id: str, limit: int = 60) -> list[dict[str, object]]:
    return [dict(row) for row in simulator.connection.execute(
        "SELECT t.trace_id, t.event_id, e.channel, e.timestamp, e.body, t.action, t.detail "
        "FROM trace t JOIN events e ON e.event_id = t.event_id "
        "WHERE e.customer_id = ? ORDER BY t.trace_id DESC LIMIT ?", (customer_id, limit)
    )][::-1]


def conversation_rows(simulator: Simulator, customer_id: str, channel: Channel) -> list[dict[str, object]]:
    return [dict(row) for row in simulator.connection.execute(
        "SELECT e.event_id, e.timestamp, e.body AS inbound, o.body AS outbound, o.timestamp AS reply_time "
        "FROM events e LEFT JOIN outbox o ON o.event_id = e.event_id "
        "WHERE e.customer_id = ? AND e.channel = ? ORDER BY e.timestamp, e.rowid",
        (customer_id, channel.value),
    )]


def replay_scenario(simulator: Simulator, router: Router, spec: dict[str, object]) -> list[dict[str, object]]:
    customer_id = spec.get("customer")
    if customer_id in {"mixed-ageing", "conflict"}:
        sender = "mixed@example.test" if customer_id == "mixed-ageing" else "conflict@example.test"
        simulator.seed_identity(str(customer_id), str(customer_id).title(), Channel.EMAIL, sender)
    if spec["id"] == "09_duplicate_delivery":
        simulator.connection.execute(
            "INSERT OR REPLACE INTO income_records(customer_id, amount, source, version, verified) VALUES (?, ?, ?, ?, ?)",
            ("neha", "62000", "fixture:neha-income", 1, 1),
        )
    if spec["id"] == "11_conflicting_income":
        simulator.connection.execute(
            "INSERT OR REPLACE INTO income_records(customer_id, amount, source, version, verified) VALUES (?, ?, ?, ?, ?)",
            ("conflict", "80000", "verified:income-tool", 1, 1),
        )
    simulator.connection.commit()

    prefix = f"ui-{uuid.uuid4().hex[:8]}-"
    base = datetime.now(timezone.utc)
    events: list[InboundEvent] = []
    for index, item in enumerate(spec["events"]):  # type: ignore[union-attr]
        event_id = item.get("event_id", f"{spec['id']}-{index + 1}")
        events.append(InboundEvent(
            event_id=prefix + str(event_id),
            channel=Channel(item["channel"]),
            sender=item["sender"],
            body=item["body"],
            timestamp=(base + timedelta(seconds=int(item.get("seconds", 0)))).isoformat(),
            subject=item.get("subject"),
        ))
    return router.process_events(tuple(events))


def render_trace_panel(simulator: Simulator, customer_id: str) -> None:
    rows = trace_rows(simulator, customer_id)
    st.subheader("Agent execution trace")
    if not rows:
        st.caption("No trace events yet for this customer.")
        return
    for row in rows[-18:][::-1]:
        action = str(row["action"])
        with st.expander(f"{row['timestamp']} · {action} · {row['event_id']}", expanded=False):
            st.write(f"Channel: **{CHANNEL_LABELS.get(Channel(row['channel']), row['channel'])}**")
            st.write(f"Message: {row['body']}")
            try:
                detail = json.loads(row["detail"])
            except (TypeError, json.JSONDecodeError):
                detail = row["detail"]
            st.json(detail)

    guards = []
    for row in rows:
        if row["action"] == "messenger":
            try:
                detail = json.loads(row["detail"])
            except (TypeError, json.JSONDecodeError):
                continue
            guards.append({"event_id": row["event_id"], **detail})
    st.markdown("**Guardrail validations**")
    if guards:
        st.dataframe(guards[-10:][::-1], hide_index=True, use_container_width=True)
    else:
        st.caption("No outbound validation yet.")


def render_customer_context(simulator: Simulator, customer_id: str) -> None:
    st.subheader("Credit report")
    report = fake_credit_reports().get(customer_id)
    if report:
        st.caption(f"{report.report_ref} · version {report.version}")
        st.dataframe([
            {"Loan": loan.loan_id, "Type": loan.loan_type, "Secured": loan.secured,
             "Outstanding": f"₹{loan.outstanding:,.0f}", "EMI": f"₹{loan.emi:,.0f}", "DPD": loan.dpd}
            for loan in report.loans
        ], hide_index=True, use_container_width=True)
    else:
        st.info("No synthetic credit report fixture.")

    memory = customer_memory(simulator, customer_id)
    st.subheader("Customer memory")
    if memory["income"]:
        income = memory["income"]
        st.write(f"Income: **₹{Decimal(income['amount']):,.0f}** · {income['source']} · v{income['version']}")
    else:
        st.write("Income: **not recorded**")
    if memory["plan"]:
        plan = memory["plan"]
        st.write(f"Last plan: `{plan['plan_id']}` · {plan['program']}")
        with st.expander("Saved plan/tool output"):
            st.json(json.loads(plan["payload"]))
    else:
        st.write("Last plan: **none**")
    if memory["cases"]:
        st.write("Human handover: **open or recorded**")
        st.dataframe(memory["cases"], hide_index=True, use_container_width=True)
    else:
        st.write("Human handover: **none**")


def render_evaluations(scenarios: list[dict[str, object]]) -> None:
    st.header("Evaluations")
    if not RESULTS_PATH.exists():
        st.warning("No evaluation report found. Run `make evaluate` first.")
        return
    report = json.loads(RESULTS_PATH.read_text())
    metrics = st.columns(4)
    metrics[0].metric("Scenarios", report["scenario_count"])
    metrics[1].metric("Passed", report["passed"])
    metrics[2].metric("Failed", report["failed"])
    metrics[3].metric("Mode", "Offline replay")
    st.caption(f"Policy `{report['policy_version']}` · {report['model']}")

    by_id = {item["scenario"]: item for item in report["results"]}
    names = [spec["id"] for spec in scenarios]
    selected = st.selectbox("Scenario detail", names, key="eval_scenario_detail")
    spec = next(item for item in scenarios if item["id"] == selected)
    actual = by_id.get(selected, {"status":"not run", "checks":[], "outcomes":[]})
    left, right = st.columns(2)
    with left:
        st.markdown("#### Expected")
        st.json(spec["expected"])
    with right:
        st.markdown(f"#### Actual · {actual['status']}")
        st.json({"checks": actual.get("checks", []), "outcomes": actual.get("outcomes", [])})
    failures = [
        {"scenario": item["scenario"], "check": check["name"], "actual": check.get("actual")}
        for item in report["results"] for check in item.get("checks", []) if not check.get("pass")
    ]
    st.markdown("#### Failures")
    if failures:
        st.dataframe(failures, hide_index=True, use_container_width=True)
    else:
        st.success("No failed checks in the latest replay.")


def main() -> None:
    try:
        configured_mode = st.secrets.get("AGENT_MODE", os.getenv("AGENT_MODE", "live"))
    except Exception:
        configured_mode = os.getenv("AGENT_MODE", "live")
    default_mode = "offline_replay" if configured_mode == "offline_replay" else "live"
    with st.sidebar:
        st.title("Agent Playground")
        mode = st.selectbox("Agent mode", ["live", "offline_replay"], index=0 if default_mode == "live" else 1,
                            format_func=lambda value: "Live OpenAI" if value == "live" else "Offline replay (fixtures)")
        st.caption("Offline replay is deterministic and makes no model calls." if mode == "offline_replay" else "Live mode uses the configured OpenAI model.")
    try:
        simulator, router = get_runtime(mode)
    except ConfigurationError as exc:
        st.error(str(exc))
        st.info("Add OPENAI_API_KEY to the project .env, or choose Offline replay explicitly in the sidebar.")
        return
    customers = customer_rows(simulator)
    if not customers:
        st.error("No fictional customers are seeded.")
        return
    scenarios = get_scenarios()
    labels = {customer_id: name for customer_id, name in customers}

    with st.sidebar:
        customer_id = st.selectbox("Customer", list(labels), format_func=lambda value: f"{labels[value]} · {value}")
        channel = st.selectbox("Channel", list(Channel), format_func=lambda value: CHANNEL_LABELS[value])
        scenario_choice = st.selectbox("Scenario", ["Interactive"] + [spec["id"] for spec in scenarios])
        st.caption(f"Sender: `{channel_sender(simulator, customer_id, channel) or 'unmapped'}`")

    playground_tab, trace_tab, eval_tab = st.tabs(["Playground", "Execution trace", "Evaluations"])
    selected_scenario = next((spec for spec in scenarios if spec["id"] == scenario_choice), None)

    with playground_tab:
        st.header("Playground")
        center, right = st.columns([1.25, 0.95], gap="large")
        with center:
            st.subheader(f"Chat simulator · {CHANNEL_LABELS[channel]}")
            for row in conversation_rows(simulator, customer_id, channel):
                with st.chat_message("user"):
                    st.caption(f"{row['timestamp']} · customer")
                    st.write(row["inbound"])
                if row["outbound"]:
                    with st.chat_message("assistant"):
                        st.caption(f"{row['reply_time']} · simulated agent")
                        st.write(row["outbound"])

            default_message = ""
            if selected_scenario:
                default_message = selected_scenario["events"][0]["body"]
            with st.form("send_message", clear_on_submit=True):
                message = st.text_area("Customer message", value=default_message, height=90,
                                       placeholder="Type a customer message…")
                sent = st.form_submit_button("Send through simulator", type="primary", use_container_width=True)
            if sent and message.strip():
                sender = channel_sender(simulator, customer_id, channel)
                if not sender:
                    st.error("No preverified sender is configured for this customer and channel.")
                else:
                    event = InboundEvent(
                        event_id=f"ui-{uuid.uuid4().hex}", channel=channel, sender=sender,
                        body=message.strip(), timestamp=datetime.now(timezone.utc).isoformat(),
                    )
                    started = time.perf_counter()
                    outcome = router.process_turn((event,))
                    latency_ms = round((time.perf_counter() - started) * 1000, 2)
                    st.session_state.last_metrics = latest_metrics(simulator, customer_id, event.event_id, latency_ms, mode)
                    st.session_state.last_outcome = outcome
                    st.rerun()

            if selected_scenario:
                st.markdown(f"**Selected scenario:** `{selected_scenario['id']}`")
                if st.button("Replay full scenario in playground database", use_container_width=True):
                    started = time.perf_counter()
                    outcomes = replay_scenario(simulator, router, selected_scenario)
                    latency_ms = round((time.perf_counter() - started) * 1000, 2)
                    st.session_state.last_metrics = latest_metrics(simulator, customer_id, None, latency_ms, mode)
                    st.session_state.last_outcome = outcomes
                    st.rerun()

            if "last_metrics" in st.session_state:
                metric = st.session_state.last_metrics
                m1, m2, m3 = st.columns(3)
                m1.metric("Turn latency", f"{metric['latency_ms']} ms")
                m2.metric("Token usage", metric["tokens"])
                m3.metric("Understanding", metric["model"])

        with right:
            render_customer_context(simulator, customer_id)
            render_trace_panel(simulator, customer_id)

    with trace_tab:
        st.header("Execution trace")
        st.caption("Persistent trace rows from the same SQLite simulator used by the Playground.")
        render_trace_panel(simulator, customer_id)
        st.markdown("#### Recent customer events")
        st.dataframe(conversation_rows(simulator, customer_id, channel), hide_index=True, use_container_width=True)

    with eval_tab:
        render_evaluations(scenarios)


def latest_metrics(simulator: Simulator, customer_id: str, event_id: str | None, wall_latency: float, mode: str) -> dict[str, object]:
    usage: list[dict[str, object]] = []
    for row in trace_rows(simulator, customer_id, limit=100):
        if event_id is not None and row["event_id"] != event_id:
            continue
        if row["action"] not in {"llm_usage", "messenger"}:
            continue
        try:
            detail = json.loads(row["detail"])
            metrics = detail.get("llm", detail)
            if metrics.get("model"):
                usage.append(metrics)
        except (TypeError, json.JSONDecodeError):
            continue
    model = next((str(item["model"]) for item in usage if item.get("mode") == "live"),
                 "offline replay fixtures" if mode == "offline_replay" else "safe template fallback")
    return {"latency_ms": round(wall_latency, 2),
            "tokens": sum(int(item.get("total_tokens", 0)) for item in usage), "model": model}
