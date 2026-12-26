"""Assessment demo entry point that runs the same router used by replay input."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .contracts import Channel, InboundEvent
from .router import Router
from .llm import RuntimeConfig
from .simulator import DEFAULT_DB, Simulator


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one fictional FREED conversation turn")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--seed", action="store_true")
    parser.add_argument("--channel", choices=[value.value for value in Channel])
    parser.add_argument("--sender")
    parser.add_argument("--event-id")
    parser.add_argument("--body")
    parser.add_argument("--timestamp", default="2026-12-25T00:00:00+00:00")
    parser.add_argument("--subject")
    parser.add_argument("--mode", choices=["live", "offline_replay"], help="Defaults to AGENT_MODE (live when unset).")
    parser.add_argument("--batch-file", type=Path, help="JSON array of inbound events")
    args = parser.parse_args()

    simulator = Simulator(args.db)
    if args.seed:
        simulator.seed_demo_identities()
        result: object = {"seeded": True, "customers": ["rahul", "amit", "neha", "sana", "karan", "vikram"]}
    else:
        if args.batch_file:
            raw_events = json.loads(args.batch_file.read_text())
            events = tuple(InboundEvent(
                event_id=item["event_id"],
                channel=Channel(item["channel"]),
                sender=item["sender"],
                body=item["body"],
                timestamp=item["timestamp"],
                subject=item.get("subject"),
            ) for item in raw_events)
        elif args.channel and args.sender and args.event_id and args.body:
            events = (InboundEvent(args.event_id, Channel(args.channel), args.sender, args.body, args.timestamp, args.subject),)
        else:
            parser.error("provide --seed, --batch-file, or all of --channel, --sender, --event-id, and --body")
        result = Router(simulator, RuntimeConfig.from_env(args.mode)).process_events(events)
    print(json.dumps(result, ensure_ascii=False, default=str))
    simulator.close()


if __name__ == "__main__":
    main()
