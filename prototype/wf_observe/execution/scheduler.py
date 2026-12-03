"""计划 DAG 的就绪、输入证据与尝试额度规则。"""

from __future__ import annotations

from .artifacts import ArtifactRegistry
from .sources import ExecutionError

CODING_EXECUTOR = "coding.codex"
APPROVAL_EXECUTOR = "human.approval"


def tasks_by_id(snapshot: dict) -> dict[str, dict]:
    return {task["task_id"]: task for task in snapshot["tasks"]}


def next_ready(frozen: dict, snapshot: dict) -> dict | None:
    tasks = tasks_by_id(snapshot)
    for task_id in frozen["ordered_task_ids"]:
        task = tasks[task_id]
        if task["status"] in {"PENDING", "READY"} and all(
            tasks[required]["status"] == "SUCCEEDED" for required in task["dependencies"]
        ):
            return task
    return None


def agent_budget_available(frozen: dict, snapshot: dict, task_id: str) -> bool:
    if frozen["context"]["mode"] != "REAL" or frozen["bindings"][task_id]["executor_id"] != CODING_EXECUTOR:
        return True
    launched = sum(
        frozen["bindings"][attempt["task_id"]]["executor_id"] == CODING_EXECUTOR
        for attempt in snapshot["attempts"]
    )
    return launched < frozen["context"]["max_agent_launches"]


def can_retry(frozen: dict, snapshot: dict, task: dict) -> bool:
    return (
        task["status"] == "FAILED"
        and (task.get("error") or {}).get("retryable") is True
        and task["attempt_count"] < frozen["max_attempts"]
        and agent_budget_available(frozen, snapshot, task["task_id"])
    )


def artifact_refs(history: list[dict], snapshot: dict) -> dict[str, dict]:
    valid_ids = {ref["artifact_id"] for ref in snapshot["artifacts"] if ref["validation_status"] == "VALID"}
    return {
        event["payload"]["artifact_id"]: event["payload"]["ref"]
        for event in history
        if event["type"] == "artifact.created" and event["payload"]["artifact_id"] in valid_ids
    }


def resolve_inputs(
    frozen: dict, task: dict, snapshot: dict, history: list[dict], registry: ArtifactRegistry
) -> tuple[list[dict], str]:
    inputs = []
    tasks = tasks_by_id(snapshot)
    refs = artifact_refs(history, snapshot)
    for item in task.get("inputs", []):
        if item.get("kind") != "task":
            continue
        producer = tasks[item["task_id"]]
        available = [
            refs[artifact_id] for artifact_id in producer["artifact_ids"]
            if artifact_id in refs and refs[artifact_id]["deliverable_id"] == item["deliverable_id"]
        ]
        if producer["status"] != "SUCCEEDED" or len(available) != 1:
            raise ExecutionError("MISSING_INPUT", "下游任务缺少唯一的已验证产物。")
        ref = available[0]
        inputs.append({**ref, "local_path": str(registry.path(ref))})

    baseline = frozen["context"]["base_commit"]
    executor = frozen["bindings"][task["task_id"]]["executor_id"]
    revisions = [ref for ref in inputs if ref["kind"] == "source_revision"]
    if executor in {"delivery.test", APPROVAL_EXECUTOR, "delivery.build"}:
        if len(revisions) != 1:
            raise ExecutionError("MISSING_INPUT", "测试、审批和构建需要一份固定的集成提交。")
        baseline = revisions[0]["source_commit"]
    if any(ref["source_commit"] != baseline for ref in inputs):
        raise ExecutionError("BASE_MISMATCH", "上游交付物的代码版本与任务基线不一致。")
    return inputs, baseline
