from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ContractError(ValueError):
    """Raised when an event cannot be accepted by the frozen contract."""


class StateTransitionError(ContractError):
    """Raised when an event would make an invalid state transition."""


RUN_TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELED"})
TASK_TERMINAL_STATES = frozenset({"SUCCEEDED", "SKIPPED", "CANCELED"})


def _optional_error(payload: dict[str, Any]) -> dict[str, Any] | None:
    error = payload.get("error")
    return dict(error) if isinstance(error, dict) else None


@dataclass(slots=True)
class TaskState:
    task_id: str
    name: str
    stage_id: str
    dependencies: list[str] = field(default_factory=list)
    status: str = "PENDING"
    active_attempt_id: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    artifact_ids: list[str] = field(default_factory=list)
    error: dict[str, Any] | None = None

    def as_dict(self, attempt_count: int) -> dict[str, Any]:
        result: dict[str, Any] = {
            "task_id": self.task_id,
            "name": self.name,
            "stage_id": self.stage_id,
            "status": self.status,
            "dependencies": list(self.dependencies),
            "attempt_count": attempt_count,
            "active_attempt_id": self.active_attempt_id,
            "artifact_ids": list(self.artifact_ids),
        }
        if self.started_at is not None:
            result["started_at"] = self.started_at
        if self.ended_at is not None:
            result["ended_at"] = self.ended_at
        if self.error is not None:
            result["error"] = dict(self.error)
        return result


@dataclass(slots=True)
class AttemptState:
    attempt_id: str
    task_id: str
    attempt_no: int
    status: str
    started_at: str
    last_heartbeat_at: str | None = None
    ended_at: str | None = None
    duration_ms: int | None = None
    error: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "attempt_id": self.attempt_id,
            "task_id": self.task_id,
            "attempt_no": self.attempt_no,
            "status": self.status,
            "started_at": self.started_at,
        }
        if self.last_heartbeat_at is not None:
            result["last_heartbeat_at"] = self.last_heartbeat_at
        if self.ended_at is not None:
            result["ended_at"] = self.ended_at
        if self.duration_ms is not None:
            result["duration_ms"] = self.duration_ms
        if self.error is not None:
            result["error"] = dict(self.error)
        return result


@dataclass(slots=True)
class ToolState:
    tool_call_id: str
    tool_name: str
    task_id: str
    status: str = "REQUESTED"
    attempt_id: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    duration_ms: int | None = None
    progress: float | None = None
    error: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "task_id": self.task_id,
            "status": self.status,
        }
        if self.attempt_id is not None:
            result["attempt_id"] = self.attempt_id
        if self.started_at is not None:
            result["started_at"] = self.started_at
        if self.ended_at is not None:
            result["ended_at"] = self.ended_at
        if self.duration_ms is not None:
            result["duration_ms"] = self.duration_ms
        if self.progress is not None:
            result["progress"] = self.progress
        if self.error is not None:
            result["error"] = dict(self.error)
        return result


@dataclass(slots=True)
class ApprovalState:
    approval_id: str
    task_id: str
    status: str
    requested_at: str
    resolved_at: str | None = None
    resolved_by: str | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "approval_id": self.approval_id,
            "task_id": self.task_id,
            "status": self.status,
            "requested_at": self.requested_at,
        }
        if self.resolved_at is not None:
            result["resolved_at"] = self.resolved_at
        if self.resolved_by is not None:
            result["resolved_by"] = self.resolved_by
        if self.reason is not None:
            result["reason"] = self.reason
        return result


@dataclass(slots=True)
class ArtifactState:
    artifact_id: str
    producer_task_id: str
    producer_attempt_id: str
    deliverable_id: str
    schema_id: str
    content_hash: str
    uri: str
    validation_status: str
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "producer_task_id": self.producer_task_id,
            "producer_attempt_id": self.producer_attempt_id,
            "deliverable_id": self.deliverable_id,
            "schema_id": self.schema_id,
            "content_hash": self.content_hash,
            "uri": self.uri,
            "validation_status": self.validation_status,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class RunState:
    id: str = ""
    status: str = ""
    plan_revision_id: str = ""
    plan_hash: str = ""
    profile_id: str = ""
    profile_version: str = ""
    correlation_id: str = ""
    created_at: str = ""
    started_at: str | None = None
    ended_at: str | None = None
    error: dict[str, Any] | None = None
    last_seq: int = 0
    last_event_id: str = ""
    tasks: dict[str, TaskState] = field(default_factory=dict)
    attempts: dict[str, AttemptState] = field(default_factory=dict)
    tools: dict[str, ToolState] = field(default_factory=dict)
    approvals: dict[str, ApprovalState] = field(default_factory=dict)
    artifacts: dict[str, ArtifactState] = field(default_factory=dict)
    applied_event_ids: set[str] = field(default_factory=set, repr=False)
    unknown_event_count: int = 0

    def require_task(self, task_id: str) -> TaskState:
        task = self.tasks.get(task_id)
        if task is None:
            raise ContractError(f"unknown task_id: {task_id}")
        return task

    def set_run_status(self, status: str, allowed_from: set[str]) -> None:
        if self.status not in allowed_from:
            raise StateTransitionError(
                f"run transition {self.status or '<unset>'} -> {status} is not allowed"
            )
        self.status = status

    def set_task_status(
        self,
        task: TaskState,
        status: str,
        allowed_from: set[str],
    ) -> None:
        if task.status not in allowed_from:
            raise StateTransitionError(
                f"task {task.task_id} transition {task.status} -> {status} is not allowed"
            )
        task.status = status

    def attempts_for(self, task_id: str) -> list[AttemptState]:
        return [attempt for attempt in self.attempts.values() if attempt.task_id == task_id]

    def counters(self) -> dict[str, int]:
        tasks = list(self.tasks.values())
        return {
            "total": len(tasks),
            "pending": sum(task.status == "PENDING" for task in tasks),
            "running": sum(task.status == "RUNNING" for task in tasks),
            "waiting_approval": sum(task.status == "WAITING_APPROVAL" for task in tasks),
            "completed": sum(task.status == "SUCCEEDED" for task in tasks),
            "failed": sum(task.status == "FAILED" for task in tasks),
            "blocked": sum(task.status == "BLOCKED" for task in tasks),
            "retrying": sum(
                task.status in {"READY", "RUNNING", "FAILED"}
                and len(self.attempts_for(task.task_id)) > 1
                for task in tasks
            ),
        }

    def allowed_actions(self) -> list[str]:
        if self.status in {"CREATED", "QUEUED"}:
            actions = ["start", "cancel"]
        elif self.status == "RUNNING":
            actions = ["pause", "cancel"]
        elif self.status == "PAUSED":
            actions = ["resume", "cancel"]
        else:
            actions = []
        if self.status in {"RUNNING", "PAUSED"} and any(
            task.status in {"FAILED", "BLOCKED"} for task in self.tasks.values()
        ):
            actions.append("retry_task")
        if any(approval.status == "PENDING" for approval in self.approvals.values()):
            actions.extend(["approve", "reject"])
        return actions

    def as_snapshot(self) -> dict[str, Any]:
        run: dict[str, Any] = {
            "id": self.id,
            "status": self.status,
            "snapshot_seq": self.last_seq,
            "last_event_id": self.last_event_id,
            "plan_revision_id": self.plan_revision_id,
            "plan_hash": self.plan_hash,
            "profile_id": self.profile_id,
            "profile_version": self.profile_version,
            "correlation_id": self.correlation_id,
            "created_at": self.created_at,
        }
        if self.started_at is not None:
            run["started_at"] = self.started_at
        if self.ended_at is not None:
            run["ended_at"] = self.ended_at
        if self.error is not None:
            run["error"] = dict(self.error)
        return {
            "schema_version": "1.0",
            "run": run,
            "tasks": [
                task.as_dict(len(self.attempts_for(task.task_id)))
                for task in self.tasks.values()
            ],
            "attempts": [attempt.as_dict() for attempt in self.attempts.values()],
            "tools": [tool.as_dict() for tool in self.tools.values()],
            "approvals": [approval.as_dict() for approval in self.approvals.values()],
            "artifacts": [artifact.as_dict() for artifact in self.artifacts.values()],
            "counters": self.counters(),
            "allowed_actions": self.allowed_actions(),
        }
