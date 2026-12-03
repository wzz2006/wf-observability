"""Public boundaries shared by roles, providers, tools and the host."""
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any, Protocol

from ..execution.workspace import Budget


class AgentError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class WorkspacePermission:
    read_paths: frozenset[str]
    write_paths: frozenset[str]


ENGINEERING_TOOLS = frozenset({
    "list_files", "read_file", "search_code", "apply_patch", "create_file", "git_diff",
    "run_checks", "inspect_failure", "submit_result",
})


@dataclass(frozen=True)
class AgentDefinition:
    agent_id: str = "flowstudio-engineering"
    role: str = "Software engineer"
    objective: str = "Implement the task and provide verified engineering evidence."
    tools: frozenset[str] = ENGINEERING_TOOLS
    allow_writes: bool = True


@dataclass(frozen=True)
class AgentRequest:
    goal: str
    acceptance: tuple[str, ...]
    repo: Path
    base_commit: str
    permission: WorkspacePermission
    check_ids: tuple[str, ...]
    output_dir: Path
    project: str = ""
    inputs: tuple[str, ...] = ()
    run_id: str | None = None
    task_id: str | None = None
    attempt_id: str | None = None
    baseline_feedback: bool = False


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict | None


@dataclass(frozen=True)
class ModelReply:
    calls: tuple[ToolCall, ...]
    input_tokens: int
    output_tokens: int


class ModelProvider(Protocol):
    def complete(self, messages: list[dict], tools: list[dict], max_output_tokens: int,
                 budget: Budget) -> ModelReply: ...


@dataclass(frozen=True)
class Limits:
    model_calls: int = 16
    tool_calls: int = 40
    total_tokens: int = 64_000
    timeout_seconds: int = 180
    repairs: int = 2
    repeat_limit: int = 3
    idle_steps: int = 8
    context_bytes: int = 20_000
    output_tokens: int = 1_536

    def __post_init__(self):
        values = vars(self)
        if any(type(value) is not int or value <= 0 for name, value in values.items() if name != "repairs"):
            raise AgentError("INVALID_LIMITS")
        if type(self.repairs) is not int or self.repairs < 0 or self.context_bytes < 4096:
            raise AgentError("INVALID_LIMITS")


@dataclass
class ExecutionBudget:
    limits: Limits
    signal: Event
    clock: Budget = field(init=False)
    model_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def __post_init__(self):
        self.clock = Budget.start(self.limits.timeout_seconds, self.signal)

    def reserve_model(self, serialized_bytes: int) -> int:
        self.clock.check()
        if self.model_calls >= self.limits.model_calls:
            raise AgentError("MODEL_CALL_BUDGET")
        # UTF-8 bytes plus protocol headroom. Server usage remains authoritative.
        output = min(self.limits.output_tokens, self.remaining - serialized_bytes - 512)
        if output < 1:
            raise AgentError("TOKEN_BUDGET")
        self.model_calls += 1
        return output

    def settle(self, reply: ModelReply, cap: int) -> None:
        if any(type(value) is not int or value < 0 for value in (reply.input_tokens, reply.output_tokens)):
            raise AgentError("MODEL_USAGE_INVALID")
        self.input_tokens += reply.input_tokens
        self.output_tokens += reply.output_tokens
        if self.remaining < 0 or reply.output_tokens > cap:
            raise AgentError("TOKEN_BUDGET")

    @property
    def remaining(self):
        return self.limits.total_tokens - self.input_tokens - self.output_tokens

    def admit_tools(self, count):
        self.clock.check()
        if self.tool_calls + count > self.limits.tool_calls:
            raise AgentError("TOOL_CALL_BUDGET")

    def usage(self):
        return {name: getattr(self, name) for name in (
            "model_calls", "tool_calls", "input_tokens", "output_tokens",
        )}


@dataclass(frozen=True)
class ArtifactRef:
    path: Path
    sha256: str
    size_bytes: int
    source_commit: str
    kind: str = "patch"


@dataclass(frozen=True)
class AgentResult:
    status: str
    reason: str
    session_id: str
    usage: dict
    artifact: ArtifactRef | None = None
    checks: tuple[Any, ...] = ()
    summary: str | None = None
