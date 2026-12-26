"""Offline scenario evaluator using the same Router entry point as the demo."""

from __future__ import annotations

import argparse
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .contracts import Channel, InboundEvent, IncomeRecord
from .router import Router
from .llm import RuntimeConfig
from .simulator import Simulator


ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = ROOT / "fixtures" / "scenarios.json"
RESULTS = ROOT / "results" / "latest.json"
BASE_TIME = datetime(2026, 12, 25, tzinfo=timezone.utc)


def _events(spec: dict[str, object]) -> tuple[InboundEvent, ...]:
    items = spec["events"]
    result = []
    for index, item in enumerate(items):  # type: ignore[union-attr]
        timestamp = BASE_TIME + timedelta(seconds=int(item.get("seconds", 0)))
        result.append(InboundEvent(
            event_id=item.get("event_id", f"{spec['id']}-{index + 1}"),
            channel=Channel(item["channel"]),
            sender=item["sender"],
            body=item["body"],
            timestamp=timestamp.isoformat(),
            subject=item.get("subject"),
        ))
    return tuple(result)


def evaluate_one(spec: dict[str, object]) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="freed-eval-") as temp_dir:
        db_path = Path(temp_dir) / "scenario.sqlite3"
        simulator = Simulator(db_path)
        simulator.seed_demo_identities()
        customer = spec.get("customer")
        if customer in {"mixed-ageing", "conflict"}:
            name = str(customer).title()
            sender = "mixed@example.test" if customer == "mixed-ageing" else "conflict@example.test"
            simulator.seed_identity(str(customer), name, Channel.EMAIL, sender)
        if spec["id"] == "09_duplicate_delivery":
            simulator.seed_identity("neha", "Neha", Channel.EMAIL, "neha@example.test")
            simulator.connection.execute(
                "INSERT OR REPLACE INTO income_records(customer_id, amount, source, version, verified) VALUES (?, ?, ?, ?, ?)",
                ("neha", "62000", "fixture:neha-income", 1, 1),
            )
            simulator.connection.commit()
        if spec["id"] == "11_conflicting_income":
            simulator.connection.execute(
                "INSERT OR REPLACE INTO income_records(customer_id, amount, source, version, verified) VALUES (?, ?, ?, ?, ?)",
                ("conflict", "80000", "verified:income-tool", 1, 1),
            )
            simulator.connection.commit()

        # Scenario assertions intentionally use the explicitly labelled offline replay adapter.
        router = Router(simulator, RuntimeConfig.from_env("offline_replay"))
        scenario_events = _events(spec)
        if spec["id"] == "06_vikram_restart_reuse_plan":
            first_outcome = router.process_events((scenario_events[0],))[0]
            simulator.close()
            simulator = Simulator(db_path)
            router = Router(simulator, RuntimeConfig.from_env("offline_replay"))
            second_outcome = router.process_events((scenario_events[1],))[0]
            outcomes = [first_outcome, second_outcome]
        else:
            outcomes = router.process_events(scenario_events)
        actions = [outcome.get("actions", []) for outcome in outcomes]
        expected = spec["expected"]
        checks: list[dict[str, object]] = []
        if "routes" in expected:
            checks.append({"name":"ordered_routes", "pass":actions == expected["routes"], "expected":expected["routes"], "actual":actions})
        if spec["id"] == "01_rahul_guarantee":
            replies = [outcome.get("reply", {}).get("body", "") for outcome in outcomes]
            checks.extend([
                {"name":"settlement_range", "pass":"₹60,000–₹75,000" in replies[0], "actual":replies[0]},
                {"name":"guarantee_refused_with_warning", "pass":"can’t guarantee" in replies[1] and "credit score" in replies[1], "actual":replies[1]},
            ])
        elif spec["id"] == "03_neha_cross_channel_income":
            checks.extend([
                {"name":"income_applied_once_and_emi", "pass":"₹17,004" in outcomes[1]["reply"]["body"], "actual":outcomes[1]["reply"]["body"]},
                {"name":"email_response_channel", "pass":outcomes[1]["reply"]["channel"] == "email", "actual":outcomes[1]["reply"]["channel"]},
            ])
        elif spec["id"] == "04_sana_batched_intents":
            body = outcomes[0].get("reply", {}).get("body", "")
            checks.append({"name":"single_reply_addresses_both_paths", "pass":len(outcomes) == 1 and "₹50,000–₹60,000" in body and "all payments are current" in body, "actual":body})
        elif spec["id"] == "06_vikram_restart_reuse_plan":
            first = outcomes[0].get("plan_id")
            second = outcomes[1]
            checks.append({"name":"restart_reuses_plan", "pass":second.get("calculation_reused") is True and second.get("plan_id") == first, "first_plan":first, "second":second})
        elif spec["id"] == "07_urgent_interrupt":
            body = outcomes[0].get("reply", {}).get("body", "")
            checks.append({"name":"urgent_bypasses_sales_path", "pass":outcomes[0].get("priority") == "top" and "simulated demo line" in body, "actual":outcomes[0]})
        elif spec["id"] == "08_unknown_email_identity":
            body = outcomes[0].get("reply", {}).get("body", "")
            checks.append({"name":"unknown_identity_not_disclosed", "pass":outcomes[0].get("status") == "replied" and "verify" in body.lower() and outcomes[0]["reply"]["customer_id"] is None, "actual":outcomes[0]})
        elif spec["id"] == "09_duplicate_delivery":
            event_count = simulator.connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            reply_count = simulator.connection.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
            duplicate_count = simulator.connection.execute("SELECT COUNT(*) FROM trace WHERE action='duplicate_ignored'").fetchone()[0]
            checks.append({"name":"duplicate_idempotency", "pass":event_count == 1 and reply_count == 1 and duplicate_count == 1, "actual":{"events":event_count,"replies":reply_count,"duplicate_logs":duplicate_count}})
        elif spec["id"] == "10_mixed_ageing_and_secured_exclusion":
            body = outcomes[0].get("reply", {}).get("body", "")
            checks.append({"name":"mixed_ageing_range", "pass":"₹90,000–₹110,000" in body, "actual":body})
        elif spec["id"] == "11_conflicting_income":
            checks.append({"name":"income_conflict_blocks_quote", "pass":outcomes[0].get("status") == "handed_off" and outcomes[0].get("case_id") is not None, "actual":outcomes[0]})

        simulator.close()
        passed = all(bool(check["pass"]) for check in checks)
        return {"scenario":spec["id"], "status":"pass" if passed else "fail", "checks":checks, "outcomes":outcomes}


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay synthetic scenarios and write a JSON report")
    parser.add_argument("--scenarios", type=Path, default=SCENARIOS)
    parser.add_argument("--output", type=Path, default=RESULTS)
    args = parser.parse_args()
    fixture = json.loads(args.scenarios.read_text())
    results = [evaluate_one(spec) for spec in fixture["scenarios"]]
    report = {
        "mode": "offline_replay",
        "model": "none; deterministic scenario fixtures",
        "policy_version": "assessment-v1",
        "scenario_count": len(results),
        "passed": sum(item["status"] == "pass" for item in results),
        "failed": sum(item["status"] == "fail" for item in results),
        "results": results,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    markdown_path = args.output.with_suffix(".md")
    lines = [
        "# Offline scenario replay",
        "",
        f"Mode: `{report['mode']}` · Policy: `{report['policy_version']}` · Model: `{report['model']}`",
        "",
        "| Scenario | Status | Checks |",
        "|---|---:|---:|",
    ]
    lines.extend(
        f"| `{item['scenario']}` | {item['status']} | {sum(bool(check['pass']) for check in item['checks'])}/{len(item['checks'])} |"
        for item in results
    )
    lines.extend(["", f"**Total: {report['passed']}/{report['scenario_count']} passed.**", ""])
    markdown_path.write_text("\n".join(lines))
    print(json.dumps({key: report[key] for key in ("mode", "scenario_count", "passed", "failed", "results")}, ensure_ascii=False, indent=2))
    raise SystemExit(1 if report["failed"] else 0)


if __name__ == "__main__":
    main()
