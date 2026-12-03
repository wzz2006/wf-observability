from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prototype.wf_observe.execution.artifacts import ArtifactRegistry
from prototype.wf_observe.execution.sources import ExecutionError


class ExecutionArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name).resolve()
        self.output = self.data_dir / "execution-outputs" / "attempt-1"
        self.output.mkdir(parents=True)
        self.registry = ArtifactRegistry(self.data_dir / "execution-artifacts")
        self.request = {
            "run_id": "run-1", "task_id": "task-1", "attempt_id": "attempt-1",
            "base_commit": "a" * 40, "output_dir": str(self.output),
            "binding": {"outputs": [{"deliverable_id": "first", "kind": "patch"}]},
        }

    def candidate(self, deliverable_id: str = "first") -> dict:
        path = self.output / deliverable_id
        path.write_bytes(b"content")
        return {
            "deliverable_id": deliverable_id, "kind": "patch", "path": str(path),
            "source_commit": self.request["base_commit"],
        }

    def test_validate_registered_accepts_only_unchanged_attempt_ref(self) -> None:
        candidate = self.candidate()
        ref = self.registry.register_one(self.request, candidate)
        staged = {ref["artifact_id"]: dict(ref)}
        self.assertEqual(self.registry.validate_registered(self.request, [ref], staged), [ref])
        self.assertEqual(self.registry.path(ref).read_bytes(), b"content")

        invalid = (
            ([{**ref, "filename": "edited"}], staged),
            ([ref], {}),
            ([], staged),
            ([ref, ref], staged),
        )
        for returned, registered in invalid:
            with self.subTest(returned=returned, registered=registered), self.assertRaises(ExecutionError):
                self.registry.validate_registered(self.request, returned, registered)
        another_attempt = {**self.request, "attempt_id": "attempt-2"}
        with self.assertRaises(ExecutionError):
            self.registry.validate_registered(another_attempt, [ref], staged)

    def test_validate_registered_rehashes_bytes_before_publication(self) -> None:
        ref = self.registry.register_one(self.request, self.candidate())
        path = self.registry.path(ref)
        path.write_bytes(b"changed")
        with self.assertRaises(ExecutionError):
            self.registry.validate_registered(self.request, [ref], {ref["artifact_id"]: ref})

    def test_register_rolls_back_first_file_when_later_copy_fails(self) -> None:
        self.request["binding"]["outputs"].append({"deliverable_id": "second", "kind": "patch"})
        first, second = self.candidate(), self.candidate("second")
        Path(second["path"]).unlink()
        with self.assertRaises(ExecutionError):
            self.registry.register(self.request, [first, second])
        self.assertEqual(list(self.registry.root.iterdir()), [])

    def test_register_does_not_leave_partial_file_on_size_error(self) -> None:
        candidate = self.candidate()
        with patch("prototype.wf_observe.execution.artifacts.MAX_ARTIFACT_BYTES", 6):
            with self.assertRaises(ExecutionError):
                self.registry.register(self.request, [candidate])
        self.assertEqual(list(self.registry.root.iterdir()), [])

    def test_register_rejects_hardlink_outside_attempt(self) -> None:
        candidate = self.candidate()
        output_file = Path(candidate["path"])
        outside_file = self.data_dir / "outside"
        output_file.rename(outside_file)
        os.link(outside_file, output_file)
        with self.assertRaises(ExecutionError):
            self.registry.register(self.request, [candidate])
        self.assertEqual(outside_file.read_bytes(), b"content")
        self.assertEqual(list(self.registry.root.iterdir()), [])

    def test_register_rejects_directory_outside_service_owned_root(self) -> None:
        candidate = self.candidate()
        outside = self.data_dir / "outside"
        self.output.rename(outside)
        request = {**self.request, "output_dir": str(outside)}
        candidate["path"] = str(outside / "first")
        with self.assertRaises(ExecutionError):
            self.registry.register(request, [candidate])
        self.assertEqual(list(self.registry.root.iterdir()), [])

    def test_discard_removes_unpublished_file_and_is_idempotent(self) -> None:
        ref = self.registry.register_one(self.request, self.candidate())
        path = self.registry.path(ref)
        self.registry.discard([ref])
        self.registry.discard([ref])
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
