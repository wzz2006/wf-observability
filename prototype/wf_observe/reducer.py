from __future__ import annotations

from typing import Any, Iterable

from .models import (
    RUN_TERMINAL_STATES,
    ApprovalState,
    ArtifactState,
    AttemptState,
    ContractError,
    RunState,
    StateTransitionError,
    TaskState,
    ToolState,
)


class EventSequenceError(ContractError):
    """Raised when event cursors are duplicated or have a gap."""


RUN_TARGET_TRANSITIONS: dict[str, tuple[str, set[str]]] = {
    "run.queued": ("QUEUED", {"CREATED"}),
    "run.started": ("RUNNING", {"CREATED", "QUEUED", "PAUSED", "INTERRUPTED"}),
    "run.paused": ("PAUSED", {"RUNNING", "PAUSING"}),
    "run.resumed": ("RUNNING", {"PAUSED"}),
    "run.canceling": ("CANCELING", {"RUNNING", "PAUSING", "PAUSED", "INTERRUPTED"}),
    "run.succeeded": ("SUCCEEDED", {"RUNNING"}),
    "run.failed": ("FAILED", {"RUNNING", "CANCELING", "INTERRUPTED"}),
    "run.interrupted": ("INTERRUPTED", {"RUNNING", "PAUSED", "PAUSING", "CANCELING"}),
    "run.canceled": ("CANCELED", {"CREATED", "QUEUED", "RUNNING", "PAUSED", "CANCELING"}),
}

TASK_TARGET_TRANSITIONS: dict[str, tuple[str, set[str]]] = {
    "task.ready": ("READY", {"PENDING", "FAILED", "BLOCKED"}),
    "task.started": ("RUNNING", {"PENDING", "READY", "FAILED"}),
    "task.waiting_approval": ("WAITING_APPROVAL", {"RUNNING"}),
    "task.succeeded": ("SUCCEEDED", {"RUNNING", "WAITING_APPROVAL"}),
    "task.failed": ("FAILED", {"RUNNING", "WAITING_APPROVAL"}),
    "task.blocked": ("BLOCKED", {"PENDING", "READY", "RUNNING", "WAITING_APPROVAL", "FAILED"}),
    "task.skipped": ("SKIPPED", {"PENDING", "READY"}),
    "task.canceled": ("CANCELED", {"PENDING", "READY", "RUNNING", "WAITING_APPROVAL"}),
}


def _payload(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        raise ContractError("event payload must be an object")
    return payload


def _task_id(event: dict[str, Any]) -> str:
    task_id = event.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise ContractError(f"{event['type']} requires task_id")
    return task_id


def _attempt_id(event: dict[str, Any]) -> str:
    attempt_id = event.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise ContractError(f"{event['type']} requires attempt_id")
    return attempt_id


def _require_payload_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise ContractError(f"payload.{key} must be a non-empty string")
    return value


def _apply_run_created(state: RunState, event: dict[str, Any]) -> None:
    if state.id:
        raise StateTransitionError("run.created may only initialize an empty replay")
    payload = _payload(event)
    state.id = str(event["run_id"])
    state.status = "CREATED"
    state.plan_revision_id = _require_payload_string(payload, "plan_revision_id")
    state.plan_hash = _require_payload_string(payload, "plan_hash")
    state.profile_id = _require_payload_string(payload, "profile_id")
    state.profile_version = _require_payload_string(payload, "profile_version")
    state.correlation_id = str(event["correlation_id"])
    state.created_at = str(event["occurred_at"])
    tasks = payload.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ContractError("run.created payload.tasks must be a non-empty array")
    for raw_task in tasks:
        if not isinstance(raw_task, dict):
            raise ContractError("run.created task must be an object")
        task_id = _require_payload_string(raw_task, "task_id")
        if task_id in state.tasks:
            raise ContractError(f"duplicate task_id: {task_id}")
        dependencies = raw_task.get("dependencies", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(dependency, str) for dependency in dependencies
        ):
            raise ContractError(f"task {task_id} dependencies must be a string array")
        state.tasks[task_id] = TaskState(
            task_id=task_id,
            name=_require_payload_string(raw_task, "name"),
            stage_id=_require_payload_string(raw_task, "stage_id"),
            dependencies=list(dependencies),
        )
    unknown_dependencies = {
        dependency
        for task in state.tasks.values()
        for dependency in task.dependencies
        if dependency not in state.tasks
    }
    if unknown_dependencies:
        raise ContractError(
            "unknown task dependencies: " + ", ".join(sorted(unknown_dependencies))
        )


def _apply_attempt_started(state: RunState, event: dict[str, Any]) -> None:
    payload = _payload(event)
    task_id = _task_id(event)
    attempt_id = _attempt_id(event)
    task = state.require_task(task_id)
    if attempt_id in state.attempts:
        raise ContractError(f"duplicate attempt_id: {attempt_id}")
    attempt_no = payload.get("attempt_no")
    if not isinstance(attempt_no, int) or isinstance(attempt_no, bool) or attempt_no < 1:
        raise ContractError("attempt.started payload.attempt_no must be a positive integer")
    if task.status not in {"PENDING", "READY", "RUNNING", "FAILED"}:
        raise StateTransitionError(
            f"task {task.task_id} cannot start an attempt from {task.status}"
        )
    task.status = "RUNNING"
    task.active_attempt_id = attempt_id
    task.started_at = task.started_at or str(event["occurred_at"])
    task.error = None
    state.attempts[attempt_id] = AttemptState(
        attempt_id=attempt_id,
        task_id=task_id,
        attempt_no=attempt_no,
        status="STARTED",
        started_at=str(event["occurred_at"]),
    )


def _finish_attempt(
    state: RunState,
    event: dict[str, Any],
    status: str,
) -> None:
    payload = _payload(event)
    task_id = _task_id(event)
    attempt_id = _attempt_id(event)
    task = state.require_task(task_id)
    attempt = state.attempts.get(attempt_id)
    if attempt is None:
        raise ContractError(f"unknown attempt_id: {attempt_id}")
    if attempt.task_id != task_id:
        raise ContractError(f"attempt {attempt_id} does not belong to task {task_id}")
    if attempt.status != "STARTED":
        raise StateTransitionError(
            f"attempt {attempt_id} is already terminal: {attempt.status}"
        )
    attempt.status = status
    attempt.ended_at = str(event["occurred_at"])
    duration_ms = payload.get("duration_ms")
    if isinstance(duration_ms, int) and not isinstance(duration_ms, bool) and duration_ms >= 0:
        attempt.duration_ms = duration_ms
    attempt.error = payload.get("error") if isinstance(payload.get("error"), dict) else None
    if task.active_attempt_id == attempt_id:
        task.active_attempt_id = None


def _apply_task_transition(
    state: RunState,
    event: dict[str, Any],
    status: str,
    allowed_from: set[str],
) -> None:
    payload = _payload(event)
    task_id = _task_id(event)
    task = state.require_task(task_id)
    state.set_task_status(task, status, allowed_from)
    if status == "RUNNING":
        task.started_at = task.started_at or str(event["occurred_at"])
        task.ended_at = None
    if status in {"SUCCEEDED", "FAILED", "SKIPPED", "CANCELED"}:
        task.ended_at = str(event["occurred_at"])
    if status == "FAILED":
        task.error = payload.get("error") if isinstance(payload.get("error"), dict) else None
    artifact_ids = payload.get("artifact_ids")
    if isinstance(artifact_ids, list):
        for artifact_id in artifact_ids:
            if isinstance(artifact_id, str) and artifact_id not in task.artifact_ids:
                task.artifact_ids.append(artifact_id)


def _apply_tool_event(state: RunState, event: dict[str, Any]) -> None:
    payload = _payload(event)
    event_type = str(event["type"])
    tool_call_id = _require_payload_string(payload, "tool_call_id")
    if event_type == "tool.started":
        task_id = _task_id(event)
        state.require_task(task_id)
        tool = state.tools.get(tool_call_id)
        if tool is None:
            tool = ToolState(
                tool_call_id=tool_call_id,
                tool_name=_require_payload_string(payload, "tool_name"),
                task_id=task_id,
                attempt_id=event.get("attempt_id"),
            )
            state.tools[tool_call_id] = tool
        tool.status = "RUNNING"
        tool.started_at = str(event["occurred_at"])
        return
    tool = state.tools.get(tool_call_id)
    if tool is None:
        raise ContractError(f"unknown tool_call_id: {tool_call_id}")
    if event_type == "tool.progress":
        progress = payload.get("progress")
        if not isinstance(progress, (int, float)) or isinstance(progress, bool):
            raise ContractError("tool.progress payload.progress must be numeric")
        if not 0 <= progress <= 100:
            raise ContractError("tool.progress must be between 0 and 100")
        tool.progress = float(progress)
    elif event_type == "tool.succeeded":
        tool.status = "SUCCEEDED"
        tool.ended_at = str(event["occurred_at"])
        duration_ms = payload.get("duration_ms")
        if isinstance(duration_ms, int) and not isinstance(duration_ms, bool):
            tool.duration_ms = duration_ms
    elif event_type == "tool.failed":
        tool.status = "FAILED"
        tool.ended_at = str(event["occurred_at"])
        tool.error = payload.get("error") if isinstance(payload.get("error"), dict) else None
    elif event_type == "tool.denied":
        tool.status = "DENIED"
        tool.ended_at = str(event["occurred_at"])
        tool.error = payload.get("error") if isinstance(payload.get("error"), dict) else None


def _apply_artifact_event(state: RunState, event: dict[str, Any]) -> None:
    payload = _payload(event)
    artifact_id = payload.get("artifact_id")
    if not isinstance(artifact_id, str) or not artifact_id:
        raise ContractError(f"{event['type']} requires payload.artifact_id")
    if event["type"] == "artifact.created":
        task_id = _task_id(event)
        task = state.require_task(task_id)
        attempt_id = _attempt_id(event)
        if artifact_id in state.artifacts:
            raise ContractError(f"duplicate artifact_id: {artifact_id}")
        artifact = ArtifactState(
            artifact_id=artifact_id,
            producer_task_id=task_id,
            producer_attempt_id=attempt_id,
            deliverable_id=_require_payload_string(payload, "deliverable_id"),
            schema_id=_require_payload_string(payload, "schema_id"),
            content_hash=_require_payload_string(payload, "content_hash"),
            uri=_require_payload_string(payload, "uri"),
            validation_status="PENDING",
            created_at=str(event["occurred_at"]),
        )
        state.artifacts[artifact_id] = artifact
        if artifact_id not in task.artifact_ids:
            task.artifact_ids.append(artifact_id)
        return
    artifact = state.artifacts.get(artifact_id)
    if artifact is None:
        raise ContractError(f"unknown artifact_id: {artifact_id}")
    if event["type"] == "artifact.validated":
        artifact.validation_status = "VALID"
    elif event["type"] == "artifact.rejected":
        artifact.validation_status = "REJECTED"


def _apply_approval_event(state: RunState, event: dict[str, Any]) -> None:
    payload = _payload(event)
    approval_id = _require_payload_string(payload, "approval_id")
    if event["type"] == "approval.requested":
        task_id = _task_id(event)
        task = state.require_task(task_id)
        if approval_id in state.approvals:
            raise ContractError(f"duplicate approval_id: {approval_id}")
        state.approvals[approval_id] = ApprovalState(
            approval_id=approval_id,
            task_id=task_id,
            status="PENDING",
            requested_at=str(event["occurred_at"]),
            reason=payload.get("reason") if isinstance(payload.get("reason"), str) else None,
        )
        if task.status not in {"PENDING", "WAITING_APPROVAL", "SUCCEEDED"}:
            state.set_task_status(task, "WAITING_APPROVAL", {"RUNNING"})
        return
    approval = state.approvals.get(approval_id)
    if approval is None:
        raise ContractError(f"unknown approval_id: {approval_id}")
    if approval.status != "PENDING":
        raise StateTransitionError(
            f"approval {approval_id} is already terminal: {approval.status}"
        )
    approval.resolved_at = str(event["occurred_at"])
    approval.resolved_by = (
        str(event["actor"].get("id"))
        if isinstance(event.get("actor"), dict)
        else None
    )
    reason = payload.get("reason")
    if isinstance(reason, str):
        approval.reason = reason
    if event["type"] == "approval.granted":
        approval.status = "APPROVED"
        task = state.require_task(approval.task_id)
        if task.status == "WAITING_APPROVAL":
            state.set_task_status(task, "RUNNING", {"WAITING_APPROVAL"})
    elif event["type"] == "approval.rejected":
        approval.status = "REJECTED"
        task = state.require_task(approval.task_id)
        if task.status == "WAITING_APPROVAL":
            state.set_task_status(task, "BLOCKED", {"WAITING_APPROVAL"})
    else:
        raise ContractError(f"unsupported approval event: {event['type']}")


def apply_event(state: RunState, event: dict[str, Any]) -> None:
    event_type = str(event["type"])
    if event_type == "run.created":
        _apply_run_created(state, event)
    elif event_type in RUN_TARGET_TRANSITIONS:
        target, allowed = RUN_TARGET_TRANSITIONS[event_type]
        state.set_run_status(target, allowed)
        if target == "RUNNING":
            state.started_at = state.started_at or str(event["occurred_at"])
            state.ended_at = None
        if target in RUN_TERMINAL_STATES or target == "INTERRUPTED":
            state.ended_at = str(event["occurred_at"])
        if target == "FAILED":
            payload = _payload(event)
            state.error = payload.get("error") if isinstance(payload.get("error"), dict) else None
    elif event_type in TASK_TARGET_TRANSITIONS:
        target, allowed = TASK_TARGET_TRANSITIONS[event_type]
        _apply_task_transition(state, event, target, allowed)
    elif event_type == "attempt.started":
        _apply_attempt_started(state, event)
    elif event_type == "attempt.heartbeat":
        attempt_id = _attempt_id(event)
        attempt = state.attempts.get(attempt_id)
        if attempt is None:
            raise ContractError(f"unknown attempt_id: {attempt_id}")
        attempt.last_heartbeat_at = str(event["occurred_at"])
    elif event_type == "attempt.finished":
        outcome = _payload(event).get("outcome", "succeeded")
        _finish_attempt(state, event, "SUCCEEDED" if outcome == "succeeded" else "FAILED")
    elif event_type == "attempt.failed":
        _finish_attempt(state, event, "FAILED")
    elif event_type == "attempt.timed_out":
        _finish_attempt(state, event, "TIMED_OUT")
    elif event_type == "attempt.abandoned":
        _finish_attempt(state, event, "ABANDONED")
    elif event_type in {"tool.started", "tool.progress", "tool.succeeded", "tool.failed", "tool.denied"}:
        _apply_tool_event(state, event)
    elif event_type in {"artifact.created", "artifact.validated", "artifact.rejected"}:
        _apply_artifact_event(state, event)
    elif event_type in {"approval.requested", "approval.granted", "approval.rejected"}:
        _apply_approval_event(state, event)
    else:
        state.unknown_event_count += 1


def reduce_events(events: Iterable[dict[str, Any]]) -> RunState:
    state = RunState()
    for event in events:
        event_id = str(event["event_id"])
        if event_id in state.applied_event_ids:
            continue
        if not state.id:
            if event["type"] != "run.created":
                raise EventSequenceError("the first applied event must be run.created")
        elif event["run_id"] != state.id:
            raise EventSequenceError(
                f"mixed run_id values: {state.id!r} and {event['run_id']!r}"
            )
        expected_seq = state.last_seq + 1
        if event["seq"] != expected_seq:
            raise EventSequenceError(
                f"event sequence gap: expected {expected_seq}, got {event['seq']}"
            )
        apply_event(state, event)
        state.last_seq = int(event["seq"])
        state.last_event_id = event_id
        state.applied_event_ids.add(event_id)
    return state
