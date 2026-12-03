"""FlowStudio's model-driven engineering loop and independent acceptance."""
from collections import Counter
import re
from threading import Event
import time

from ..execution.workspace import ExecutionError, detached_workspace, git_command, is_reparse
from .contracts import AgentError, AgentResult, ExecutionBudget, Limits
from .project import Project, scoped_path
from .session import AgentSession, ContextBuilder, wire
from .tools import WRITE_TOOLS, ToolRegistry


def elapsed(start):
    return round((time.monotonic() - start) * 1000)


class Validation:
    def __init__(self, project, runner, session, repairs):
        self.project = project
        self.runner = runner
        self.session = session
        self.repairs_left = repairs
        self.last_failure = None
        self.checks = ()
        self.patch = None
        self.summary = None

    def checks_for(self, phase, snapshot_project=None):
        start = time.monotonic()
        checks = self.runner.run(snapshot_project or self.project, self.project.request.check_ids)
        if tuple(check.check_id for check in checks) != self.project.request.check_ids:
            raise AgentError("CHECK_RECEIPT_INVALID")
        passed = all(check.status == "PASSED" and type(check.exit_code) is int and check.exit_code == 0
                     for check in checks)
        self.session.event("agent.validation.completed", phase=phase, passed=passed, duration_ms=elapsed(start),
                           checks=[{"check_id": check.check_id, "status": check.status,
                                    "exit_code": check.exit_code, "detail": check.detail} for check in checks])
        if not passed:
            failed = [check.to_dict() for check in checks if check.status != "PASSED" or check.exit_code != 0]
            self.last_failure = {"phase": phase, "code": "CHECK_FAILED", "checks": failed[:8]}
        return passed, checks

    def self_check(self):
        passed, checks = self.checks_for("self_check")
        return {"passed": passed, "checks": [check.to_dict() for check in checks]}

    def submit(self, summary):
        try:
            patch = self.project.verified_patch()
        except ExecutionError as exc:
            if exc.status != "FAILED" or exc.code not in {"NO_CHANGES", "WRITE_SCOPE_VIOLATION", "PATCH_TOO_LARGE"}:
                raise
            self.session.event("agent.validation.completed", phase="independent", passed=False, code=exc.code)
            self.last_failure = {"phase": "independent", "code": exc.code}
            return self.repair()
        request, budget = self.project.request, self.project.budget
        work_root = self.project.root.parent.parent
        with detached_workspace(request.repo, work_root, request.base_commit, budget) as (checkout, _):
            git_command(checkout, budget, "apply", "--whitespace=nowarn", "-", payload=patch,
                        error=ExecutionError("PATCH_REPLAY_FAILED", "Candidate cannot be replayed on the frozen baseline"))
            replay = Project(checkout, self.project.scratch, request, budget)
            passed, self.checks = self.checks_for("independent", replay)
        if not passed:
            return self.repair()
        if patch != self.project.verified_patch():
            raise AgentError("PATCH_CHANGED_DURING_VALIDATION")
        self.patch = patch
        self.summary = summary
        return {"candidate_verified": True}

    def repair(self):
        if not self.repairs_left:
            raise AgentError("INDEPENDENT_VALIDATION_FAILED")
        self.repairs_left -= 1
        self.session.event("agent.repair.started", reason=self.last_failure["code"], remaining=self.repairs_left)
        return {"candidate_verified": False, "failure": self.last_failure}


def validate_request(definition, request, work_root):
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", request.base_commit):
        raise AgentError("INVALID_BASE_COMMIT")
    if not request.goal.strip() or not request.acceptance or any(not value.strip() for value in request.acceptance):
        raise AgentError("INVALID_TASK")
    if not request.check_ids or len(set(request.check_ids)) != len(request.check_ids) or len(request.check_ids) > 12:
        raise AgentError("INVALID_CHECK_REGISTRY")
    paths = request.permission.read_paths | request.permission.write_paths
    if not request.permission.write_paths or len(paths) > 256 or len({p.casefold() for p in paths}) != len(paths):
        raise AgentError("INVALID_PATH_SCOPE")
    for name in paths:
        if len(name) > 256:
            raise AgentError("INVALID_PATH_SCOPE")
        scoped_path(name)
    roots = (request.repo, request.output_dir, work_root)
    for index, root in enumerate(roots):
        if (not root.is_absolute() or root != root.resolve() or not root.is_dir()
                or is_reparse(root.lstat())
                or any(root.is_relative_to(other) or other.is_relative_to(root) for other in roots[:index])):
            raise AgentError("INVALID_WORKSPACE_ROOTS")
    if "submit_result" not in definition.tools or not definition.allow_writes:
        raise AgentError("INVALID_ENGINEERING_DEFINITION")
    if (request.output_dir / "patch.diff").exists():
        raise AgentError("OUTPUT_ALREADY_EXISTS")


class AgentRuntime:
    def __init__(self, provider, checker, workspace_root, *, limits=None, event_sink=None):
        self.provider = provider
        self.checker = checker
        self.workspace_root = workspace_root
        self.limits = limits or Limits()
        self.event_sink = event_sink if event_sink is not None else lambda event: None

    def run(self, definition, request, cancel=None):
        budget = ExecutionBudget(self.limits, cancel if cancel is not None else Event())
        session = AgentSession(definition, request, self.event_sink)
        status, reason = "FAILED", "EXECUTION_ERROR"
        artifact = None
        validation = None
        start = time.monotonic()
        session.event("agent.started", base_commit=request.base_commit)
        try:
            validate_request(definition, request, self.workspace_root)
            with detached_workspace(request.repo, self.workspace_root, request.base_commit, budget.clock) as pair:
                project = Project(*pair, request, budget.clock)
                self.checker.probe(project.scratch, budget.clock)
                validation = Validation(project, self.checker, session, self.limits.repairs)
                if request.baseline_feedback:
                    validation.checks_for("baseline")
                registry = ToolRegistry(definition, project, validation)
                self._loop(project, validation, registry, session, budget)
            artifact = project.publish(validation.patch)
            status, reason = "SUCCEEDED", "INDEPENDENT_VALIDATION_PASSED"
        except ExecutionError as exc:
            status = {"ABANDONED": "CANCELED", "TIMED_OUT": "TIMED_OUT"}.get(exc.status, "FAILED")
            reason = "USER_CANCELED" if status == "CANCELED" else exc.code
        except AgentError as exc:
            reason = exc.code
            if reason.startswith("SANDBOX_"):
                status = "BLOCKED"
        except OSError:
            reason = "WORKSPACE_IO_ERROR"
        terminal = {"SUCCEEDED": "agent.completed", "CANCELED": "agent.canceled"}.get(status, "agent.failed")
        session.event(terminal, status=status, reason=reason, duration_ms=elapsed(start), usage=budget.usage(),
                      artifact_sha256=artifact.sha256 if artifact else None)
        return AgentResult(status, reason, session.session_id, budget.usage(), artifact,
                           validation.checks if validation else (),
                           validation.summary if artifact else None)

    def _loop(self, project, validation, registry, session, budget):
        schemas = registry.schemas()
        builder = ContextBuilder(session, self.limits, schemas)
        seen_ids = set()
        fingerprints = Counter()
        idle = 0
        while validation.patch is None:
            session.step += 1
            revision = project.revision
            messages = builder.build(revision, validation.last_failure)
            cap = budget.reserve_model(len(wire([messages, schemas])))
            started = time.monotonic()
            session.event("agent.model.started", request_no=budget.model_calls, output_token_cap=cap)
            try:
                reply = self.provider.complete(messages, schemas, cap, budget.clock)
                budget.clock.check()
                budget.settle(reply, cap)
            except (AgentError, ExecutionError) as exc:
                session.event("agent.model.completed", status="ERROR", code=exc.code,
                              duration_ms=elapsed(started), usage=budget.usage())
                raise
            session.event("agent.model.completed", status="OK", duration_ms=elapsed(started),
                          input_tokens=reply.input_tokens, output_tokens=reply.output_tokens,
                          tool_count=len(reply.calls))
            calls = reply.calls
            if not calls:
                raise AgentError("MODEL_RETURNED_NO_TOOL_CALLS")
            ids = {call.call_id for call in calls}
            if len(ids) != len(calls) or ids & seen_ids or "" in ids:
                raise AgentError("DUPLICATE_TOOL_CALL_ID")
            seen_ids.update(ids)
            budget.admit_tools(len(calls))
            results = []
            for call in calls:
                budget.clock.check()
                scope = None if call.name in WRITE_TOOLS else project.revision
                key = (scope, call.name, wire(call.arguments))
                fingerprints[key] += 1
                if fingerprints[key] >= self.limits.repeat_limit:
                    raise AgentError("REPEATED_ACTION")
                budget.tool_calls += 1
                results.append(self._tool(call, len(calls), registry, session))
            session.append(calls, results)
            idle = idle + 1 if project.revision == revision else 0
            if validation.patch is None and idle >= self.limits.idle_steps:
                raise AgentError("NO_PROGRESS")

    @staticmethod
    def _tool(call, count, registry, session):
        # Provider strings can be untrusted. Use the session ordinal for public correlation.
        identity = {"tool": call.name if call.name in registry.tools else "unknown",
                    "tool_call_id": f"{session.step}.{session.seq + 1}"}
        start = time.monotonic()
        session.event("agent.tool.started", **identity)
        try:
            if call.name == "submit_result" and count != 1:
                raise AgentError("SUBMIT_MUST_BE_SOLE_CALL")
            result = registry.dispatch(call)
        except AgentError as exc:
            denied = exc.code in {"TOOL_DENIED", "PATH_DENIED", "INVALID_TOOL_ARGUMENTS", "SUBMIT_MUST_BE_SOLE_CALL"}
            if denied:
                session.event("agent.tool.denied", **identity, code=exc.code, duration_ms=elapsed(start))
                return {"error": exc.code}
            session.event("agent.tool.completed", **identity, status="ERROR", code=exc.code, duration_ms=elapsed(start))
            if exc.code in {"PATCH_CONTEXT_MISMATCH", "NO_CHANGES", "FILE_NOT_FOUND", "FILE_ALREADY_EXISTS",
                            "FILE_TOO_LARGE", "INVALID_RANGE", "NOT_UTF8_TEXT", "INVALID_PATCH_TEXT"}:
                return {"error": exc.code}
            raise
        except (ExecutionError, OSError) as exc:
            code = exc.code if isinstance(exc, ExecutionError) else "WORKSPACE_IO_ERROR"
            session.event("agent.tool.completed", **identity, status="ERROR", code=code, duration_ms=elapsed(start))
            raise
        session.event("agent.tool.completed", **identity, status="OK", duration_ms=elapsed(start))
        if call.name in {"apply_patch", "create_file"}:
            session.event("agent.patch.applied", workspace_revision=result["workspace_revision"],
                          tool_call_id=identity["tool_call_id"])
        return result
