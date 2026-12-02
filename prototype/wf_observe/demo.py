from __future__ import annotations

import argparse
import json
from pathlib import Path

from .event_log import load_events
from .reducer import reduce_events


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EVENTS = REPO_ROOT / "contracts" / "examples" / "run-events.jsonl"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Replay a workflow run event log into a snapshot."
    )
    parser.add_argument(
        "--events",
        type=Path,
        default=DEFAULT_EVENTS,
        help=f"JSONL or JSON event log (default: {DEFAULT_EVENTS})",
    )
    parser.add_argument(
        "--at-seq",
        type=int,
        default=None,
        help="Replay through this sequence number instead of the full log.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write the snapshot to this path instead of stdout.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    events = load_events(args.events)
    if args.at_seq is not None:
        events = [event for event in events if event["seq"] <= args.at_seq]
    snapshot = reduce_events(events).as_snapshot()
    rendered = json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
    if args.output is None:
        print(rendered, end="")
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
        print(f"snapshot written to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
