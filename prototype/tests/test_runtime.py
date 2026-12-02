from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from prototype.wf_observe.runtime import (
    WORKFLOW_PLANS,
    RunConflict,
    RunStore,
    SimulationManager,
    topological_batches,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "contracts"


class RuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = RunStore(data_dir=self.temp_dir.name)
        self.manager = SimulationManager(self.store, step_delay=0)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def wait_for(self, predicate, timeout: float = 3.0):
        deadline = time.monotonic() + timeout
        last_value = None
        while time.monotonic() < deadline:
            last_value = predicate()
            if last_value:
                return last_value
            time.sleep(0.01)
        self.fail(f"condition not reached; last value: {last_value!r}")

    def snapshot_if(self, run_id: str, predicate):
        snapshot = self.store.snapshot(run_id)
        return snapshot if predicate(snapshot) else None

    def test_seed_run_is_loaded_and_persisted(self) -> None:
        runs = self.store.list_runs()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["id"], "run_meeting_room_001")
        self.assertEqual(runs[0]["status"], "SUCCEEDED")
        reopened = RunStore(data_dir=self.temp_dir.name)
        self.assertEqual(reopened.snapshot("run_meeting_room_001")["run"]["status"], "SUCCEEDED")

    def test_success_scenario_runs_to_completion(self) -> None:
        created = self.manager.create("lightweight-service-v1", "success")
        run_id = created["run"]["id"]
        snapshot = self.wait_for(
            lambda: (
                self.snapshot_if(
                    run_id,
                    lambda current: current["run"]["status"] == "SUCCEEDED",
                )
            )
        )
        self.assertEqual(snapshot["counters"]["completed"], 4)
        self.assertEqual(len(snapshot["attempts"]), 4)
        self.assertEqual(len(snapshot["tools"]), 3)
        self.assertEqual(len(snapshot["artifacts"]), 1)

    def test_retry_scenario_waits_for_manual_retry(self) -> None:
        created = self.manager.create("lightweight-service-v1", "retry")
        run_id = created["run"]["id"]

        failed = self.wait_for(
            lambda: (
                self.snapshot_if(
                    run_id,
                    lambda current: any(
                        task["task_id"] == "validate_conflict"
                        and task["status"] == "FAILED"
                        for task in current["tasks"]
                    ),
                )
            )
        )
        self.assertEqual(failed["run"]["status"], "RUNNING")
        self.assertIn("retry_task", failed["allowed_actions"])

        self.manager.act_task(run_id, "validate_conflict", "retry", "retry after timeout")
        completed = self.wait_for(
            lambda: (
                self.snapshot_if(
                    run_id,
                    lambda current: current["run"]["status"] == "SUCCEEDED",
                )
            )
        )
        conflict_task = next(
            task for task in completed["tasks"] if task["task_id"] == "validate_conflict"
        )
        self.assertEqual(conflict_task["attempt_count"], 2)
        self.assertEqual(self.store.report(run_id)["actual"]["retried"], 1)

    def test_approval_can_be_granted(self) -> None:
        created = self.manager.create("software-feature-v1", "approval")
        run_id = created["run"]["id"]
        waiting = self.wait_for(
            lambda: (
                self.snapshot_if(
                    run_id,
                    lambda current: any(
                        task["task_id"] == "summarize"
                        and task["status"] == "WAITING_APPROVAL"
                        for task in current["tasks"]
                    ),
                )
            )
        )
        self.assertIn("approve", waiting["allowed_actions"])
        self.manager.act_task(run_id, "summarize", "approve", "evidence accepted")
        completed = self.wait_for(
            lambda: (
                self.snapshot_if(
                    run_id,
                    lambda current: current["run"]["status"] == "SUCCEEDED",
                )
            )
        )
        self.assertEqual(completed["approvals"][0]["status"], "APPROVED")
        self.assertEqual(self.store.report(run_id)["actual"]["human_interventions"], 1)

    def test_approval_rejection_fails_run(self) -> None:
        created = self.manager.create("software-feature-v1", "approval")
        run_id = created["run"]["id"]
        self.wait_for(
            lambda: (
                self.snapshot_if(
                    run_id,
                    lambda current: any(
                        task["task_id"] == "summarize"
                        and task["status"] == "WAITING_APPROVAL"
                        for task in current["tasks"]
                    ),
                )
            )
        )
        self.manager.act_task(run_id, "summarize", "reject", "evidence incomplete")
        failed = self.wait_for(
            lambda: (
                self.snapshot_if(
                    run_id,
                    lambda current: current["run"]["status"] == "FAILED",
                )
            )
        )
        summarize = next(task for task in failed["tasks"] if task["task_id"] == "summarize")
        self.assertEqual(summarize["status"], "BLOCKED")
        self.assertEqual(failed["approvals"][0]["status"], "REJECTED")

    def test_pause_resume_and_cancel(self) -> None:
        self.manager.step_delay = 0.05
        created = self.manager.create("lightweight-service-v1", "success")
        run_id = created["run"]["id"]
        self.wait_for(
            lambda: self.store.snapshot(run_id)["run"]["status"] == "RUNNING"
        )
        paused = self.manager.act(run_id, "pause", "pause demo")
        self.assertEqual(paused["run"]["status"], "PAUSED")
        resumed = self.manager.act(run_id, "resume", "continue demo")
        self.assertEqual(resumed["run"]["status"], "RUNNING")
        self.manager.act(run_id, "cancel", "cancel demo")
        canceled = self.wait_for(
            lambda: (
                self.snapshot_if(
                    run_id,
                    lambda current: current["run"]["status"] == "CANCELED",
                )
            )
        )
        self.assertTrue(any(task["status"] == "CANCELED" for task in canceled["tasks"]))

    def test_report_conforms_to_schema_when_jsonschema_is_available(self) -> None:
        try:
            from jsonschema import Draft202012Validator, FormatChecker
        except ImportError:
            self.skipTest("jsonschema is not installed")
        report = self.store.report("run_meeting_room_001")
        schema = json.loads(
            (SCHEMA_DIR / "postmortem-report.schema.json").read_text(encoding="utf-8")
        )
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(report)

    def test_unknown_profile_is_rejected(self) -> None:
        with self.assertRaises(RunConflict):
            self.manager.create("missing-profile", "success")

    def test_profile_specific_plan_matches_its_stages(self) -> None:
        profiles = {profile["id"]: profile for profile in self.store.profiles()}
        for profile_id, tasks in WORKFLOW_PLANS.items():
            with self.subTest(profile_id=profile_id):
                stage_ids = {stage["id"] for stage in profiles[profile_id]["stages"]}
                self.assertTrue(
                    {task["stage_id"] for task in tasks}.issubset(stage_ids)
                )
                flattened = [
                    task_id
                    for batch in topological_batches(tasks)
                    for task_id in batch
                ]
                self.assertEqual(set(flattened), {task["task_id"] for task in tasks})

    def test_approval_scenario_requires_profile_gate(self) -> None:
        with self.assertRaises(RunConflict):
            self.manager.create("lightweight-service-v1", "approval")


if __name__ == "__main__":
    unittest.main()
