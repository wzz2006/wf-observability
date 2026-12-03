from __future__ import annotations

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from prototype.wf_observe.event_log import validate_event
from prototype.wf_observe.execution.journal import ExecutionJournal, JournalConflict
from prototype.wf_observe.models import StateTransitionError
from prototype.wf_observe.reducer import EventSequenceError, reduce_events
from prototype.wf_observe.runtime import RunNotFound


def frozen_run() -> dict:
    return {
        "context": {
            "mode": "MOCK",
            "correlation_id": "discussion-001",
            "plan_revision_id": "plan-001",
            "plan_hash": "a" * 64,
            "profile_id": "software-feature-v1",
            "profile_version": "1.0.0",
            "binding_id": "binding-001",
        },
        "tasks": [
            {"task_id": "first", "name": "准备", "stage": "prepare", "dependencies": []},
            {"task_id": "second", "name": "交付", "stage": "deliver", "dependencies": ["first"]},
        ],
        "bindings": {},
        "ordered_task_ids": ["first", "second"],
        "max_concurrency": 2,
        "max_attempts": 1,
        "timeout_seconds": 60,
        "source": {},
    }


class ExecutionJournalTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.journal = ExecutionJournal(self.data_dir)
        self.request = {"mode": "MOCK", "plan_revision_id": "plan-001"}

    def create_run(self) -> str:
        snapshot, created = self.journal.create_run(frozen_run(), key="create", request=self.request)
        self.assertTrue(created)
        return snapshot["run"]["id"]

    def test_create_freezes_input_and_publishes_replayable_context(self) -> None:
        frozen = frozen_run()
        initial, created = self.journal.create_run(frozen, key="create", request=self.request)
        run_id = initial["run"]["id"]
        frozen["tasks"][0]["name"] = "changed"

        journal = ExecutionJournal(self.data_dir)
        self.assertTrue(created)
        self.assertTrue(journal.exists(run_id))
        self.assertEqual(journal.ids(), [run_id])
        self.assertEqual(journal.frozen(run_id), frozen_run())
        self.assertEqual(initial["run"]["status"], "RUNNING")
        self.assertEqual(initial["run"]["snapshot_seq"], 2)
        self.assertEqual(initial["run"]["plan_hash"], "sha256:" + "a" * 64)
        self.assertEqual(initial["tasks"][1]["stage_id"], "deliver")
        history = journal.history(run_id)
        self.assertEqual([validate_event(event)["type"] for event in history], ["run.created", "run.started"])
        self.assertEqual(history[0]["payload"]["binding_id"], "binding-001")
        self.assertEqual(history[0]["correlation_id"], "discussion-001")
        self.assertEqual(reduce_events(history).as_snapshot(), initial)
        self.assertEqual(journal.snapshot(run_id), initial)
        self.assertEqual(journal.snapshot(run_id, at_seq=1)["run"]["status"], "CREATED")
        self.assertEqual(journal.events(run_id, after_seq=1, limit=1), history[1:])

    def test_create_replays_original_snapshot_and_detects_request_conflict(self) -> None:
        initial, _ = self.journal.create_run(frozen_run(), key="create", request=self.request)
        run_id = initial["run"]["id"]
        self.journal.append_events(run_id, 2, [{"type": "run.paused", "payload": {}}])
        journal = ExecutionJournal(self.data_dir)

        request_reordered = dict(reversed(list(self.request.items())))
        self.assertEqual(journal.create_run(frozen_run(), key="create", request=request_reordered), (initial, False))
        self.assertEqual(journal.replay_command("create", "create", request_reordered), initial)
        self.assertIsNone(journal.replay_command("another-scope", "create", self.request))
        with self.assertRaises(JournalConflict) as conflict:
            journal.create_run(frozen_run(), key="create", request={**self.request, "mode": "REAL"})
        self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(journal.ids(), [run_id])

    def test_concurrent_identical_creates_share_one_run(self) -> None:
        gate = Barrier(2)

        def create() -> tuple[dict, bool]:
            journal = ExecutionJournal(self.data_dir)
            gate.wait(timeout=5)
            return journal.create_run(frozen_run(), key="concurrent", request=self.request)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result() for future in (pool.submit(create), pool.submit(create))]

        self.assertEqual(first[0], second[0])
        self.assertEqual(sorted((first[1], second[1])), [False, True])
        self.assertEqual(self.journal.ids(), [first[0]["run"]["id"]])

    def test_append_validates_all_transitions_before_committing(self) -> None:
        run_id = self.create_run()
        command = (f"run:{run_id}", "pause", {"expected_seq": 2})
        pause = {"type": "run.paused", "payload": {}}
        with self.assertRaises(StateTransitionError):
            self.journal.append_events(run_id, 2, [pause, pause], command=command)

        journal = ExecutionJournal(self.data_dir)
        self.assertEqual([event["seq"] for event in journal.history(run_id)], [1, 2])
        self.assertEqual(journal.snapshot(run_id)["run"]["status"], "RUNNING")
        self.assertIsNone(journal.replay_command(*command))
        paused = journal.append_events(run_id, 2, [pause], command=command)
        self.assertEqual(paused["run"]["status"], "PAUSED")
        self.assertEqual(paused["run"]["snapshot_seq"], 3)

    def test_append_replays_receipt_before_checking_snapshot_sequence(self) -> None:
        run_id = self.create_run()
        scope = f"run:{run_id}"
        command = (scope, "pause", {"expected_seq": 2})
        pause = {"type": "run.paused", "payload": {}}
        first = self.journal.append_events(run_id, 2, [pause], command=command)
        self.journal.append_events(run_id, 3, [{"type": "run.resumed", "payload": {}}])

        journal = ExecutionJournal(self.data_dir)
        self.assertEqual(journal.append_events(run_id, 2, [pause], command=command), first)
        self.assertEqual(journal.replay_command(*command), first)
        with self.assertRaises(JournalConflict) as conflict:
            journal.append_events(run_id, 2, [pause], command=(scope, "pause", {"expected_seq": 3}))
        self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")
        with self.assertRaises(JournalConflict) as conflict:
            journal.append_events(run_id, 2, [pause])
        self.assertEqual(conflict.exception.code, "STALE_SNAPSHOT")
        self.assertEqual(journal.snapshot(run_id)["run"]["snapshot_seq"], 4)

    def test_append_rejects_explicit_sequence_that_collides_in_same_batch(self) -> None:
        run_id = self.create_run()
        pause = {"type": "run.paused", "payload": {}}
        resume = {"type": "run.resumed", "payload": {}, "seq": 3}

        with self.assertRaises(EventSequenceError):
            self.journal.append_events(run_id, 2, [pause, resume])
        self.assertEqual([event["seq"] for event in self.journal.history(run_id)], [1, 2])

    def test_concurrent_different_appends_cannot_both_use_same_sequence(self) -> None:
        run_id = self.create_run()
        gate = Barrier(2)

        def append(reason: str) -> str:
            journal = ExecutionJournal(self.data_dir)
            gate.wait(timeout=5)
            try:
                journal.append_events(run_id, 2, [{"type": "run.paused", "payload": {"reason": reason}}])
            except JournalConflict as error:
                return error.code
            return "committed"

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(append, ["first", "second"]))

        self.assertCountEqual([first, second], ["committed", "STALE_SNAPSHOT"])
        self.assertEqual([event["seq"] for event in self.journal.history(run_id)], [1, 2, 3])

    def test_only_identical_event_id_can_be_replayed(self) -> None:
        run_id = self.create_run()
        ready = {
            "event_id": "00000000-0000-4000-8000-000000000001",
            "type": "task.ready",
            "task_id": "first",
            "payload": {},
            "occurred_at": "2026-12-03T00:00:00.000Z",
        }
        result = self.journal.append_events(run_id, 2, [ready])
        event = self.journal.events(run_id, 2, 1)[0]
        self.assertEqual(event["occurred_at"], ready["occurred_at"])
        self.assertEqual(event["actor"]["kind"], "runtime")
        self.assertEqual(self.journal.append_events(run_id, 3, [ready]), result)

        with self.assertRaises(JournalConflict) as conflict:
            self.journal.append_events(run_id, 3, [{**ready, "task_id": "second"}])
        self.assertEqual(conflict.exception.code, "EVENT_ID_CONFLICT")
        self.assertEqual(self.journal.snapshot(run_id), result)

    def test_missing_run_uses_existing_lookup_error(self) -> None:
        run_id = "missing"
        self.assertFalse(self.journal.exists(run_id))
        for read in (self.journal.frozen, self.journal.snapshot, self.journal.history, self.journal.events):
            with self.subTest(method=read.__name__), self.assertRaises(RunNotFound):
                read(run_id)
        with self.assertRaises(RunNotFound):
            self.journal.append_events(run_id, 0, [])


if __name__ == "__main__":
    unittest.main()
