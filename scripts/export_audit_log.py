"""Export and verify CozyMind audit events.

Examples:
    python3 scripts/export_audit_log.py --limit 500
    python3 scripts/export_audit_log.py --user-id 123456789 --output exports/user-123.jsonl
    python3 scripts/export_audit_log.py --verify-only
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from db import get_audit_events, init_db, verify_audit_chain


def build_default_output() -> Path:
    exports_dir = ROOT_DIR / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return exports_dir / f"audit-export-{stamp}.jsonl"


def main() -> int:
    parser = argparse.ArgumentParser(description="Export CozyMind audit log")
    parser.add_argument("--user-id", type=int, help="Export only one user's events")
    parser.add_argument("--event-type", type=str, help="Filter by event type")
    parser.add_argument("--limit", type=int, default=1000, help="How many newest events to export")
    parser.add_argument("--output", type=Path, help="Path to output JSONL file")
    parser.add_argument("--verify-only", action="store_true", help="Only verify chain integrity")
    args = parser.parse_args()

    init_db()
    verification = verify_audit_chain()
    print(json.dumps({"verification": verification}, ensure_ascii=False))
    if args.verify_only:
        return 0 if verification.get("ok") else 1

    output_path = args.output or build_default_output()
    events = get_audit_events(
        user_id=args.user_id,
        event_type=args.event_type,
        limit=args.limit,
    )
    events = list(reversed(events))

    with output_path.open("w", encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    print(
        json.dumps(
            {
                "exported": len(events),
                "output": str(output_path),
                "user_id": args.user_id,
                "event_type": args.event_type,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
