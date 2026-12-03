"""计划驱动运行的本地事件账本，复用现有 RunEvent 和 RunSnapshot 投影。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from ..event_log import validate_event
from ..reducer import EventSequenceError, reduce_events


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    frozen TEXT NOT NULL,
    snapshot_seq INTEGER NOT NULL,
    snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    seq INTEGER NOT NULL,
    event_id TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS receipts (
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    request TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    PRIMARY KEY (scope, key)
);
"""


def _encode(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


class JournalConflict(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ExecutionJournal:
    """将冻结输入、事件、快照和命令回执一起提交到 SQLite。"""

    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self._path = data_dir / "execution.sqlite3"
        with closing(self._connect()) as connection:
            connection.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @staticmethod
    def _run(connection: sqlite3.Connection, run_id: str) -> sqlite3.Row:
        row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            from ..runtime import RunNotFound

            raise RunNotFound(run_id)
        return row

    def exists(self, run_id: str) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            return row is not None

    def ids(self) -> list[str]:
        with closing(self._connect()) as connection:
            return [row[0] for row in connection.execute("SELECT run_id FROM runs ORDER BY run_id")]

    def frozen(self, run_id: str) -> dict[str, Any]:
        with closing(self._connect()) as connection:
            return json.loads(self._run(connection, run_id)["frozen"])

    def snapshot(self, run_id: str, at_seq: int | None = None) -> dict[str, Any]:
        with closing(self._connect()) as connection:
            row = self._run(connection, run_id)
            if at_seq is None or at_seq >= row["snapshot_seq"]:
                return json.loads(row["snapshot"])
            events = self._read_events(connection, run_id, through_seq=max(1, at_seq))
            return reduce_events(events).as_snapshot()

    @staticmethod
    def _read_events(
        connection: sqlite3.Connection,
        run_id: str,
        *,
        after_seq: int = 0,
        through_seq: int | None = None,
        limit: int = -1,
    ) -> list[dict[str, Any]]:
        rows = connection.execute(
            """SELECT body FROM events
               WHERE run_id = ? AND seq > ? AND (? IS NULL OR seq <= ?)
               ORDER BY seq LIMIT ?""",
            (run_id, after_seq, through_seq, through_seq, limit),
        )
        return [json.loads(row["body"]) for row in rows]

    def history(self, run_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            self._run(connection, run_id)
            return self._read_events(connection, run_id)

    def events(self, run_id: str, after_seq: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            row = self._run(connection, run_id)
            if after_seq >= row["snapshot_seq"]:
                return []
            return self._read_events(
                connection, run_id, after_seq=max(0, after_seq), limit=max(1, min(limit, 5000))
            )

    @staticmethod
    def _replay_command(
        connection: sqlite3.Connection, scope: str, key: str, request: dict[str, Any]
    ) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT request, snapshot FROM receipts WHERE scope = ? AND key = ?", (scope, key)
        ).fetchone()
        if row is None:
            return None
        if row["request"] != _encode(request):
            raise JournalConflict(
                "IDEMPOTENCY_CONFLICT", "idempotency key already used with a different request"
            )
        return json.loads(row["snapshot"])

    def replay_command(self, scope: str, key: str, request: dict[str, Any]) -> dict[str, Any] | None:
        with closing(self._connect()) as connection:
            return self._replay_command(connection, scope, key, request)

    @staticmethod
    def _remember_command(
        connection: sqlite3.Connection,
        scope: str,
        key: str,
        request: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> None:
        connection.execute(
            "INSERT INTO receipts (scope, key, request, snapshot) VALUES (?, ?, ?, ?)",
            (scope, key, _encode(request), _encode(snapshot)),
        )

    @staticmethod
    def _event(
        run_id: str,
        correlation_id: str,
        seq: int,
        draft: dict[str, Any],
        previous: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from ..runtime import now_iso

        # 替补重复草稿未提供的账本字段，比较时保留显式传入的值。
        assigned = previous
        if assigned is None:
            now = now_iso()
            assigned = {"seq": seq, "occurred_at": now, "recorded_at": now}
        event = {
            "schema_version": "1.0",
            "event_id": draft.get("event_id") or str(uuid.uuid4()),
            "run_id": run_id,
            "seq": draft.get("seq", assigned["seq"]),
            "type": draft["type"],
            "occurred_at": draft.get("occurred_at", assigned["occurred_at"]),
            "recorded_at": draft.get("recorded_at", assigned["recorded_at"]),
            "correlation_id": correlation_id,
            "actor": draft.get("actor", {"kind": "runtime", "id": "executor-local-1"}),
            "severity": draft.get("severity", "info"),
            "payload": draft["payload"],
        }
        for field in ("task_id", "attempt_id"):
            if draft.get(field) is not None:
                event[field] = draft[field]
        return validate_event(event)

    @staticmethod
    def _insert_event(connection: sqlite3.Connection, event: dict[str, Any]) -> None:
        connection.execute(
            "INSERT INTO events (run_id, seq, event_id, body) VALUES (?, ?, ?, ?)",
            (event["run_id"], event["seq"], event["event_id"], _encode(event)),
        )

    def create_run(
        self,
        frozen: dict[str, Any],
        *,
        key: str,
        request: dict[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        with closing(self._connect()) as connection, connection:
            # 获取写锁后再检查收据，跨线程和跨进程写入走同一顺序。
            connection.execute("BEGIN IMMEDIATE")
            replay = self._replay_command(connection, "create", key, request)
            if replay is not None:
                return replay, False

            run_id = f"run_{uuid.uuid4().hex}"
            context = frozen["context"]
            correlation_id = context["correlation_id"]
            tasks = [
                {
                    "task_id": task["task_id"],
                    "name": task["name"],
                    "stage_id": task["stage"],
                    "dependencies": task["dependencies"],
                }
                for task in frozen["tasks"]
            ]
            created = self._event(
                run_id,
                correlation_id,
                1,
                {
                    "type": "run.created",
                    "actor": {"kind": "user", "id": "local-user"},
                    "payload": {**context, "plan_hash": f"sha256:{context['plan_hash']}", "tasks": tasks},
                },
            )
            started = self._event(run_id, correlation_id, 2, {"type": "run.started", "payload": {}})
            snapshot = reduce_events([created, started]).as_snapshot()
            connection.execute(
                "INSERT INTO runs (run_id, frozen, snapshot_seq, snapshot) VALUES (?, ?, ?, ?)",
                (run_id, _encode(frozen), snapshot["run"]["snapshot_seq"], _encode(snapshot)),
            )
            self._insert_event(connection, created)
            self._insert_event(connection, started)
            self._remember_command(connection, "create", key, request, snapshot)
            return snapshot, True

    def append_events(
        self,
        run_id: str,
        expected_seq: int,
        events: list[dict[str, Any]],
        *,
        command: tuple[str, str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if command is not None:
                replay = self._replay_command(connection, *command)
                if replay is not None:
                    return replay

            row = self._run(connection, run_id)
            actual_seq = row["snapshot_seq"]
            if expected_seq != actual_seq:
                raise JournalConflict(
                    "STALE_SNAPSHOT", f"expected sequence {expected_seq}, current sequence is {actual_seq}"
                )

            snapshot = json.loads(row["snapshot"])
            correlation_id = snapshot["run"]["correlation_id"]
            appended = []
            for draft in events:
                stored = None
                if draft.get("event_id"):
                    stored = connection.execute(
                        "SELECT body FROM events WHERE event_id = ?", (draft["event_id"],)
                    ).fetchone()
                previous = json.loads(stored["body"]) if stored is not None else None
                next_seq = actual_seq + len(appended) + 1
                event = self._event(run_id, correlation_id, next_seq, draft, previous)
                if previous is not None:
                    if _encode(event) != _encode(previous):
                        raise JournalConflict("EVENT_ID_CONFLICT", f"event ID already used: {event['event_id']}")
                    continue
                if event["seq"] != next_seq:
                    raise EventSequenceError(f"event sequence gap: expected {next_seq}, got {event['seq']}")
                appended.append(event)
                self._insert_event(connection, event)

            if appended:
                # 投影失败时连接事务回滚整批事件，快照和回执也不会前进。
                history = self._read_events(connection, run_id, through_seq=actual_seq)
                snapshot = reduce_events([*history, *appended]).as_snapshot()
                connection.execute(
                    "UPDATE runs SET snapshot_seq = ?, snapshot = ? WHERE run_id = ?",
                    (snapshot["run"]["snapshot_seq"], _encode(snapshot), run_id),
                )
            if command is not None:
                self._remember_command(connection, *command, snapshot)
            return snapshot
