"""校验执行器回执与产物，并为运行账本生成已验证的产物事件。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .sources import ExecutionError

MAX_ARTIFACT_BYTES = 128 * 1024 * 1024
COMMIT = re.compile(r"[0-9a-f]{40}")
IDENTIFIER = re.compile(r"[0-9a-f]{32}")
ATTEMPT_FIELDS = ("run_id", "task_id", "attempt_id")


def _regular_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    )


@contextmanager
def _open_regular(path: Path):
    """校验物理文件和打开的句柄，拒绝链接、重解析点和打开前的文件替换。"""
    if path.resolve(strict=True) != path:
        raise OSError("artifact path was redirected")
    before = path.lstat()
    if not _regular_file(before):
        raise OSError("artifact is not a regular single-link file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not _regular_file(opened) or not os.path.samestat(before, opened) or path.resolve(strict=True) != path:
            raise OSError("artifact changed while opening")
        yield stream


class ArtifactRegistry:
    def __init__(self, root: Path, outputs_root: Path | None = None) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.outputs_root = (outputs_root or (self.root.parent / "execution-outputs")).absolute()

    @staticmethod
    def _require_complete(request: dict, artifacts: Any) -> None:
        expected = {item["deliverable_id"] for item in request["binding"]["outputs"]}
        if not isinstance(artifacts, list) or len(artifacts) != len(expected):
            raise ExecutionError("ARTIFACT_INVALID", "执行器未返回完整的任务交付物。")
        seen = set()
        for artifact in artifacts:
            deliverable = artifact.get("deliverable_id") if isinstance(artifact, dict) else None
            if not isinstance(deliverable, str) or deliverable not in expected or deliverable in seen:
                raise ExecutionError("ARTIFACT_INVALID", "任务交付物 ID 无效或重复。")
            seen.add(deliverable)

    def register(self, request: dict, candidates: Any) -> list[dict]:
        self._require_complete(request, candidates)
        artifacts = []
        try:
            for candidate in candidates:
                artifacts.append(self.register_one(request, candidate))
        except Exception:
            self.discard(artifacts)
            raise
        return artifacts

    def register_one(self, request: dict, candidate: Any) -> dict:
        """暂存一个符合任务绑定的产物，等待该尝试的完成回执。"""
        expected = {item["deliverable_id"]: item["kind"] for item in request["binding"]["outputs"]}
        if not isinstance(candidate, dict):
            raise ExecutionError("ARTIFACT_INVALID", "交付物回执必须是对象。")
        deliverable = candidate.get("deliverable_id")
        kind = candidate.get("kind")
        commit = candidate.get("source_commit")
        if (not isinstance(deliverable, str) or deliverable not in expected
                or expected[deliverable] != kind or not isinstance(commit, str) or not COMMIT.fullmatch(commit)):
            raise ExecutionError("ARTIFACT_INVALID", "交付物 ID、类型或源提交无效。")
        if kind != "source_revision" and commit != request["base_commit"]:
            raise ExecutionError("ARTIFACT_INVALID", "交付物与本次尝试的代码基线不一致。")
        return self._copy_candidate(request, candidate)

    def validate_registered(self, request: dict, artifacts: Any, staged: dict[str, dict]) -> list[dict]:
        """验证尝试提交了全套原始登记回执，以及登记文件的当前摘要。"""
        self._require_complete(request, artifacts)
        if len(artifacts) != len(staged):
            raise ExecutionError("ARTIFACT_INVALID", "交付物回执与本次登记的产物不一致。")
        validated = []
        for ref in artifacts:
            artifact_id = ref.get("artifact_id")
            if (not isinstance(artifact_id, str) or staged.get(artifact_id) != ref
                    or any(ref.get(field) != request[field] for field in ATTEMPT_FIELDS)):
                raise ExecutionError("ARTIFACT_INVALID", "交付物回执与本次登记的产物不一致。")
            self.path(ref)
            validated.append(dict(ref))
        return validated

    def discard(self, refs: list[dict]) -> None:
        """清理调用方确认尚未发布的产物。同一批可重复清理。"""
        for ref in refs:
            path = self._artifact_path(ref)
            if self.root.resolve(strict=True) != self.root:
                raise ExecutionError("ARTIFACT_INVALID", "交付物登记目录发生变化。")
            path.unlink(missing_ok=True)

    def _copy_candidate(self, request: dict, candidate: dict) -> dict:
        raw_path = candidate.get("path")
        if not isinstance(raw_path, str):
            raise ExecutionError("ARTIFACT_INVALID", "交付物缺少文件路径。")
        destination = None
        try:
            source = Path(raw_path).absolute()
            allowed_root = self.outputs_root / request["attempt_id"]
            if (allowed_root.parent != self.outputs_root or allowed_root == self.outputs_root
                    or Path(request["output_dir"]).absolute() != allowed_root
                    or allowed_root.resolve(strict=True) != allowed_root
                    or not source.is_relative_to(allowed_root)):
                raise OSError("invalid artifact path")
            artifact_id = uuid.uuid4().hex
            if self.root.resolve(strict=True) != self.root:
                raise OSError("artifact registry path was redirected")
            target = self.root / artifact_id
            checksum = hashlib.sha256()
            size = 0
            with _open_regular(source) as incoming, target.open("xb") as outgoing:
                destination = target
                for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                    size += len(chunk)
                    if size > MAX_ARTIFACT_BYTES:
                        raise OSError("artifact exceeds limit")
                    checksum.update(chunk)
                    outgoing.write(chunk)
                if not size:
                    raise OSError("empty artifact")
                outgoing.flush()
                os.fsync(outgoing.fileno())
        except (OSError, RuntimeError, ValueError) as exc:
            if destination is not None and self.root.resolve() == self.root:
                destination.unlink(missing_ok=True)
            raise ExecutionError("ARTIFACT_INVALID", "交付物必须是本次输出目录内的非空文件，且符合大小限制。") from exc
        return {
            **{field: request[field] for field in ATTEMPT_FIELDS},
            **{field: candidate[field] for field in ("deliverable_id", "kind", "source_commit")},
            "artifact_id": artifact_id,
            "filename": source.name,
            "sha256": checksum.hexdigest(),
            "size_bytes": size,
        }

    def _artifact_path(self, artifact: dict) -> Path:
        artifact_id = artifact.get("artifact_id")
        if not isinstance(artifact_id, str) or not IDENTIFIER.fullmatch(artifact_id):
            raise ExecutionError("ARTIFACT_INVALID", "交付物标识无效。")
        return self.root / artifact_id

    def path(self, artifact: dict) -> Path:
        path = self._artifact_path(artifact)
        try:
            with _open_regular(path) as stream:
                if os.fstat(stream.fileno()).st_size != artifact["size_bytes"]:
                    raise OSError("artifact size mismatch")
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != artifact["sha256"]:
                raise OSError("artifact checksum mismatch")
            return path
        except (OSError, RuntimeError, ValueError) as exc:
            raise ExecutionError("ARTIFACT_INVALID", "交付物丢失或与已登记的内容摘要不一致。") from exc


def artifact_events(refs: list[dict]) -> list[dict]:
    events = []
    for ref in refs:
        ids = {key: ref[key] for key in ("task_id", "attempt_id")}
        events.extend([
            {
                **ids, "type": "artifact.created",
                "payload": {
                    "artifact_id": ref["artifact_id"], "deliverable_id": ref["deliverable_id"],
                    "schema_id": ref["kind"], "content_hash": f"sha256:{ref['sha256']}",
                    "uri": f"/api/v1/runs/{ref['run_id']}/artifacts/{ref['artifact_id']}",
                    "ref": ref,
                },
            },
            {**ids, "type": "artifact.validated", "payload": {"artifact_id": ref["artifact_id"]}},
        ])
    return events


def mock_execute(request: dict, cancel_event: Any) -> dict:
    if cancel_event.is_set():
        return completed_result(
            request, "ABANDONED", error={"code": "CANCELED_BY_OPERATOR", "message": "运行取消。", "retryable": False}
        )
    candidates = []
    for output in request["binding"]["outputs"]:
        path = Path(request["output_dir"]) / f"{uuid.uuid4().hex}.json"
        path.write_text(json.dumps({"mode": "MOCK", "task_id": request["task_id"], **output}), encoding="utf-8")
        candidates.append({**output, "path": str(path), "source_commit": request["base_commit"]})
    return completed_result(request, "SUCCEEDED", artifacts=candidates)


def completed_result(
    request: dict, status: str, *, error: dict | None = None, artifacts: list[dict] | None = None
) -> dict:
    return {
        **{key: request[key] for key in ("run_id", "task_id", "attempt_id")},
        "status": status, "error": error, "artifacts": artifacts or [],
        "exit_code": 0 if status == "SUCCEEDED" else None, "duration_ms": 0, "usage": None,
    }
