"""SQLite-backed four-channel inbound simulator with identity and deduplication."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from .contracts import Channel, InboundEvent


DEFAULT_DB = Path(".local/freed-simulator.sqlite3")


class Simulator:
    def __init__(self, database: Path = DEFAULT_DB) -> None:
        database.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(database, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS customers (
                customer_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                owner TEXT NOT NULL DEFAULT 'bot',
                state_version INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS identities (
                channel TEXT NOT NULL,
                sender TEXT NOT NULL,
                customer_id TEXT NOT NULL REFERENCES customers(customer_id),
                PRIMARY KEY (channel, sender)
            );
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                customer_id TEXT,
                channel TEXT NOT NULL,
                sender TEXT NOT NULL,
                body TEXT NOT NULL,
                subject TEXT,
                timestamp TEXT NOT NULL,
                duplicate INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS outbox (
                reply_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE REFERENCES events(event_id),
                channel TEXT NOT NULL,
                customer_id TEXT,
                body TEXT NOT NULL,
                timestamp TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS plans (
                plan_id TEXT PRIMARY KEY,
                customer_id TEXT NOT NULL REFERENCES customers(customer_id),
                program TEXT NOT NULL,
                tool_result_id TEXT NOT NULL,
                report_ref TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS income_records (
                customer_id TEXT PRIMARY KEY REFERENCES customers(customer_id),
                amount TEXT,
                source TEXT,
                version INTEGER NOT NULL,
                verified INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS cases (
                case_id TEXT PRIMARY KEY,
                customer_id TEXT REFERENCES customers(customer_id),
                priority TEXT NOT NULL,
                reason TEXT NOT NULL,
                summary TEXT NOT NULL,
                source_event_id TEXT NOT NULL REFERENCES events(event_id),
                owner TEXT NOT NULL,
                prior_plan_id TEXT,
                status TEXT NOT NULL DEFAULT 'open'
            );
            CREATE TABLE IF NOT EXISTS trace (
                trace_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                action TEXT NOT NULL,
                detail TEXT NOT NULL
            );
            """
        )
        self.connection.commit()

    def seed_identity(self, customer_id: str, display_name: str, channel: Channel, sender: str) -> None:
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO customers(customer_id, display_name) VALUES (?, ?)",
                (customer_id, display_name),
            )
            self.connection.execute(
                "INSERT OR IGNORE INTO identities(channel, sender, customer_id) VALUES (?, ?, ?)",
                (channel.value, sender, customer_id),
            )

    def seed_demo_identities(self) -> None:
        """Seed fictional, preverified aliases across all four supported channels."""
        mappings = (
            ("rahul", "Rahul", Channel.SMS, "+91-90000-00001"),
            ("rahul", "Rahul", Channel.WHATSAPP, "+91-91000-00001"),
            ("rahul", "Rahul", Channel.EMAIL, "rahul@example.test"),
            ("rahul", "Rahul", Channel.WEB_CHAT, "rahul-chat-001"),
            ("amit", "Amit", Channel.WHATSAPP, "+91-90000-00002"),
            ("amit", "Amit", Channel.SMS, "+91-90000-00003"),
            ("amit", "Amit", Channel.EMAIL, "amit@example.test"),
            ("amit", "Amit", Channel.WEB_CHAT, "amit-chat-001"),
            ("neha", "Neha", Channel.SMS, "+91-90000-00004"),
            ("neha", "Neha", Channel.EMAIL, "neha@example.test"),
            ("neha", "Neha", Channel.WHATSAPP, "+91-91000-00003"),
            ("neha", "Neha", Channel.WEB_CHAT, "neha-chat-001"),
            ("sana", "Sana", Channel.WHATSAPP, "+91-90000-00005"),
            ("sana", "Sana", Channel.SMS, "+91-91000-00004"),
            ("sana", "Sana", Channel.EMAIL, "sana@example.test"),
            ("sana", "Sana", Channel.WEB_CHAT, "sana-chat-001"),
            ("karan", "Karan", Channel.EMAIL, "karan@example.test"),
            ("karan", "Karan", Channel.SMS, "+91-91000-00005"),
            ("karan", "Karan", Channel.WHATSAPP, "+91-91000-00006"),
            ("karan", "Karan", Channel.WEB_CHAT, "karan-chat-001"),
            ("vikram", "Vikram", Channel.WEB_CHAT, "vikram-chat-001"),
            ("vikram", "Vikram", Channel.WHATSAPP, "+91-90000-00006"),
            ("vikram", "Vikram", Channel.SMS, "+91-91000-00007"),
            ("vikram", "Vikram", Channel.EMAIL, "vikram@example.test"),
        )
        for customer_id, name, channel, sender in mappings:
            self.seed_identity(customer_id, name, channel, sender)

    def receive(self, event: InboundEvent) -> dict[str, object]:
        customer = self.connection.execute(
            "SELECT customer_id FROM identities WHERE channel = ? AND sender = ?",
            (event.channel.value, event.sender),
        ).fetchone()
        customer_id = customer["customer_id"] if customer else None
        with self.connection:
            existing = self.connection.execute(
                "SELECT event_id FROM events WHERE event_id = ?", (event.event_id,)
            ).fetchone()
            if existing:
                self.connection.execute(
                    "INSERT INTO trace(event_id, action, detail) VALUES (?, ?, ?)",
                    (event.event_id, "duplicate_ignored", "event_id already received"),
                )
                return {"accepted": False, "duplicate": True, "event_id": event.event_id}
            self.connection.execute(
                "INSERT INTO events(event_id, customer_id, channel, sender, body, subject, timestamp) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event.event_id, customer_id, event.channel.value, event.sender, event.body,
                 event.subject, event.timestamp),
            )
            detail = "identity_resolved" if customer_id else "unknown_identity"
            self.connection.execute(
                "INSERT INTO trace(event_id, action, detail) VALUES (?, ?, ?)",
                (event.event_id, detail, customer_id or "no customer disclosure allowed"),
            )
        return {
            "accepted": True,
            "duplicate": False,
            "event_id": event.event_id,
            "channel": event.channel.value,
            "customer_id": customer_id,
        }

    def events(self) -> list[dict[str, object]]:
        return [dict(row) for row in self.connection.execute(
            "SELECT event_id, customer_id, channel, sender, subject, body, timestamp "
            "FROM events ORDER BY timestamp, event_id"
        )]

    def write_reply(self, event_id: str, body: str, timestamp: str) -> dict[str, object]:
        """Persist one simulated outbound reply on the inbound event's channel."""
        event = self.connection.execute(
            "SELECT customer_id, channel FROM events WHERE event_id = ?", (event_id,)
        ).fetchone()
        if event is None:
            raise ValueError(f"unknown inbound event: {event_id}")
        reply_id = f"reply:{event_id}"
        with self.connection:
            cursor = self.connection.execute(
                "INSERT OR IGNORE INTO outbox(reply_id, event_id, channel, customer_id, body, timestamp) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (reply_id, event_id, event["channel"], event["customer_id"], body, timestamp),
            )
        return {
            "reply_id": reply_id,
            "channel": event["channel"],
            "customer_id": event["customer_id"],
            "body": body,
            "duplicate_suppressed": cursor.rowcount == 0,
        }

    def close(self) -> None:
        self.connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay one fictional inbound channel event")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--seed", action="store_true", help="seed synthetic verified channel identities")
    parser.add_argument("--channel", choices=[channel.value for channel in Channel])
    parser.add_argument("--sender")
    parser.add_argument("--body")
    parser.add_argument("--event-id")
    parser.add_argument("--timestamp", default="2026-12-25T00:00:00Z")
    parser.add_argument("--subject")
    args = parser.parse_args()

    simulator = Simulator(args.db)
    if args.seed:
        simulator.seed_demo_identities()
        print(json.dumps({"seeded": True, "customers": ["rahul", "amit", "neha", "sana", "karan", "vikram"]}))
    elif args.channel and args.sender and args.body and args.event_id:
        event = InboundEvent(
            event_id=args.event_id,
            channel=Channel(args.channel),
            sender=args.sender,
            body=args.body,
            timestamp=args.timestamp,
            subject=args.subject,
        )
        print(json.dumps(simulator.receive(event), ensure_ascii=False))
    else:
        parser.error("provide --seed or all of --channel, --sender, --body, and --event-id")
    simulator.close()


if __name__ == "__main__":
    main()
