"""把冻结计划派发给执行器，并在同一本账本中处理控制指令和回执。"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..runtime import RunNotFound, RunStore, summarize_run
from .artifacts import ArtifactRegistry, artifact_events, completed_result, mock_execute
from .journal import ExecutionJournal
from .scheduler import (
    APPROVAL_EXECUTOR,
    CODING_EXECUTOR,
    agent_budget_available,
    artifact_refs,
    can_retry,
    next_ready,
    resolve_inputs,
    tasks_by_id,
)
from .sources import ExecutionError, SourceResolver

Handler = Callable[[dict, threading.Event], dict]
DeliveryHandler = Callable[[dict], dict]
MAX_ACTIVE_PROCESSES = 2


@dataclass(slots=True)
class ActiveAttempt:
    request: dict
    signal: threading.Event = field(default_factory=threading.Event)
    staged: dict[str, dict] = field(default_factory=dict)

LOG = logging.getLogger(__name__)
FINISH_EVENT = {
    "SUCCEEDED": "attempt.finished",
    "FAILED": "attempt.failed",
    "TIMED_OUT": "attempt.timed_out",
    "ABANDONED": "attempt.abandoned",
}


def issue(code: str, message: str, retryable: bool = False) -> dict:
    return {"code": code, "message": message, "retryable": retryable}


def draft(event_type: str, payload: dict | None = None, **fields: str) -> dict:
    return {"type": event_type, "payload": payload or {}, **fields}


def required_key(key: str | None) -> str:
    if not isinstance(key, str) or not key.strip() or len(key) > 128 or not key.isprintable():
        raise ExecutionError("INVALID_REQUEST", "请提供有效的 Idempotency-Key。", status=400)
    return key


class ExecutionService:
    def __init__(
        self,
        data_dir: str | Path,
        config: dict,
        *,
        resolver: SourceResolver | None = None,
        handlers: dict[str, DeliveryHandler] | None = None,
        mock_handler: Handler = mock_execute,
        coding_handler: Handler | None = None,
    ) -> None:
        data_path = Path(data_dir).resolve()
        self.config = config
        self.resolver = resolver if resolver is not None else SourceResolver(config)
        self.output_root = data_path / "execution-outputs"
        self.workspace_root = data_path / "execution-worktrees"
        self.handlers = dict(handlers or {})
        self.mock_handler = mock_handler
        self.coding_handler = coding_handler or self._code
        self._lock = threading.RLock()
        self._active: dict[tuple[str, str], ActiveAttempt] = {}
        self._closed = False

        data_path.mkdir(parents=True, exist_ok=True)
        self._writer = sqlite3.connect(data_path / "execution-owner.sqlite3", timeout=0, check_same_thread=False)
        try:
            # 恢复前取得独占的 OS 级 SQLite 文件锁。进程退出时锁会释放。
            self._writer.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            self._writer.close()
            if exc.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise ExecutionError("EXECUTION_ALREADY_RUNNING", "该数据目录已有运行服务。", status=409) from exc
            raise
        try:
            self.journal = ExecutionJournal(data_path)
            self.registry = ArtifactRegistry(data_path / "execution-artifacts")
            self._recover()
            self._pool = ThreadPoolExecutor(max_workers=MAX_ACTIVE_PROCESSES, thread_name_prefix="wf-attempt")
        except BaseException:
            self._writer.close()
            raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for attempt in self._active.values():
                attempt.signal.set()
        try:
            self._pool.shutdown(wait=True)
        finally:
            self._writer.close()

    def _check_handlers(self, frozen: dict) -> None:
        if frozen["context"]["mode"] != "REAL":
            return
        missing = sorted({
            binding["executor_id"] for binding in frozen["bindings"].values()
            if binding["executor_id"] not in self.handlers
            and binding["executor_id"] not in {CODING_EXECUTOR, APPROVAL_EXECUTOR}
        })
        if missing:
            raise ExecutionError("EXECUTOR_UNAVAILABLE", f"尚未登记执行器：{', '.join(missing)}。")

    def _active_attempt(self, run_id: str, task_id: str, attempt_id: str) -> ActiveAttempt:
        attempt = self._active.get((run_id, task_id))
        if attempt is None or attempt.request["attempt_id"] != attempt_id:
            raise ExecutionError("ACTION_NOT_ALLOWED", "该尝试已经结束。", status=409)
        return attempt

    def attempt_cancellation(self, run_id: str, task_id: str, attempt_id: str) -> threading.Event:
        """供注册的 D 执行器检查本次尝试的取消通知。"""
        with self._lock:
            return self._active_attempt(run_id, task_id, attempt_id).signal

    def register_artifact(
        self, run_id: str, task_id: str, attempt_id: str, deliverable_id: str,
        kind: str, local_path: str | Path, source_commit: str,
    ) -> dict:
        """给 D 的 execute(request) 登记产物。仅成功回执能发布已登记的文件。"""
        with self._lock:
            attempt = self._active_attempt(run_id, task_id, attempt_id)
            if attempt.signal.is_set():
                raise ExecutionError("ACTION_NOT_ALLOWED", "已经收到取消信号。", status=409)
            if any(ref["deliverable_id"] == deliverable_id for ref in attempt.staged.values()):
                raise ExecutionError("ARTIFACT_INVALID", "本次尝试已登记该交付物。")
            ref = self.registry.register_one(attempt.request, {
                "deliverable_id": deliverable_id, "kind": kind,
                "path": str(local_path), "source_commit": source_commit,
            })
            attempt.staged[ref["artifact_id"]] = ref
            return dict(ref)

    def exists(self, run_id: str) -> bool:
        return self.journal.exists(run_id)

    def events(self, run_id: str, after_seq: int = 0, limit: int = 500) -> list[dict]:
        return self.journal.events(run_id, after_seq=after_seq, limit=limit)

    def report(self, run_id: str) -> dict:
        return RunStore.report_events(self.journal.history(run_id))

    def list_runs(self) -> list[dict]:
        return [summarize_run(self.journal.snapshot(run_id)) for run_id in self.journal.ids()]

    def snapshot(self, run_id: str, at_seq: int | None = None) -> dict:
        snapshot = self.journal.snapshot(run_id, at_seq=at_seq)
        if at_seq is not None:
            snapshot["allowed_actions"] = []
        else:
            run_actions, task_actions = self._actions(self.journal.frozen(run_id), snapshot)
            task_options = {action for options in task_actions.values() for action in options}
            snapshot["allowed_actions"] = run_actions + [
                display for action, display in (("retry", "retry_task"), ("approve", "approve"), ("reject", "reject"))
                if action in task_options
            ]
        return snapshot

    def context(self, run_id: str) -> dict:
        frozen = self.journal.frozen(run_id)
        snapshot = self.journal.snapshot(run_id)
        _, task_actions = self._actions(frozen, snapshot)
        return {**frozen["context"], "task_actions": task_actions}

    def artifact(self, run_id: str, artifact_id: str) -> tuple[dict, bytes]:
        snapshot = self.journal.snapshot(run_id)
        ref = artifact_refs(self.journal.history(run_id), snapshot).get(artifact_id)
        if ref is None:
            raise RunNotFound("unknown or unvalidated artifact")
        path = self.registry.path(ref)
        data = path.read_bytes()
        # 核对实际将要发出的字节，避免校验后文件被替换。
        if len(data) != ref["size_bytes"] or hashlib.sha256(data).hexdigest() != ref["sha256"]:
            raise ExecutionError("ARTIFACT_INVALID", "交付物摘要不匹配。", status=409)
        return ref, data

    def create_run(self, request: dict, key: str | None) -> dict:
        key = required_key(key)
        cached = self.journal.replay_command("create", key, request)
        if cached is not None:
            return cached
        frozen = self.resolver.resolve(request)
        self._check_handlers(frozen)
        with self._lock:
            snapshot, created = self.journal.create_run(frozen, key=key, request=request)
            if created:
                self._advance(snapshot["run"]["id"])
            return snapshot

    def act(self, run_id: str, request: dict, key: str | None, *, task_id: str | None = None) -> dict:
        key = required_key(key)
        scope = f"{run_id}/tasks/{task_id}" if task_id is not None else f"{run_id}/actions"
        with self._lock:
            cached = self.journal.replay_command(scope, key, request)
            if cached is not None:
                return cached
            snapshot = self.journal.snapshot(run_id)
            frozen = self.journal.frozen(run_id)
            seq = request.get("expected_seq")
            if type(seq) is not int or seq < 1:
                raise ExecutionError("INVALID_REQUEST", "expected_seq 必须是有效事件序号。", status=400)
            if seq != snapshot["run"]["snapshot_seq"]:
                raise ExecutionError("STALE_SNAPSHOT", "状态已经变化，请刷新后重试。", status=409)
            action = request.get("action")
            reason = request.get("reason", "")
            if not isinstance(action, str) or not isinstance(reason, str) or len(reason) > 1000:
                raise ExecutionError("INVALID_REQUEST", "action 或 reason 无效。", status=400)
            run_actions, task_actions = self._actions(frozen, snapshot)
            available = run_actions if task_id is None else task_actions.get(task_id, [])
            if action not in available:
                raise ExecutionError("ACTION_NOT_ALLOWED", "当前状态不允许该操作。", status=409)
            if task_id is None:
                if action == "resume":
                    self._check_handlers(frozen)
                    event_type = "run.started" if snapshot["run"]["status"] == "INTERRUPTED" else "run.resumed"
                else:
                    event_type = {"pause": "run.paused", "cancel": "run.canceling"}[action]
                events = [draft(event_type, {"reason": reason})]
            elif action == "retry":
                events = [draft("task.ready", {"reason": reason}, task_id=task_id)]
            else:
                events = self._decide_approval(run_id, frozen, snapshot, task_id, action, request)
            # 操作人与审批记录绑定实际发起者，HTTP 客户端不能覆盖身份。
            events[0]["actor"] = {"kind": "user", "id": "local-user"}
            saved = self.journal.append_events(run_id, seq, events, command=(scope, key, request))
            if action == "cancel":
                for (active_run, _), attempt in self._active.items():
                    if active_run == run_id:
                        attempt.signal.set()
            self._advance(run_id)
            return saved

    def _actions(self, frozen: dict, snapshot: dict) -> tuple[list[str], dict[str, list[str]]]:
        status = snapshot["run"]["status"]
        run_actions = {
            "RUNNING": ["pause", "cancel"],
            "PAUSED": ["resume", "cancel"],
            "INTERRUPTED": ["resume", "cancel"],
        }.get(status, [])
        task_actions = {}
        if status in {"RUNNING", "PAUSED"}:
            for task in snapshot["tasks"]:
                if can_retry(frozen, snapshot, task):
                    task_actions[task["task_id"]] = ["retry"]
        if status == "RUNNING":
            for approval in snapshot["approvals"]:
                if approval["status"] == "PENDING":
                    task_actions[approval["task_id"]] = ["approve", "reject"]
        return run_actions, task_actions

    def _decide_approval(self, run_id: str, frozen: dict, snapshot: dict, task_id: str, action: str, body: dict) -> list[dict]:
        if not body.get("reason", "").strip():
            raise ExecutionError("INVALID_REQUEST", "审批决定需要填写理由。", status=400)
        approval = next(
            (item for item in snapshot["approvals"]
             if item["task_id"] == task_id and item["status"] == "PENDING"
             and item["approval_id"] == body.get("approval_id")),
            None,
        )
        if approval is None:
            raise ExecutionError("ACTION_NOT_ALLOWED", "审批记录已经失效。", status=409)
        task = tasks_by_id(snapshot)[task_id]
        history = self.journal.history(run_id)
        detail = next(
            e["payload"] for e in history
            if e["type"] == "approval.requested" and e["payload"]["approval_id"] == approval["approval_id"]
        )
        attempted = next(item for item in snapshot["attempts"] if item["attempt_id"] == task["active_attempt_id"])
        request = self._prepare(run_id, frozen, snapshot, task, attempted["attempt_id"], attempted["attempt_no"])
        evidence = self._approval_evidence(request)
        if any(evidence[key] != detail.get(key) for key in evidence):
            raise ExecutionError("ACTION_NOT_ALLOWED", "审批范围内的测试证据或提交已变化。", status=409)
        decision = {
            "approval_id": approval["approval_id"], "reason": body.get("reason", ""),
            **evidence,
        }
        decide_type = "approval.granted" if action == "approve" else "approval.rejected"
        events = [draft(decide_type, decision, task_id=task_id)]
        if action == "reject":
            events.append(draft("attempt.failed", {"error": issue("APPROVAL_REJECTED", "用户驳回了构建。")},
                                task_id=task_id, attempt_id=request["attempt_id"]))
            return events
        path = Path(request["output_dir"]) / "approval.json"
        path.write_text(json.dumps({**decision, "actor_id": "local-user"}), encoding="utf-8")
        candidates = [
            {**item, "path": str(path), "source_commit": request["base_commit"]}
            for item in request["binding"]["outputs"]
        ]
        accepted = self.registry.register(request, candidates)
        return [*events, *self._success_events(request, completed_result(request, "SUCCEEDED"), accepted)]

    @staticmethod
    def _approval_evidence(request: dict) -> dict:
        tested = next((item for item in request["inputs"] if item["kind"] == "test_report"), None)
        if tested is None:
            raise ExecutionError("MISSING_INPUT", "审批需要已验证的测试报告。")
        return {
            "source_commit": request["base_commit"], "test_report_artifact_id": tested["artifact_id"],
            "test_report_sha256": tested["sha256"],
        }

    def _prepare(
        self, run_id: str, frozen: dict, snapshot: dict, task_view: dict, attempt_id: str, attempt_no: int
    ) -> dict:
        task_id = task_view["task_id"]
        task = next(item for item in frozen["tasks"] if item["task_id"] == task_id)
        inputs, base = resolve_inputs(frozen, task, snapshot, self.journal.history(run_id), self.registry)
        binding = frozen["bindings"][task_id]
        target = frozen["context"]["target_id"]
        output_dir = self.output_root / attempt_id
        output_dir.mkdir(parents=True, exist_ok=True)
        if binding["executor_id"] == "delivery.build":
            self._validate_release(frozen, inputs)
        stage_timeout = {
            "delivery.integrate": 300, "delivery.test": 300, "delivery.build": 600,
        }.get(binding["executor_id"], 600)
        requirement_ids = {
            *task.get("source_requirement_ids", []),
            *(item["requirement_id"] for item in task.get("inputs", []) if item["kind"] == "spec"),
        }
        frozen_requirements = frozen["source"].get("spec", {}).get("content", {}).get("requirements", [])
        return {
            "run_id": run_id, "task_id": task_id, "attempt_id": attempt_id, "attempt_no": attempt_no,
            "spec_context": [item for item in frozen_requirements if item.get("id") in requirement_ids],
            "executor_id": binding["executor_id"], "target_id": target, "base_commit": base,
            "task": task, "binding": binding, "inputs": inputs,
            "workspace_dir": str(self.workspace_root / attempt_id), "output_dir": str(output_dir),
            "timeout_seconds": min(frozen["timeout_seconds"], stage_timeout),
        }

    @staticmethod
    def _validate_release(frozen: dict, inputs: list[dict]) -> None:
        if not frozen["context"].get("approval_required"):
            return
        tested = next((item for item in inputs if item["kind"] == "test_report"), None)
        approved = next((item for item in inputs if item["kind"] == "approval_record"), None)
        if tested is None or approved is None:
            raise ExecutionError("MISSING_INPUT", "构建需要测试报告和同一版本的批准记录。")
        try:
            evidence = json.loads(Path(approved["local_path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ExecutionError("ARTIFACT_INVALID", "批准记录无法读取。") from exc
        if (not isinstance(evidence, dict) or evidence.get("source_commit") != tested["source_commit"]
                or evidence.get("test_report_artifact_id") != tested["artifact_id"]
                or evidence.get("test_report_sha256") != tested["sha256"]):
            raise ExecutionError("BASE_MISMATCH", "批准记录和当前测试报告不在同一个版本。")

    def _advance(self, run_id: str) -> None:
        if self._closed:
            return
        frozen = self.journal.frozen(run_id)
        while True:
            snapshot = self.journal.snapshot(run_id)
            seq = snapshot["run"]["snapshot_seq"]
            status = snapshot["run"]["status"]
            running = sum(active_run == run_id for active_run, _ in self._active)
            if status == "CANCELING" and not running:
                self.journal.append_events(run_id, seq, self._stop_events(snapshot))
                return
            if status != "RUNNING":
                return
            failure = self._failure(frozen, snapshot)
            if failure:
                if not running:
                    self.journal.append_events(run_id, seq, self._stop_events(snapshot, failure=failure))
                return
            if all(task["status"] == "SUCCEEDED" for task in snapshot["tasks"]):
                self.journal.append_events(run_id, seq, [draft("run.succeeded")])
                return
            if running >= frozen["max_concurrency"] or len(self._active) >= MAX_ACTIVE_PROCESSES:
                return
            task = next_ready(frozen, snapshot)
            if task is None:
                return
            self._launch(run_id, frozen, snapshot, task)

    def _launch(self, run_id: str, frozen: dict, snapshot: dict, task: dict) -> None:
        task_id = task["task_id"]
        seq = snapshot["run"]["snapshot_seq"]
        events = []
        if task["status"] == "PENDING":
            events.append(draft("task.ready", task_id=task_id))
        events.append(draft("task.started", task_id=task_id))
        attempt_id = uuid.uuid4().hex
        attempt_no = task["attempt_count"] + 1
        try:
            if not agent_budget_available(frozen, snapshot, task_id):
                raise ExecutionError("BUDGET_EXCEEDED", "本次运行的编程 Agent 启动额度已用完。")
            request = self._prepare(run_id, frozen, snapshot, task, attempt_id, attempt_no)
            executor_id = request["executor_id"]
            if (frozen["context"]["mode"] == "REAL" and executor_id not in {CODING_EXECUTOR, APPROVAL_EXECUTOR}
                    and executor_id not in self.handlers):
                raise ExecutionError("EXECUTOR_UNAVAILABLE", "任务的执行器当前未登记。")
            events.append(draft("attempt.started", {"attempt_no": attempt_no, "executor_id": executor_id},
                                task_id=task_id, attempt_id=attempt_id))
            if executor_id == APPROVAL_EXECUTOR:
                evidence = self._approval_evidence(request)
                events.append(draft("approval.requested", {"approval_id": uuid.uuid4().hex, **evidence}, task_id=task_id))
        except (ExecutionError, OSError) as exc:
            error = issue(exc.code, str(exc), exc.retryable) if isinstance(exc, ExecutionError) else issue(
                "WORKSPACE_UNAVAILABLE", "无法准备本次尝试的输出目录。")
            started = [item for item in events if item["type"] != "attempt.started"]
            self.journal.append_events(run_id, seq, [*started, draft("task.failed", {"error": error}, task_id=task_id)])
            return
        self.journal.append_events(run_id, seq, events)
        if executor_id != APPROVAL_EXECUTOR:
            attempt = ActiveAttempt(request)
            self._active[(run_id, task_id)] = attempt
            self._pool.submit(self._worker, attempt, frozen["context"]["mode"])

    @staticmethod
    def _failure(frozen: dict, snapshot: dict) -> dict | None:
        if any(approval["status"] == "REJECTED" for approval in snapshot["approvals"]):
            return issue("APPROVAL_REJECTED", "用户驳回了构建。")
        for task in snapshot["tasks"]:
            if task["status"] == "FAILED" and not can_retry(frozen, snapshot, task):
                error = task.get("error") or issue("TASK_FAILED", "任务执行失败。")
                if error.get("retryable"):
                    return issue("BUDGET_EXCEEDED", "失败任务已达到尝试或运行额度。")
                return error
        return None

    def _worker(self, attempt: ActiveAttempt, mode: str) -> None:
        request, signal = attempt.request, attempt.signal
        executor_id = request["executor_id"]
        registered_delivery = mode == "REAL" and executor_id != CODING_EXECUTOR
        try:
            if signal.is_set():
                result = completed_result(request, "ABANDONED", error=issue("CANCELED_BY_OPERATOR", "运行被取消。"))
            else:
                # 执行器可以使用请求里的产物路径，冻结的绑定由运行服务保有。
                handler_request = copy.deepcopy(request)
                if mode == "MOCK":
                    result = self.mock_handler(handler_request, signal)
                elif registered_delivery:
                    result = self.handlers[executor_id](handler_request)
                else:
                    result = self.coding_handler(handler_request, signal)
        except Exception:
            LOG.warning("Executor failed for attempt %s", request["attempt_id"])
            result = completed_result(request, "FAILED", error=issue("EXECUTOR_ERROR", "执行器调用失败。"))
        run_id, task_id = request["run_id"], request["task_id"]
        with self._lock:
            self._active.pop((run_id, task_id), None)
            snapshot = self.journal.snapshot(run_id)
            current = tasks_by_id(snapshot)[task_id]
            if current.get("active_attempt_id") != request["attempt_id"]:
                self.registry.discard(list(attempt.staged.values()))
                self._wake_waiting_runs(run_id)
                return
            if snapshot["run"]["status"] == "CANCELING" or self._closed:
                result = completed_result(
                    request, "ABANDONED",
                    error=issue("CANCELED_BY_OPERATOR", "运行被取消。") if not self._closed
                    else issue("WORKSPACE_INTERRUPTED", "执行服务已停止。", True),
                )
            staged = attempt.staged if registered_delivery else None
            events = self._result_events(request, result, snapshot["run"]["status"], staged)
            published = {event["payload"]["artifact_id"] for event in events if event["type"] == "artifact.created"}
            try:
                self.journal.append_events(run_id, snapshot["run"]["snapshot_seq"], events)
            except (OSError, sqlite3.Error):
                LOG.exception("Could not commit attempt %s", request["attempt_id"])
                # 该结果未取得事务回执，下次进程恢复按中断处理。
                self.registry.discard([event["payload"]["ref"] for event in events if event["type"] == "artifact.created"])
            else:
                self.registry.discard([ref for ref in attempt.staged.values() if ref["artifact_id"] not in published])
                self._wake_waiting_runs(run_id)

    def _wake_waiting_runs(self, run_id: str) -> None:
        # 释放全局槽后优先给其他队列中的 Run 一个派发机会。
        for waiting_id in self.journal.ids():
            if waiting_id != run_id:
                self._advance(waiting_id)
        self._advance(run_id)

    def _result_events(
        self, request: dict, result: object, run_status: str, staged: dict[str, dict] | None
    ) -> list[dict]:
        ids = {key: request[key] for key in ("task_id", "attempt_id")}
        try:
            if (not isinstance(result, dict) or not isinstance(result.get("status"), str)
                    or result["status"] not in FINISH_EVENT
                    or any(result.get(key) != request[key] for key in ("run_id", "task_id", "attempt_id"))):
                raise ExecutionError("INVALID_RESULT", "执行结果与领取的尝试不匹配。")
            if result["status"] == "SUCCEEDED":
                if result.get("exit_code") != 0:
                    raise ExecutionError("INVALID_RESULT", "成功回执必须有成功的退出结果。")
                accepted = (self.registry.register(request, result.get("artifacts")) if staged is None else
                            self.registry.validate_registered(request, result.get("artifacts"), staged))
                return self._success_events(request, result, accepted)
            detail = result.get("error")
            if not isinstance(detail, dict) or not isinstance(detail.get("code"), str) or not isinstance(detail.get("message"), str):
                raise ExecutionError("INVALID_RESULT", "失败回执缺少错误信息。")
            status = result["status"]
            error = issue(detail["code"][:80], detail["message"][:500], detail.get("retryable") is True)
        except ExecutionError as exc:
            status = "FAILED"
            error = issue(exc.code, str(exc), exc.retryable)
        payload = {**self._result_metrics(result, request), "error": error}
        task_event = "task.canceled" if run_status == "CANCELING" else "task.failed"
        return [draft(FINISH_EVENT[status], payload, **ids), draft(task_event, {"error": error}, task_id=ids["task_id"])]

    @staticmethod
    def _result_metrics(result: object, request: dict) -> dict:
        if not isinstance(result, dict):
            return {"duration_ms": 0, "exit_code": None, "usage": None}
        duration = result.get("duration_ms")
        exit_code = result.get("exit_code")
        usage = result.get("usage")
        counters = {
            key: value for key, value in usage.items()
            if key in {"input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens"}
            and type(value) is int and value >= 0
        } if isinstance(usage, dict) else {}
        checks = []
        attempted_checks = result.get("checks")
        if isinstance(attempted_checks, list):
            allowed = set(request["binding"]["check_ids"])
            for check in attempted_checks:
                if (isinstance(check, dict) and isinstance(check.get("check_id"), str)
                        and check["check_id"] in allowed and type(check.get("exit_code")) is int
                        and type(check.get("duration_ms")) is int and check["duration_ms"] >= 0):
                    checks.append({key: check[key] for key in ("check_id", "exit_code", "duration_ms")})
        return {
            "duration_ms": duration if type(duration) is int and duration >= 0 else 0,
            "exit_code": exit_code if type(exit_code) is int else None, "usage": counters or None,
            "checks": checks,
        }

    def _success_events(self, request: dict, result: dict, refs: list[dict]) -> list[dict]:
        return [
            draft("attempt.finished", {**self._result_metrics(result, request), "outcome": "succeeded"},
                  task_id=request["task_id"], attempt_id=request["attempt_id"]),
            *artifact_events(refs),
            draft("task.succeeded", {"artifact_ids": [ref["artifact_id"] for ref in refs]}, task_id=request["task_id"]),
        ]

    def _code(self, request: dict, signal: threading.Event) -> dict:
        from .coding_adapter import execute_coding

        return execute_coding(
            request, target=self.config["targets"][request["target_id"]],
            workspace_root=self.workspace_root, cancel_event=signal,
        )

    @staticmethod
    def _stop_events(snapshot: dict, *, failure: dict | None = None) -> list[dict]:
        error = failure or issue("CANCELED_BY_OPERATOR", "运行被取消。")
        events = [
            draft("attempt.abandoned", {"error": error}, task_id=attempt["task_id"], attempt_id=attempt["attempt_id"])
            for attempt in snapshot["attempts"] if attempt["status"] == "STARTED"
        ]
        events.extend(
            draft("task.blocked" if failure else "task.canceled", {"error": error}, task_id=task["task_id"])
            for task in snapshot["tasks"] if task["status"] in {"PENDING", "READY", "RUNNING", "WAITING_APPROVAL"}
        )
        for approval in snapshot["approvals"]:
            if approval["status"] == "PENDING":
                events.append(draft("approval.rejected", {"approval_id": approval["approval_id"], "reason": error["message"]},
                                    task_id=approval["task_id"]))
        return [*events, draft("run.failed", {"error": error}) if failure else draft("run.canceled")]

    def _recover(self) -> None:
        # 核对已落库的尝试。没有事务回执的工作只标记中断，等待显式恢复或重试。
        error = issue("WORKSPACE_INTERRUPTED", "重启时没有收到此尝试的完成回执。", True)
        for run_id in self.journal.ids():
            snapshot = self.journal.snapshot(run_id)
            status = snapshot["run"]["status"]
            if status == "CANCELING":
                self.journal.append_events(run_id, snapshot["run"]["snapshot_seq"], self._stop_events(snapshot))
            elif status in {"RUNNING", "PAUSED"}:
                events = [draft("run.interrupted", {"reason": "execution service restarted"})]
                tasks = tasks_by_id(snapshot)
                for attempt in snapshot["attempts"]:
                    task_id = attempt["task_id"]
                    if attempt["status"] == "STARTED" and tasks[task_id]["status"] != "WAITING_APPROVAL":
                        events += [
                            draft("attempt.abandoned", {"error": error}, task_id=task_id, attempt_id=attempt["attempt_id"]),
                            draft("task.failed", {"error": error}, task_id=task_id),
                        ]
                self.journal.append_events(run_id, snapshot["run"]["snapshot_seq"], events)
