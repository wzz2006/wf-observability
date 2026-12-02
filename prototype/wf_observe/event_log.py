from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import ContractError


class EventLogError(ContractError):
    """Raised when an event file cannot be parsed as contract-shaped events."""


REQUIRED_EVENT_FIELDS = frozenset(
    {
        "schema_version",
        "event_id",
        "run_id",
        "seq",
        "type",
        "occurred_at",
        "recorded_at",
        "correlation_id",
        "actor",
        "severity",
        "payload",
    }
)


def validate_event(event: Any) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise EventLogError("event must be a JSON object")
    missing = REQUIRED_EVENT_FIELDS.difference(event)
    if missing:
        raise EventLogError(f"event missing fields: {', '.join(sorted(missing))}")
    if event["schema_version"] != "1.0":
        raise EventLogError(f"unsupported schema_version: {event['schema_version']!r}")
    if not isinstance(event["seq"], int) or isinstance(event["seq"], bool) or event["seq"] < 1:
        raise EventLogError("seq must be a positive integer")
    if not isinstance(event["payload"], dict):
        raise EventLogError("payload must be a JSON object")
    actor = event["actor"]
    if not isinstance(actor, dict) or not actor.get("kind") or not actor.get("id"):
        raise EventLogError("actor must contain kind and id")
    return event


def load_events(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    text = source.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if not stripped:
        raise EventLogError(f"event log is empty: {source}")
    try:
        if stripped.startswith("["):
            raw_events = json.loads(text)
            if not isinstance(raw_events, list):
                raise EventLogError("JSON event log root must be an array")
        else:
            raw_events = [
                json.loads(line)
                for line in text.splitlines()
                if line.strip()
            ]
    except json.JSONDecodeError as exc:
        raise EventLogError(f"invalid JSON in {source}: {exc}") from exc
    return [validate_event(event) for event in raw_events]
