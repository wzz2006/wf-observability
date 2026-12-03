"""Phase 1 local acceptance tests. Providers/check runners here are explicit doubles."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from prototype.wf_observe.engineering_agent.__main__ import write_case_repo
from prototype.wf_observe.engineering_agent.cases import CASES
from prototype.wf_observe.engineering_agent.checks import CheckEvidence, DockerCheckRunner, sandbox_prerequisites
from prototype.wf_observe.engineering_agent.contracts import (
    AgentDefinition, AgentError, AgentRequest, Limits, ModelReply, ToolCall, WorkspacePermission,
)
from prototype.wf_observe.engineering_agent.provider import DeepSeekProvider, decode_reply
from prototype.wf_observe.engineering_agent.runtime import AgentRuntime


class ScenarioModel:
    def __init__(self, *turns, input_tokens=50, output_tokens=12):
        self.turns = iter(turns)
        self.calls = 0
        self.requests = []
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

    def complete(self, messages, tools, cap, budget):
        self.calls += 1
        self.requests.append(messages)
        responses = next(self.turns)
        return ModelReply(tuple(ToolCall(f"{self.calls}.{i}", name, args)
                                for i, (name, args) in enumerate(responses)),
                          self.input_tokens, self.output_tokens)


class FixtureChecks:
    """A text-based test double. Candidate Python is never imported by this class."""
    def __init__(self, *, leave_invalid=False, probe_error=None):
        self.calls = 0
        self.roots = []
        self.leave_invalid = leave_invalid
        self.probe_error = probe_error

    def probe(self, scratch, budget):
        if self.probe_error:
            raise AgentError(self.probe_error)

    def run(self, project, ids):
        self.calls += 1
        self.roots.append(project.root)
        good = not self.leave_invalid and "return sum(values)" in project.read("totals.py")
        return tuple(CheckEvidence(name, "PASSED" if good else "FAILED", 0 if good else 1,
                                   "CHECK_MATCHED" if good else "CHECK_EXPECTATION_MISMATCH",
                                   "Sum the selected integer values") for name in ids)


def tool(name, **args):
    return [(name, args)]


EDIT = tool("apply_patch", path="totals.py", old="    raise NotImplementedError", new="    return sum(values)")
SUBMIT = tool("submit_result", summary="Candidate for subtotal")


class EngineeringRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = self.root / "repo"
        self.workspaces = self.root / "work"
        self.out = self.root / "artifacts"
        self.workspaces.mkdir()
        self.out.mkdir()
        base = write_case_repo(repo, CASES["A"])
        self.request = AgentRequest(
            "Implement subtotal", ("Correct sum",), repo, base,
            WorkspacePermission(frozenset({"README.md", "totals.py"}), frozenset({"totals.py"})),
            ("subtotal",), self.out, "Fixture Python repository",
            run_id="run-1", task_id="task-1", attempt_id="attempt-1",
        )
        self.events = []
        self.checker = FixtureChecks()

    def execute(self, model, *, request=None, checker=None, limits=None, cancel=None):
        runtime = AgentRuntime(model, checker or self.checker, self.workspaces, limits=limits,
                               event_sink=self.events.append)
        return runtime.run(AgentDefinition(), request or self.request, cancel)

    def test_successful_multiturn_with_real_git_patch_and_complete_events(self):
        model = ScenarioModel(
            [("list_files", {"prefix": ""}), ("search_code", {"query": "subtotal", "prefix": ""})],
            tool("read_file", path="totals.py", start_line=1, end_line=2), EDIT,
            tool("git_diff"), tool("run_checks"), SUBMIT,
        )
        result = self.execute(model)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(self.checker.calls, 2)
        self.assertEqual(result.usage["tool_calls"], 7)
        self.assertEqual(result.summary, "Candidate for subtotal")
        self.assertNotEqual(*self.checker.roots)
        self.assertIn("raise NotImplementedError", (self.request.repo / "totals.py").read_text())
        patch_bytes = result.artifact.path.read_bytes()
        self.assertIn(b"+    return sum(values)", patch_bytes)
        self.assertEqual(result.artifact.sha256, hashlib.sha256(patch_bytes).hexdigest())
        self.assertFalse(list(self.workspaces.iterdir()))
        self.assertEqual(self.events[0]["type"], "agent.started")
        self.assertEqual(self.events[-1]["type"], "agent.completed")
        self.assertEqual([e["seq"] for e in self.events], list(range(1, len(self.events) + 1)))
        self.assertTrue(all(e["attempt_id"] == "attempt-1" and e["step_id"] for e in self.events))
        self.assertEqual({e["session_id"] for e in self.events}, {result.session_id})
        self.assertEqual([e["payload"]["phase"] for e in self.events if e["type"] == "agent.validation.completed"],
                         ["self_check", "independent"])
        self.assertNotIn("return sum(values)", json.dumps(self.events))

    def test_invalid_arguments_and_read_scope_produce_tool_denials(self):
        model = ScenarioModel(
            tool("read_file", path="totals.py", start_line=True, end_line=2),
            tool("read_file", path="../outside", start_line=1, end_line=2),
            tool("read_file", path="private.txt", start_line=1, end_line=2), EDIT, SUBMIT,
        )
        result = self.execute(model)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual([e["payload"]["code"] for e in self.events if e["type"] == "agent.tool.denied"],
                         ["INVALID_TOOL_ARGUMENTS", "PATH_DENIED", "PATH_DENIED"])
        self.assertIn("INVALID_TOOL_ARGUMENTS", json.dumps(model.requests[1]))

    def test_denies_modifying_protected_file_and_creates_authorized_file(self):
        request = replace(self.request, permission=WorkspacePermission(
            self.request.permission.read_paths, frozenset({"totals.py", "new.py"})))
        model = ScenarioModel(
            tool("apply_patch", path="README.md", old="Tiny pricing module", new="Tampered"),
            tool("create_file", path="new.py", content="VALUE = 42\n"),
            EDIT, SUBMIT,
        )
        result = self.execute(model, request=request)
        self.assertEqual(result.status, "SUCCEEDED")
        patch_text = result.artifact.path.read_text()
        self.assertIn("new file mode", patch_text)
        self.assertNotIn("README.md", patch_text)
        self.assertIn("PATH_DENIED", json.dumps(model.requests[1]))

    def test_independent_validation_rejects_external_workspace_edit(self):
        class ContaminatingModel(ScenarioModel):
            def complete(inner, messages, schemas, cap, budget):
                if not inner.calls:
                    target = next(self.workspaces.glob("*/checkout/README.md"))
                    target.write_text("Unauthorized mutation", encoding="utf-8")
                return super().complete(messages, schemas, cap, budget)

        result = self.execute(ContaminatingModel(EDIT, SUBMIT), limits=Limits(repairs=0))
        self.assertEqual(result.reason, "INDEPENDENT_VALIDATION_FAILED")
        self.assertEqual(self.checker.calls, 0)
        self.assertFalse((self.out / "patch.diff").exists())
        self.assertIn("WRITE_SCOPE_VIOLATION", json.dumps(self.events))

    def test_failure_and_repair_with_structured_feedback(self):
        wrong = tool("apply_patch", path="totals.py", old="raise NotImplementedError", new="return 0")
        repair = tool("apply_patch", path="totals.py", old="return 0", new="return sum(values)")
        model = ScenarioModel(wrong, SUBMIT, tool("inspect_failure"), repair, SUBMIT)
        result = self.execute(model)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertIn("CHECK_EXPECTATION_MISMATCH", json.dumps(model.requests[2]))
        self.assertIn("agent.repair.started", {event["type"] for event in self.events})
        self.assertEqual(self.checker.calls, 2)

    def test_failed_independent_acceptance_never_publishes(self):
        model = ScenarioModel(EDIT, SUBMIT)
        result = self.execute(model, checker=FixtureChecks(leave_invalid=True), limits=Limits(repairs=0))
        self.assertEqual(result.reason, "INDEPENDENT_VALIDATION_FAILED")
        self.assertFalse((self.out / "patch.diff").exists())

    def test_no_patch_cannot_succeed(self):
        result = self.execute(ScenarioModel(SUBMIT), limits=Limits(repairs=0))
        self.assertEqual(result.reason, "INDEPENDENT_VALIDATION_FAILED")
        self.assertIn("NO_CHANGES", json.dumps(self.events))

    def test_model_failure(self):
        class FailedModel:
            def complete(self, *args):
                raise AgentError("MODEL_HTTP_503")
        result = self.execute(FailedModel())
        self.assertEqual(result.reason, "MODEL_HTTP_503")
        self.assertEqual(self.events[-2]["type"], "agent.model.completed")
        self.assertEqual(self.events[-2]["payload"]["status"], "ERROR")

    def test_model_and_tool_budgets(self):
        model = ScenarioModel(tool("list_files", prefix=""))
        result = self.execute(model, limits=Limits(model_calls=1))
        self.assertEqual(result.reason, "MODEL_CALL_BUDGET")
        self.assertEqual(model.calls, 1)
        result = self.execute(ScenarioModel(EDIT + SUBMIT), limits=Limits(tool_calls=1))
        self.assertEqual(result.reason, "TOOL_CALL_BUDGET")
        self.assertEqual(result.usage["tool_calls"], 0)

    def test_token_budget_preflight_and_actual_usage(self):
        model = ScenarioModel(EDIT, input_tokens=90_000)
        result = self.execute(model)
        self.assertEqual(result.reason, "TOKEN_BUDGET")
        self.assertEqual(result.usage["tool_calls"], 0)
        next_model = ScenarioModel(SUBMIT)
        self.assertEqual(self.execute(next_model, limits=Limits(total_tokens=500)).reason, "TOKEN_BUDGET")
        self.assertEqual(next_model.calls, 0)

    def test_repeated_actions_and_no_progress(self):
        turn = tool("list_files", prefix="")
        self.assertEqual(self.execute(ScenarioModel(turn, turn, turn)).reason, "REPEATED_ACTION")
        model = ScenarioModel(turn, tool("search_code", query="not found", prefix=""))
        self.assertEqual(self.execute(model, limits=Limits(idle_steps=2)).reason, "NO_PROGRESS")

    def test_repeated_patch_across_workspace_revisions_stops(self):
        revert = tool("apply_patch", path="totals.py", old="return sum(values)", new="raise NotImplementedError")
        model = ScenarioModel(EDIT, revert, EDIT)
        result = self.execute(model, limits=Limits(repeat_limit=2))
        self.assertEqual(result.reason, "REPEATED_ACTION")
        self.assertEqual(result.usage["tool_calls"], 2)
        self.assertFalse((self.out / "patch.diff").exists())

    def test_user_cancel_during_request(self):
        cancel = Event()

        class PendingModel:
            def complete(self, messages, tools, cap, budget):
                cancel.set()
                budget.check()

        result = self.execute(PendingModel(), cancel=cancel)
        self.assertEqual((result.status, result.reason), ("CANCELED", "USER_CANCELED"))
        self.assertEqual(self.events[-1]["type"], "agent.canceled")
        self.assertFalse(list(self.workspaces.iterdir()))

    def test_prohibits_execution_without_sandbox_probe(self):
        model = ScenarioModel(EDIT, SUBMIT)
        result = self.execute(model, checker=FixtureChecks(probe_error="SANDBOX_PROBE_FAILED"))
        self.assertEqual((result.status, result.reason), ("BLOCKED", "SANDBOX_PROBE_FAILED"))
        self.assertEqual(model.calls, 0)
        self.assertFalse((self.out / "patch.diff").exists())

    def test_prohibits_reading_hardlinks(self):
        class LinkingModel(ScenarioModel):
            def complete(inner, messages, schemas, cap, budget):
                if not inner.calls:
                    import os
                    outside = self.root / "outside.txt"
                    outside.write_text("outside", encoding="utf-8")
                    target = next(self.workspaces.glob("*/checkout/README.md"))
                    target.unlink()
                    os.link(outside, target)
                return super().complete(messages, schemas, cap, budget)

        model = LinkingModel(tool("read_file", path="README.md", start_line=1, end_line=1), EDIT, SUBMIT)
        result = self.execute(model, limits=Limits(repairs=0))
        self.assertIn("PATH_DENIED", json.dumps(model.requests[1]))
        self.assertNotIn('"text":"outside"', json.dumps(model.requests))
        self.assertEqual(result.reason, "INDEPENDENT_VALIDATION_FAILED")


class NativeContractsTests(unittest.TestCase):
    def test_native_tool_call_decoding_rejects_duplicate_arguments(self):
        reply = decode_reply({"usage": {"prompt_tokens": 100, "completion_tokens": 24},
                              "choices": [{"message": {"reasoning_content": "private", "tool_calls": [{
                                  "id": "call", "type": "function",
                                  "function": {"name": "list_files", "arguments": '{"prefix":"","prefix":"foo"}'},
                              }]}}]})
        self.assertEqual(reply.calls, (ToolCall("call", "list_files", None),))
        self.assertNotIn("private", repr(reply))

    def test_sandbox_preflight_rejects_absent_docker_and_mutable_tag(self):
        with patch("prototype.wf_observe.engineering_agent.checks.shutil.which", return_value=None):
            self.assertEqual(sandbox_prerequisites("python:3"), [
                "SANDBOX_DOCKER_NOT_FOUND", "SANDBOX_IMAGE_ID_REQUIRED",
            ])

    def test_container_arguments_enforce_boundary(self):
        scratch = Path(tempfile.gettempdir()).resolve()
        runner = object.__new__(DockerCheckRunner)
        runner.image = "sha256:" + "a" * 64
        with patch.object(runner, "_docker", side_effect=[(0, b"candidate"), (0, b""), (0, b"")]) as docker:
            from prototype.wf_observe.execution.workspace import Budget
            runner._execute("print(3)", scratch, scratch, Budget.start(60, Event()))
        args = docker.call_args_list[0].args[0]
        self.assertIn("--network=none", args)
        self.assertIn("--read-only", args)
        self.assertIn("--cap-drop=ALL", args)
        self.assertIn("--pull=never", args)
        self.assertIn(f"type=bind,source={scratch},target=/project,readonly", args)
        self.assertIn("--user=65534:65534", args)
        self.assertIn("rm", docker.call_args_list[1].args[0])

    def test_deepseek_provider_sends_native_tool_request_and_ignores_reasoning(self):
        from prototype.wf_observe.execution.workspace import Budget

        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "local-test-key"}):
            provider = DeepSeekProvider(model="wire-test-model")
        response = {
            "usage": {"prompt_tokens": 30, "completion_tokens": 5},
            "choices": [{"message": {
                "reasoning_content": "ignored",
                "tool_calls": [{"id": "native-1", "type": "function",
                                "function": {"name": "list_files", "arguments": '{"prefix":""}'}}],
            }}],
        }
        with patch("prototype.wf_observe.engineering_agent.provider.run_process",
                   return_value=(0, json.dumps(response).encode())) as transport:
            message = {"role": "user", "content": "Review fixture"}
            tools = [{"type": "function", "function": {"name": "list_files"}}]
            reply = provider.complete([message], tools, 100, Budget.start(30, Event()))
        payload = json.loads(transport.call_args.kwargs["payload"])
        self.assertEqual(payload["messages"], [message])
        self.assertEqual(payload["tools"], tools)
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertEqual(payload["max_tokens"], 100)
        self.assertEqual(reply, ModelReply((ToolCall("native-1", "list_files", {"prefix": ""}),), 30, 5))
        self.assertNotIn("local-test-key", json.dumps(payload))
