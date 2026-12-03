from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from prototype.tests.test_execution_sources import ContractFixture
from prototype.tests.test_http import QuietApiHandler
from prototype.wf_observe.server import Application
from prototype.wf_observe.execution.sources import ExecutionError

REQUEST = {
    "session_id": "session-one",
    "draft_id": "signed-v1",
    "plan_revision_id": "plan-one",
    "binding_id": "binding-one",
    "mode": "MOCK",
}
BASE = "1" * 40


def make_plan():
    specs = [
        ("store", "coding.codex", "patch", []),
        ("ui", "coding.codex", "patch", []),
        ("integrate", "delivery.integrate", "source_revision", ["store", "ui"]),
        ("test", "delivery.test", "test_report", ["integrate"]),
        ("approve", "human.approval", "approval_record", ["integrate", "test"]),
        ("build", "delivery.build", "executable", ["integrate", "test", "approve"]),
    ]
    return {
        "context": {
            **REQUEST, "correlation_id": REQUEST["session_id"], "review_id": "review-one",
            "spec_revision_id": "spec-one", "spec_hash": "a" * 64,
            "plan_hash": "b" * 64, "binding_hash": "c" * 64,
            "profile_id": "desktop-software-v1", "profile_version": "1.0.0",
            "profile_hash": "d" * 64, "target_id": "desktop-todo",
            "base_commit": BASE, "max_agent_launches": 3, "approval_required": True,
        },
        "tasks": [
            {
                "task_id": task_id, "name": task_id, "stage": "implement",
                "dependencies": dependencies,
                "inputs": [{"kind": "task", "task_id": source, "deliverable_id": source} for source in dependencies],
                "deliverables": [{"id": task_id, "text": task_id}],
            }
            for task_id, _, _, dependencies in specs
        ],
        "bindings": {
            task_id: {
                "task_id": task_id, "executor_id": executor, "write_paths": [], "check_ids": [],
                "outputs": [{"deliverable_id": task_id, "kind": kind}],
            }
            for task_id, executor, kind, _ in specs
        },
        "ordered_task_ids": [entry[0] for entry in specs],
        "max_concurrency": 2, "max_attempts": 2, "timeout_seconds": 10, "source": {},
    }


class FixedResolver:
    def resolve(self, request):
        result = make_plan()
        result["context"].update(request)
        return result


def result(request, *, status="SUCCEEDED", error=None, artifacts=None):
    return {
        **{key: request[key] for key in ("run_id", "task_id", "attempt_id")},
        "status": status, "exit_code": 0 if status == "SUCCEEDED" else None,
        "duration_ms": 5, "usage": None, "error": error,
        "artifacts": artifacts or [],
    }


def fixture_handler(request, cancel_event):
    output = request["binding"]["outputs"][0]
    path = Path(request["output_dir"]) / "output.dat"
    path.write_bytes(request["task_id"].encode("utf-8"))
    return result(request, artifacts=[{
        "deliverable_id": output["deliverable_id"], "kind": output["kind"],
        "path": str(path), "source_commit": request["base_commit"],
    }])


class ExecutionRoutesTests(unittest.TestCase):
    def start_http(self, app):
        handler = type("BoundExecutionTestHandler", (QuietApiHandler,), {"app": app})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        self.addCleanup(server_thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def request(self, port, method, path, body=None, key=None):
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if key:
            headers["Idempotency-Key"] = key
        connection = HTTPConnection("127.0.0.1", port, timeout=4)
        try:
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            content = response.read()
            if "application/json" in response.getheader("Content-Type", ""):
                content = json.loads(content)
            return response.status, content
        finally:
            connection.close()

    def test_unconfigured_real_execution_has_an_explicit_error(self):
        with tempfile.TemporaryDirectory() as folder:
            port = self.start_http(Application(data_dir=folder))
            status, error = self.request(port, "POST", "/api/v1/execution-runs", REQUEST, "config-test")
            self.assertEqual(status, 503)
            self.assertEqual(error["error"]["code"], "EXECUTION_NOT_CONFIGURED")

    def test_http_exposes_the_stored_run_events_context_and_artifact(self):
        from prototype.wf_observe.execution.service import ExecutionService

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        engine = ExecutionService(temporary.name, {}, resolver=FixedResolver())
        self.addCleanup(engine.close)
        port = self.start_http(Application(data_dir=temporary.name, execution=engine))
        status, run = self.request(port, "POST", "/api/v1/execution-runs", REQUEST, "http-create")
        self.assertEqual(status, 201)
        self.assertEqual(
            self.request(port, "POST", "/api/v1/execution-runs", REQUEST, "http-create"),
            (201, run),
        )
        run_id = run["run"]["id"]
        self.assertEqual(self.request(port, "GET", f"/api/v1/runs/{run_id}/context")[1]["mode"], "MOCK")
        snapshot = wait_for(engine, run_id, lambda value: bool(value["approvals"]))
        approve = snapshot["approvals"][0]
        status, _ = self.request(
            port, "POST", f"/api/v1/runs/{run_id}/tasks/approve/actions",
            {"action": "approve", "approval_id": approve["approval_id"],
             "expected_seq": snapshot["run"]["snapshot_seq"], "reason": "checks passed"}, "http-approve",
        )
        self.assertEqual(status, 200)
        terminal = wait_for(engine, run_id, lambda value: value["run"]["status"] == "SUCCEEDED")
        _, observed = self.request(port, "GET", f"/api/v1/runs/{run_id}")
        self.assertEqual(observed["run"], terminal["run"])
        status, report = self.request(port, "GET", f"/api/v1/runs/{run_id}/report")
        self.assertEqual((status, report["actual"]["status"]), (200, "SUCCEEDED"))
        _, events = self.request(port, "GET", f"/api/v1/runs/{run_id}/events?after_seq=1")
        self.assertEqual(events["events"][0]["seq"], 2)
        artifact = terminal["artifacts"][0]
        status, contents = self.request(port, "GET", f"/api/v1/runs/{run_id}/artifacts/{artifact['artifact_id']}")
        self.assertEqual(status, 200)
        self.assertEqual("sha256:" + hashlib.sha256(contents).hexdigest(), artifact["content_hash"])


    def test_frozen_upstream_plan_runs_from_configured_loopback_sources(self):
        example = ContractFixture()

        class SourceHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path not in example.routes:
                    self.send_error(404)
                    return
                body = json.dumps(example.routes[self.path], ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        sources = ThreadingHTTPServer(("127.0.0.1", 0), SourceHandler)
        source_thread = threading.Thread(target=sources.serve_forever, daemon=True)
        source_thread.start()
        self.addCleanup(source_thread.join, 2)
        self.addCleanup(sources.server_close)
        self.addCleanup(sources.shutdown)
        base = f"http://127.0.0.1:{sources.server_address[1]}"
        example.config.update(discussion_url=base, planning_url=base)

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        app = Application(data_dir=temporary.name, execution_config=example.config)
        self.addCleanup(app.execution.close)
        port = self.start_http(app)
        status, error = self.request(port, "POST", "/api/v1/execution-runs", example.request, "real-without-d")
        self.assertEqual((status, error["error"]["code"]), (422, "EXECUTOR_UNAVAILABLE"))
        self.assertEqual(app.execution.journal.ids(), [])

        status, run = self.request(port, "POST", "/api/v1/execution-runs", {**example.request, "mode": "MOCK"}, "mock-with-plan")
        self.assertEqual(status, 201)
        run_id = run["run"]["id"]
        self.assertEqual(run["run"]["plan_revision_id"], example.plan["id"])
        self.assertEqual(run["run"]["plan_hash"], "sha256:" + example.plan["hash"])
        state = wait_for(app.execution, run_id, lambda value: bool(value["approvals"]))
        self.assertEqual(state["approvals"][0]["task_id"], "T05")
        status, _ = self.request(port, "POST", f"/api/v1/runs/{run_id}/tasks/T05/actions", {
            "action": "approve", "expected_seq": state["run"]["snapshot_seq"],
            "approval_id": state["approvals"][0]["approval_id"], "reason": "fixture approved",
        }, "mock-plan-approved")
        self.assertEqual(status, 200)
        completed = wait_for(app.execution, run_id, lambda value: value["run"]["status"] == "SUCCEEDED")
        self.assertEqual(completed["counters"]["completed"], 6)
        self.assertEqual(len(completed["artifacts"]), 7)


def wait_for(engine, run_id, predicate, timeout=4):
    deadline = time.monotonic() + timeout
    while True:
        snapshot = engine.snapshot(run_id)
        if predicate(snapshot) or time.monotonic() >= deadline:
            if not predicate(snapshot):
                raise AssertionError(f"expected state was not reached: {snapshot['run']} {snapshot['tasks']}")
            return snapshot
        time.sleep(0.01)


class ExecutionServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def start(self, handler=fixture_handler):
        from prototype.wf_observe.execution.service import ExecutionService

        engine = ExecutionService(self.temp.name, {}, resolver=FixedResolver(), mock_handler=handler)
        self.addCleanup(engine.close)
        return engine

    def test_dag_runs_two_attempts_concurrently_and_honors_pause(self):
        opened = {name: threading.Event() for name in ("store", "ui", "integrate")}
        release = threading.Event()
        def execute(request, cancel_event):
            name = request["task_id"]
            if name in opened:
                opened[name].set()
            if name in ("store", "ui"):
                release.wait(3)
            return fixture_handler(request, cancel_event)

        engine = self.start(execute)
        self.addCleanup(release.set)
        run_id = engine.create_run(REQUEST, "fork-join")["run"]["id"]
        self.assertTrue(opened["store"].wait(2) and opened["ui"].wait(2))
        self.assertFalse(opened["integrate"].is_set())
        state = engine.snapshot(run_id)
        engine.act(run_id, {"action": "pause", "expected_seq": state["run"]["snapshot_seq"]}, "pause")
        release.set()
        state = wait_for(engine, run_id, lambda value: value["counters"]["completed"] == 2)
        self.assertFalse(opened["integrate"].is_set())
        engine.act(run_id, {"action": "resume", "expected_seq": state["run"]["snapshot_seq"]}, "resume")
        self.assertTrue(opened["integrate"].wait(2))
        state = wait_for(engine, run_id, lambda value: bool(value["approvals"]))
        self.assertEqual({task["status"] for task in state["tasks"] if task["task_id"] == "build"}, {"PENDING"})

    def test_retries_get_new_attempt_ids_and_preserve_the_other_branch(self):
        def execute(request, cancel_event):
            if request["task_id"] == "store" and request["attempt_no"] == 1:
                return result(request, status="TIMED_OUT", error={
                    "code": "HOST_TIMEOUT", "message": "fixture timeout", "retryable": True,
                })
            return fixture_handler(request, cancel_event)

        engine = self.start(execute)
        run_id = engine.create_run(REQUEST, "retry-plan")["run"]["id"]
        state = wait_for(engine, run_id, lambda value: value["counters"]["failed"] == 1 and value["counters"]["completed"] == 1)
        original_ui = next(item["artifact_id"] for item in state["artifacts"] if item["producer_task_id"] == "ui")
        engine.act(run_id, {"action": "retry", "expected_seq": state["run"]["snapshot_seq"]}, "retry-store", task_id="store")
        state = wait_for(engine, run_id, lambda value: bool(value["approvals"]))
        attempts = [item for item in state["attempts"] if item["task_id"] == "store"]
        self.assertEqual([item["status"] for item in attempts], ["TIMED_OUT", "SUCCEEDED"])
        self.assertEqual(len({item["attempt_id"] for item in attempts}), 2)
        self.assertEqual([item["artifact_id"] for item in state["artifacts"] if item["producer_task_id"] == "ui"], [original_ui])

    def test_rejection_blocks_build_and_replaying_action_keeps_original_result(self):
        engine = self.start()
        run_id = engine.create_run(REQUEST, "reject-plan")["run"]["id"]
        state = wait_for(engine, run_id, lambda value: bool(value["approvals"]))
        rejection = {"action": "reject", "approval_id": state["approvals"][0]["approval_id"],
                     "expected_seq": state["run"]["snapshot_seq"], "reason": "revision needed"}
        result_once = engine.act(run_id, rejection, "reject", task_id="approve")
        self.assertEqual(engine.act(run_id, rejection, "reject", task_id="approve"), result_once)
        terminal = wait_for(engine, run_id, lambda value: value["run"]["status"] == "FAILED")
        self.assertNotIn("build", {item["task_id"] for item in terminal["attempts"]})
        with self.assertRaisesRegex(RuntimeError, "same|different|used"):
            engine.act(run_id, {**rejection, "reason": "changed"}, "reject", task_id="approve")

    def test_invalid_artifact_does_not_release_a_dependent_task(self):
        def execute(request, cancel_event):
            if request["task_id"] == "store":
                return result(request)
            return fixture_handler(request, cancel_event)

        engine = self.start(execute)
        run_id = engine.create_run(REQUEST, "invalid-output")["run"]["id"]
        terminal = wait_for(engine, run_id, lambda value: value["run"]["status"] == "FAILED")
        self.assertNotIn("integrate", {item["task_id"] for item in terminal["attempts"]})
        self.assertEqual(terminal["run"]["error"]["code"], "ARTIFACT_INVALID")

    def test_restart_marks_unacknowledged_attempt_without_automatically_rerunning(self):
        from prototype.wf_observe.execution.journal import ExecutionJournal

        journal = ExecutionJournal(Path(self.temp.name))
        created, _ = journal.create_run(make_plan(), key="interrupted-test", request=REQUEST)
        run_id = created["run"]["id"]
        journal.append_events(run_id, created["run"]["snapshot_seq"], [
            {"type": "task.ready", "task_id": "store", "payload": {}},
            {"type": "attempt.started", "task_id": "store", "attempt_id": "orphan", "payload": {"attempt_no": 1}},
        ])
        engine = self.start()
        state = engine.snapshot(run_id)
        self.assertEqual(state["run"]["status"], "INTERRUPTED")
        self.assertEqual(state["attempts"][0]["status"], "ABANDONED")
        self.assertEqual(len(state["attempts"]), 1)
        engine.act(run_id, {"action": "resume", "expected_seq": state["run"]["snapshot_seq"]}, "recover")
        state = wait_for(engine, run_id, lambda value: value["counters"]["completed"] == 1)
        engine.act(run_id, {"action": "retry", "expected_seq": state["run"]["snapshot_seq"]}, "retry-after-restart", task_id="store")
        state = wait_for(engine, run_id, lambda value: bool(value["approvals"]))
        self.assertEqual(len([item for item in state["attempts"] if item["task_id"] == "store"]), 2)

    def test_cancel_stops_dispatch_and_keeps_attempt_outcome(self):
        started = threading.Event()
        def execute(request, cancel_event):
            started.set()
            self.assertTrue(cancel_event.wait(3))
            return fixture_handler(request, cancel_event)

        engine = self.start(execute)
        run_id = engine.create_run(REQUEST, "cancel-plan")["run"]["id"]
        self.assertTrue(started.wait(2))
        state = engine.snapshot(run_id)
        engine.act(run_id, {"action": "cancel", "expected_seq": state["run"]["snapshot_seq"]}, "cancel")
        terminal = wait_for(engine, run_id, lambda value: value["run"]["status"] == "CANCELED")
        self.assertTrue(all(item["status"] == "ABANDONED" for item in terminal["attempts"]))
        self.assertNotIn("integrate", {item["task_id"] for item in terminal["attempts"]})
        self.assertEqual(terminal["allowed_actions"], [])

    def test_stale_action_is_rejected_before_state_changes(self):
        engine = self.start()
        run_id = engine.create_run(REQUEST, "stale-plan")["run"]["id"]
        state = wait_for(engine, run_id, lambda value: bool(value["approvals"]))
        with self.assertRaises(ExecutionError) as raised:
            engine.act(run_id, {"action": "cancel", "expected_seq": 1}, "stale-action")
        self.assertEqual(raised.exception.code, "STALE_SNAPSHOT")
        self.assertEqual(engine.snapshot(run_id)["run"]["snapshot_seq"], state["run"]["snapshot_seq"])

    def test_second_live_service_cannot_recover_runs_owned_by_first(self):
        engine = self.start()
        run_id = engine.create_run(REQUEST, "owned-plan")["run"]["id"]
        state = wait_for(engine, run_id, lambda value: bool(value["approvals"]))
        with self.assertRaises(ExecutionError) as raised:
            self.start()
        self.assertEqual(raised.exception.code, "EXECUTION_ALREADY_RUNNING")
        self.assertEqual(engine.snapshot(run_id)["run"]["snapshot_seq"], state["run"]["snapshot_seq"])

    def test_global_slots_are_reused_by_another_run(self):
        release = threading.Event()
        def blocked_worker(request, cancel_event):
            release.wait(3)
            return fixture_handler(request, cancel_event)

        engine = self.start(blocked_worker)
        self.addCleanup(release.set)
        first = engine.create_run(REQUEST, "process-owner-one")["run"]["id"]
        second = engine.create_run(REQUEST, "process-owner-two")["run"]["id"]
        self.assertEqual(len(engine.snapshot(first)["attempts"]), 2)
        self.assertEqual(engine.snapshot(second)["attempts"], [])
        release.set()
        wait_for(engine, second, lambda value: bool(value["approvals"]))
        wait_for(engine, first, lambda value: bool(value["approvals"]))

    def test_delivery_executor_uses_documented_single_argument_and_registered_refs(self):
        from prototype.wf_observe.execution.service import ExecutionService

        def coding(request, cancel_event):
            return fixture_handler(request, cancel_event)

        def delivery(request):
            signal = engine.attempt_cancellation(request["run_id"], request["task_id"], request["attempt_id"])
            self.assertFalse(signal.is_set())
            response = fixture_handler(request, signal)
            response["artifacts"] = [
                engine.register_artifact(
                    request["run_id"], request["task_id"], request["attempt_id"],
                    item["deliverable_id"], item["kind"], item["path"], item["source_commit"],
                )
                for item in response["artifacts"]
            ]
            return response

        engine = ExecutionService(
            self.temp.name, {}, resolver=FixedResolver(), coding_handler=coding,
            handlers={kind: delivery for kind in ("delivery.integrate", "delivery.test", "delivery.build")},
        )
        self.addCleanup(engine.close)
        run_id = engine.create_run({**REQUEST, "mode": "REAL"}, "delivery-wiring")["run"]["id"]
        state = wait_for(engine, run_id, lambda value: bool(value["approvals"]))
        engine.act(run_id, {
            "action": "approve", "expected_seq": state["run"]["snapshot_seq"],
            "approval_id": state["approvals"][0]["approval_id"], "reason": "fixture approval",
        }, "delivery-approval", task_id="approve")
        completed = wait_for(engine, run_id, lambda value: value["run"]["status"] == "SUCCEEDED")
        self.assertEqual({item["producer_task_id"] for item in completed["artifacts"]},
                         {"store", "ui", "integrate", "test", "approve", "build"})
