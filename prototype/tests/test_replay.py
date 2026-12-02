from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from prototype.wf_observe.event_log import EventLogError, load_events, validate_event
from prototype.wf_observe.models import StateTransitionError
from prototype.wf_observe.reducer import EventSequenceError, reduce_events


REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_EVENTS = REPO_ROOT / "contracts" / "examples" / "run-events.jsonl"
PROFILE_DIR = REPO_ROOT / "contracts" / "examples"
SCHEMA_DIR = REPO_ROOT / "contracts"
EXAMPLE_SNAPSHOT = PROFILE_DIR / "run-snapshot.json"


def changed_event(event: dict, **changes: object) -> dict:
    result = copy.deepcopy(event)
    result.update(changes)
    return result


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.events = load_events(EXAMPLE_EVENTS)

    def test_demo_reaches_successful_snapshot(self) -> None:
        state = reduce_events(self.events)
        snapshot = state.as_snapshot()

        self.assertEqual(snapshot["run"]["status"], "SUCCEEDED")
        self.assertEqual(snapshot["run"]["snapshot_seq"], 29)
        self.assertEqual(snapshot["counters"]["total"], 4)
        self.assertEqual(snapshot["counters"]["completed"], 4)
        self.assertEqual(snapshot["counters"]["failed"], 0)
        self.assertEqual(len(snapshot["attempts"]), 4)
        self.assertEqual(len(snapshot["tools"]), 2)
        self.assertEqual(len(snapshot["artifacts"]), 1)
        self.assertEqual(snapshot["artifacts"][0]["validation_status"], "VALID")
        self.assertEqual(snapshot["allowed_actions"], [])

    def test_parallel_tasks_are_preserved_at_intermediate_sequence(self) -> None:
        state = reduce_events(event for event in self.events if event["seq"] <= 17)
        snapshot = state.as_snapshot()
        tasks = {task["task_id"]: task for task in snapshot["tasks"]}

        self.assertEqual(snapshot["run"]["status"], "RUNNING")
        self.assertEqual(tasks["prepare"]["status"], "SUCCEEDED")
        self.assertEqual(tasks["validate_availability"]["status"], "RUNNING")
        self.assertEqual(tasks["validate_conflict"]["status"], "RUNNING")
        self.assertEqual(tasks["summarize"]["status"], "PENDING")
        self.assertIn("pause", snapshot["allowed_actions"])

    def test_checked_in_snapshot_matches_event_replay(self) -> None:
        generated = reduce_events(self.events).as_snapshot()
        checked_in = json.loads(EXAMPLE_SNAPSHOT.read_text(encoding="utf-8"))
        self.assertEqual(checked_in, generated)

    def test_duplicate_event_id_is_idempotent(self) -> None:
        state = reduce_events([*self.events, self.events[0]])
        self.assertEqual(state.last_seq, 29)
        self.assertEqual(len(state.attempts), 4)

    def test_sequence_gap_is_rejected(self) -> None:
        gap = changed_event(self.events[1], event_id="00000000-0000-4000-8000-000000000099", seq=31)
        with self.assertRaises(EventSequenceError):
            reduce_events([*self.events, gap])

    def test_mixed_run_id_is_rejected(self) -> None:
        mixed = changed_event(
            self.events[1],
            event_id="00000000-0000-4000-8000-000000000098",
            run_id="another_run",
        )
        with self.assertRaises(EventSequenceError):
            reduce_events([*self.events, mixed])

    def test_terminal_run_cannot_restart(self) -> None:
        invalid = changed_event(
            self.events[1],
            event_id="00000000-0000-4000-8000-000000000097",
            seq=30,
            type="run.started",
        )
        with self.assertRaises(StateTransitionError):
            reduce_events([*self.events, invalid])

    def test_unknown_event_is_retained_for_forward_compatibility(self) -> None:
        unknown = changed_event(
            self.events[-1],
            event_id="00000000-0000-4000-8000-000000000096",
            seq=30,
            type="custom.observed",
            payload={"message": "future event"},
        )
        state = reduce_events([*self.events, unknown])
        self.assertEqual(state.unknown_event_count, 1)
        self.assertEqual(state.last_seq, 30)

    def test_missing_envelope_field_is_rejected(self) -> None:
        invalid = copy.deepcopy(self.events[0])
        del invalid["payload"]
        with self.assertRaises(EventLogError):
            validate_event(invalid)


class ContractAssetTests(unittest.TestCase):
    def test_json_schemas_are_parseable(self) -> None:
        expected = {
            "run-event.schema.json",
            "run-snapshot.schema.json",
            "workflow-profile.schema.json",
            "postmortem-report.schema.json",
        }
        actual = {path.name for path in SCHEMA_DIR.glob("*.schema.json")}
        self.assertEqual(actual, expected)
        for filename in expected:
            with self.subTest(filename=filename):
                schema = json.loads((SCHEMA_DIR / filename).read_text(encoding="utf-8"))
                self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
                self.assertEqual(schema["type"], "object")
                self.assertIn("required", schema)

    def test_both_workflow_profiles_are_valid_json_assets(self) -> None:
        paths = sorted(PROFILE_DIR.glob("workflow-profile.*.json"))
        self.assertEqual(len(paths), 2)
        profiles = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in paths
        ]
        self.assertEqual(
            {profile["id"] for profile in profiles},
            {"lightweight-service-v1", "software-feature-v1"},
        )
        for profile in profiles:
            self.assertEqual(profile["schema_version"], "1.0")
            self.assertGreaterEqual(profile["execution"]["max_concurrency"], 1)
            self.assertGreaterEqual(len(profile["stages"]), 1)

    def test_postmortem_example_is_parseable(self) -> None:
        report = json.loads(
            (PROFILE_DIR / "postmortem-report.json").read_text(encoding="utf-8")
        )
        self.assertEqual(report["run_id"], "run_meeting_room_001")
        self.assertEqual(report["event_range"]["last_seq"], 29)
        self.assertEqual(report["actual"]["status"], "SUCCEEDED")


class JsonSchemaValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            from jsonschema import Draft202012Validator
        except ImportError as exc:
            raise unittest.SkipTest(
                "install the dev extra to run JSON Schema conformance checks"
            ) from exc
        cls.validator_type = Draft202012Validator

    def validate(self, schema_name: str, instance: object) -> None:
        from jsonschema import FormatChecker

        schema = json.loads((SCHEMA_DIR / schema_name).read_text(encoding="utf-8"))
        validator = self.validator_type(schema, format_checker=FormatChecker())
        errors = sorted(validator.iter_errors(instance), key=lambda error: list(error.path))
        self.assertEqual(
            errors,
            [],
            msg="\n".join(error.message for error in errors),
        )

    def test_run_events_conform_to_event_schema(self) -> None:
        for event in load_events(EXAMPLE_EVENTS):
            with self.subTest(seq=event["seq"], event_type=event["type"]):
                self.validate("run-event.schema.json", event)

    def test_replayed_snapshot_conforms_to_snapshot_schema(self) -> None:
        snapshot = reduce_events(load_events(EXAMPLE_EVENTS)).as_snapshot()
        self.validate("run-snapshot.schema.json", snapshot)

    def test_checked_in_snapshot_conforms_to_snapshot_schema(self) -> None:
        snapshot = json.loads(EXAMPLE_SNAPSHOT.read_text(encoding="utf-8"))
        self.validate("run-snapshot.schema.json", snapshot)

    def test_workflow_profiles_conform_to_profile_schema(self) -> None:
        for path in sorted(PROFILE_DIR.glob("workflow-profile.*.json")):
            with self.subTest(profile=path.name):
                profile = json.loads(path.read_text(encoding="utf-8"))
                self.validate("workflow-profile.schema.json", profile)

    def test_postmortem_conforms_to_report_schema(self) -> None:
        report = json.loads(
            (PROFILE_DIR / "postmortem-report.json").read_text(encoding="utf-8")
        )
        self.validate("postmortem-report.schema.json", report)


if __name__ == "__main__":
    unittest.main()
