"""C1 冻结来源解析与绑定校验的独立测试。"""

import hashlib
import json
import threading
import unittest
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prototype.wf_observe.execution.sources import ExecutionError, SourceResolver


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def task(task_id, *dependency_outputs, deliverables):
    return {
        "task_id": task_id, "name": f"开发任务 {task_id}", "description": "处理计划指定的工作。",
        "stage": "implement", "category": "software", "assigned_role": "engineer",
        "priority": "high", "rationale": "", "assumptions": [], "estimated_effort": None,
        "dependencies": list(dict.fromkeys(source for source, _ in dependency_outputs)),
        "inputs": [{"kind": "spec", "requirement_id": "REQ1"}] + [
            {"kind": "task", "task_id": source, "deliverable_id": output}
            for source, output in dependency_outputs
        ],
        "deliverables": [{"id": item, "text": item} for item in deliverables],
        "source_requirement_ids": ["REQ1"], "acceptance_criteria": ["验证通过。"],
    }


def bound(task_id, executor, *, outputs, paths=(), checks=()):
    return {"task_id": task_id, "executor_id": executor, "write_paths": list(paths),
            "check_ids": list(checks), "outputs": [
                {"deliverable_id": key, "kind": kind} for key, kind in outputs
            ]}


class ContractFixture:
    def __init__(self, *, delivery=True):
        self.request = {"session_id": "session-1", "draft_id": "draft-1",
                        "plan_revision_id": "plan-1", "binding_id": "binding-1", "mode": "REAL"}
        self.config = {
            "discussion_url": "http://discussion.test:8081",
            "planning_url": "http://planning.test:8082",
            "profiles": {"desktop-software-v1": {
                "id": "desktop-software-v1", "version": "1.0.0",
                "execution": {"max_concurrency": 2, "max_attempts": 2, "task_timeout_seconds": 600},
                "approvals": [{"id": "release", "stage_id": "implement", "required_role": "reviewer",
                               "reason": "核对验收证据"}] if delivery else [],
            }},
            "targets": {"desktop-todo": {"repo": "local-repo", "base_commit": "a" * 40,
                                         "max_agent_launches": 3, "codex_command": ["codex"],
                                         "check_commands": {"todo.unit": ["python", "-m", "unittest"]}}},
        }
        self.content = {
            "schema_version": "1.0", "product_name": "桌面待办", "background": "个人任务管理。",
            "goals": ["管理待办"], "target_users": ["学生"], "technical_constraints": [],
            "development_constraints": [], "delivery_requirements": ["提供程序"],
            "acceptance_criteria": ["可保存待办"], "supplemental_text": "", "confirmed_assumptions": [],
            "requirements": [{"id": "REQ1", "kind": "functional", "text": "保存待办。",
                              "priority": "must", "acceptance_criteria": ["重启仍可见。"]}],
        }
        self.signoff = {"session_id": "session-1", "draft_id": "draft-1", "review_id": "review-1",
                        "review_verdict": "PASS", "draft_version": 1, "input_version": 1,
                        "confirmed_at": "2026-12-03T05:00:00Z", "content_hash": digest(self.content)}
        self.spec = {"id": "spec-1", "hash": digest(self.content), "content": deepcopy(self.content)}
        tasks = [task("T01", deliverables=["store"])]
        bindings = [bound("T01", "coding.codex", outputs=[("store", "patch")],
                          paths=["todo/store.py"], checks=["todo.unit"])]
        if delivery:
            tasks.extend([
                task("T02", deliverables=["ui"]),
                task("T03", ("T01", "store"), ("T02", "ui"), deliverables=["source"]),
                task("T04", ("T03", "source"), deliverables=["test"]),
                task("T05", ("T03", "source"), ("T04", "test"), deliverables=["approval"]),
                task("T06", ("T03", "source"), ("T04", "test"), ("T05", "approval"),
                     deliverables=["exe", "manifest"]),
            ])
            bindings.extend([
                bound("T02", "coding.codex", outputs=[("ui", "patch")], paths=["todo/ui.py"], checks=["todo.unit"]),
                bound("T03", "delivery.integrate", outputs=[("source", "source_revision")]),
                bound("T04", "delivery.test", outputs=[("test", "test_report")]),
                bound("T05", "human.approval", outputs=[("approval", "approval_record")]),
                bound("T06", "delivery.build", outputs=[("exe", "executable"), ("manifest", "delivery_manifest")]),
            ])
        self.plan = {"id": "plan-1", "spec_revision_id": "spec-1", "tasks": list(reversed(tasks)),
                     "policy_snapshot": None, "source": "MANUAL", "origin_mode": "NONE",
                     "planning_run_id": None, "confirmed_assumption_ids": [],
                     "validation_report": {"valid": True}, "ordered_task_ids": [t["task_id"] for t in tasks]}
        self.bundle = {"schema_version": "1.0", "spec_snapshot": deepcopy(self.content), "policy_snapshot": None,
                       "plan_revision": self.plan, "layout": {"positions": {"T01": {"x": 2, "y": 2}}}}
        self.binding = {"schema_version": "1.0", "id": "binding-1", "plan_revision_id": "plan-1",
                        "profile_id": "desktop-software-v1", "profile_version": "1.0.0", "target_id": "desktop-todo",
                        "created_at": "2026-12-03T05:00:00Z", "tasks": bindings}
        self.rehash()
        self.routes = {
            "/api/v1/discussions/session-1/handoffs/draft-1": self.signoff,
            "/api/v1/plan-revisions/plan-1/export": self.bundle,
            "/api/v1/spec-revisions/spec-1": self.spec,
            "/api/v1/plan-revisions/plan-1/execution-bindings/binding-1": self.binding,
        }

    def rehash(self):
        self.plan["hash"] = digest({
            "spec_revision_id": self.plan["spec_revision_id"],
            "tasks": sorted(self.plan["tasks"], key=lambda item: item["task_id"]),
            "policy": self.plan["policy_snapshot"], "source": self.plan["source"],
            "origin_mode": self.plan["origin_mode"],
            "confirmed_assumption_ids": sorted(self.plan["confirmed_assumption_ids"]),
        })
        self.binding["plan_hash"] = self.plan["hash"]
        self.binding["binding_hash"] = digest({
            key: self.binding[key] for key in (
                "schema_version", "plan_revision_id", "plan_hash", "profile_id", "profile_version", "target_id", "tasks"
            )
        })

    def resolver(self):
        def fetch(url):
            base, path = url.split("/api/v1/")
            expected = "discussion_url" if path.startswith("discussions/") else "planning_url"
            if base != self.config[expected]:
                raise AssertionError("unexpected source host")
            return self.routes["/api/v1/" + path]
        return SourceResolver(self.config, fetch_json=fetch)


class ExecutionSourcesTest(unittest.TestCase):
    def assert_error(self, example, code, path=None, status=422):
        with self.assertRaises(ExecutionError) as caught:
            example.resolver().resolve(example.request)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(caught.exception.status, status)
        if path:
            self.assertEqual(caught.exception.path, path)

    def test_freezes_upstream_versions_and_delivery_graph(self):
        example = ContractFixture()
        example.binding["tasks"].reverse()
        result = example.resolver().resolve(example.request)
        self.assertEqual(result["context"]["correlation_id"], "session-1")
        self.assertEqual(result["context"]["plan_hash"], example.plan["hash"])
        self.assertEqual(result["context"]["binding_hash"], example.binding["binding_hash"])
        self.assertEqual(result["context"]["origin_mode"], "NONE")
        self.assertEqual(result["context"]["base_commit"], "a" * 40)
        self.assertTrue(result["context"]["approval_required"])
        self.assertEqual(result["ordered_task_ids"], [f"T{i:02}" for i in range(1, 7)])
        self.assertEqual(result["tasks"][0]["task_id"], "T06")
        self.assertEqual(result["bindings"]["T06"]["executor_id"], "delivery.build")
        self.assertEqual(result["max_concurrency"], 2)
        self.assertEqual(result["max_attempts"], 2)
        self.assertEqual(result["timeout_seconds"], 600)
        self.assertEqual(result["source"]["profile"], example.config["profiles"]["desktop-software-v1"])
        self.assertEqual(set(result["source"]), {"signoff", "spec", "plan_bundle", "binding", "profile", "read_at"})
        example.signoff["review_id"] = "changed"
        self.assertEqual(result["source"]["signoff"]["review_id"], "review-1")

    def test_accepts_standalone_real_coding_profile(self):
        example = ContractFixture(delivery=False)
        result = example.resolver().resolve(example.request)
        self.assertEqual(result["context"]["mode"], "REAL")
        self.assertFalse(result["context"]["approval_required"])
        self.assertEqual(result["ordered_task_ids"], ["T01"])

    def test_rejects_client_selected_origins_and_path_traversal_ids(self):
        example = ContractFixture()
        example.request["planning_url"] = "http://unexpected.test"
        self.assert_error(example, "SOURCE_MISMATCH", "/planning_url")
        del example.request["planning_url"]
        for malicious in ("..", "../plan-1", "plan-1?other=x", "a%2fb", "https://example.test"):
            with self.subTest(malicious=malicious):
                example.request["plan_revision_id"] = malicious
                self.assert_error(example, "SOURCE_MISMATCH", "/plan_revision_id")

    def test_rejects_ids_and_unconfirmed_or_tampered_sources(self):
        for source, key, value, path in (
            ("signoff", "draft_id", "wrong", "/draft_id"),
            ("signoff", "review_verdict", "FAIL", "/signoff/review_verdict"),
            ("signoff", "confirmed_at", "2026-12-03", "/signoff/confirmed_at"),
            ("spec", "id", "wrong", "/spec_revision_id"),
            ("spec", "hash", "b" * 64, "/spec/hash"),
            ("bundle", "spec_snapshot", {"requirements": []}, "/plan_bundle/spec_snapshot"),
            ("plan", "id", "wrong", "/plan_revision_id"),
            ("plan", "hash", "b" * 64, "/plan_bundle/plan_revision/hash"),
            ("binding", "plan_revision_id", "wrong", "/binding/plan_revision_id"),
            ("binding", "binding_hash", "b" * 64, "/binding/binding_hash"),
        ):
            with self.subTest(source=source, field=key):
                example = ContractFixture()
                getattr(example, source)[key] = value
                self.assert_error(example, "SOURCE_MISMATCH", path)

    def test_rejects_invalid_order_and_missing_deliverables_even_with_fresh_hashes(self):
        example = ContractFixture()
        example.plan["ordered_task_ids"].reverse()
        self.assert_error(example, "INVALID_BINDING", "/plan_bundle/plan_revision/ordered_task_ids")
        example = ContractFixture()
        example.plan["tasks"][0]["inputs"][1]["deliverable_id"] = "missing"
        example.rehash()
        self.assert_error(example, "INVALID_BINDING", "/plan_bundle/plan_revision/tasks/0/inputs/1")

    def test_rejects_cycle_even_with_fresh_hash(self):
        example = ContractFixture()
        example.plan["tasks"][-1]["dependencies"] = ["T06"]
        example.rehash()
        self.assert_error(example, "INVALID_BINDING", "/plan_bundle/plan_revision/ordered_task_ids")

    def test_rejects_unregistered_checks_and_invalid_write_paths(self):
        for filename in ("../outside.py", "C:/store.py", "todo\\store.py", "todo/./store.py", "todo/NUL.py",
                         "todo/com¹.py", ".GiT/config", "todo/store.py ", "todo/*.py", "todo/store.py:stream",
                         "todo/STORE.PY", "Todo/ui.py", "todo/store.py/new.py", f"todo/{'a' * 256}.py"):
            with self.subTest(filename=filename):
                example = ContractFixture()
                example.binding["tasks"][1]["write_paths"] = [filename]
                example.rehash()
                self.assert_error(example, "INVALID_BINDING", "/binding/tasks/1/write_paths/0")
        example = ContractFixture()
        example.binding["tasks"][0]["check_ids"] = ["missing-check"]
        example.rehash()
        self.assert_error(example, "INVALID_BINDING", "/binding/tasks/0/check_ids/0")

    def test_rejects_wrong_artifact_kinds_and_build_without_approval(self):
        example = ContractFixture()
        example.binding["tasks"][0]["outputs"][0]["kind"] = "test_report"
        example.rehash()
        self.assert_error(example, "INVALID_BINDING", "/binding/tasks/0/outputs")
        example = ContractFixture()
        example.plan["tasks"][0]["inputs"].pop()
        example.rehash()
        self.assert_error(example, "INVALID_BINDING", "/plan_bundle/plan_revision/tasks/0/inputs")

    def test_rejects_excessive_profile_limits_and_insufficient_launch_budget(self):
        example = ContractFixture()
        example.config["targets"]["desktop-todo"]["max_agent_launches"] = 1
        self.assert_error(example, "INVALID_BINDING", "/binding/target_id")
        example = ContractFixture()
        example.config["profiles"]["desktop-software-v1"]["execution"]["max_concurrency"] = 3
        self.assert_error(example, "INVALID_BINDING", "/profile/execution/max_concurrency")

    def test_reads_utf8_http_sources_and_refuses_redirects_and_missing_records(self):
        example = ContractFixture()
        seen = []
        status_by_path = {}
        body_by_path = {}
        oversized_paths = set()

        class SourcesHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                status = status_by_path.get(self.path, 200)
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/redirected")
                self.send_header("Content-Type", "application/json")
                if self.path in oversized_paths:
                    self.send_header("Content-Length", "999999999")
                self.end_headers()
                if status == 200 and self.path not in oversized_paths:
                    body = body_by_path.get(self.path)
                    if body is None:
                        body = json.dumps(example.routes[self.path], ensure_ascii=False).encode("utf-8")
                    self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), SourcesHandler))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        example.config.update(discussion_url=url, planning_url=url)
        resolver = SourceResolver(example.config)
        self.assertEqual(resolver.resolve(example.request)["context"]["spec_hash"], digest(example.content))
        self.assertCountEqual(seen, example.routes)
        handoff_path = next(iter(example.routes))
        for status, code, expected in ((302, "SOURCE_MISMATCH", 422), (404, "SOURCE_MISMATCH", 422),
                                       (503, "SOURCE_UNAVAILABLE", 503)):
            with self.subTest(status=status):
                seen.clear()
                status_by_path[handoff_path] = status
                with self.assertRaises(ExecutionError) as caught:
                    resolver.resolve(example.request)
                self.assertEqual((caught.exception.code, caught.exception.status), (code, expected))
                self.assertEqual(caught.exception.retryable, status == 503)
                self.assertNotIn("/redirected", seen)
        status_by_path.clear()
        body_by_path[handoff_path] = b'{"session_id":"session-1","session_id":"other"}'
        with self.assertRaises(ExecutionError) as caught:
            resolver.resolve(example.request)
        self.assertEqual(caught.exception.code, "SOURCE_MISMATCH")
        oversized_paths.add(handoff_path)
        with self.assertRaises(ExecutionError) as caught:
            resolver.resolve(example.request)
        self.assertEqual(caught.exception.code, "SOURCE_MISMATCH")


if __name__ == "__main__":
    unittest.main()
