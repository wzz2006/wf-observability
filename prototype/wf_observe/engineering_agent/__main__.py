"""Run a local engineering task or the three Phase 1 cases."""
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from threading import Event

from ..execution.workspace import Budget, ExecutionError, git_command
from .cases import CASES
from .checks import CheckSpec, DockerCheckRunner, sandbox_prerequisites
from .contracts import AgentDefinition, AgentError, AgentRequest, Limits, WorkspacePermission
from .provider import DeepSeekProvider
from .runtime import AgentRuntime


def json_line(value):
    return json.dumps(value, ensure_ascii=True, default=str, allow_nan=False)


def load_config(path):
    with path.open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise AgentError("CONFIG_TOO_LARGE")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise AgentError("CONFIG_INVALID") from None


def text_list(value):
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise AgentError("CONFIG_INVALID")
    return tuple(value)


def check_registry(data):
    if not isinstance(data, list) or not 1 <= len(data) <= 12:
        raise AgentError("CONFIG_INVALID")
    result = {}
    for check in data:
        if not isinstance(check, dict) or set(check) != {"check_id", "description", "program", "expected"}:
            raise AgentError("CONFIG_INVALID")
        spec = CheckSpec(**check)
        if (not isinstance(spec.check_id, str) or re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", spec.check_id) is None
                or spec.check_id in result or not isinstance(spec.description, str)
                or not 1 <= len(spec.description) <= 240 or not isinstance(spec.program, str)
                or not 1 <= len(spec.program) <= 8192):
            raise AgentError("CONFIG_INVALID")
        result[spec.check_id] = spec
    return result


def write_case_repo(repo, case):
    repo.mkdir()
    for name, contents in case.files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents.encode())
    budget = Budget.start(15, Event())
    git_command(repo, budget, "init", "--quiet", "--template=")
    git_command(repo, budget, "add", "--all", "--")
    git_command(repo, budget, "-c", "user.name=FlowStudio", "-c", "user.email=flowstudio@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Register trusted engineering fixture")
    return git_command(repo, budget, "rev-parse", "HEAD").decode().strip()


def execute(args, out, spec, config=None):
    issues = sandbox_prerequisites(args.image)
    if not os.environ.get("DEEPSEEK_API_KEY"):
        issues.insert(0, "MISSING_DEEPSEEK_API_KEY")
    if issues:
        return {"status": "BLOCKED", "reason": issues[0], "blockers": issues, "case": args.case,
                "model_calls": 0, "checks_run": 0}
    with tempfile.TemporaryDirectory(prefix="flowstudio-agent-") as folder:
        temp = Path(folder).resolve()
        workspace = temp / "work"
        workspace.mkdir()
        if spec:
            repo = temp / "repo"
            base = write_case_repo(repo, spec)
            registry = {check.check_id: check for check in spec.checks}
            request = AgentRequest(spec.goal, spec.acceptance, repo, base,
                                   WorkspacePermission(frozenset(spec.files), spec.write_paths),
                                   tuple(registry), out, "Small standard-library Python project",
                                   baseline_feedback=spec.baseline_feedback)
        else:
            registry = check_registry(config["checks"])
            request = AgentRequest(
                config["goal"], text_list(config["acceptance"]), Path(args.repo).resolve(), args.base,
                WorkspacePermission(frozenset(text_list(config["read_paths"])),
                                    frozenset(text_list(config["write_paths"]))),
                tuple(registry), out, config.get("project", ""), text_list(config.get("inputs", [])),
            )
        signal = Event()
        # Console cancellation latches the same signal consumed by model and check processes.
        import signal as signals
        previous = signals.signal(signals.SIGINT, lambda *_: signal.set())
        try:
            with (out / "events.jsonl").open("x", encoding="utf-8") as stream:
                def sink(event):
                    stream.write(json_line(event) + "\n")
                    stream.flush()
                result = AgentRuntime(
                    DeepSeekProvider(model=args.model), DockerCheckRunner(args.image, registry), workspace,
                    limits=Limits(timeout_seconds=args.timeout), event_sink=sink,
                ).run(AgentDefinition(), request, signal)
        finally:
            signals.signal(signals.SIGINT, previous)
        return {**asdict(result), "case": args.case}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    task = parser.add_mutually_exclusive_group(required=True)
    task.add_argument("--case", choices=tuple(CASES))
    task.add_argument("--config", type=Path, help="Trusted task and registered host oracle definitions")
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--base", help="Full frozen Git commit ID")
    parser.add_argument("--output-dir", type=Path, required=True, help="New directory outside the target repository")
    parser.add_argument("--image", default=os.environ.get("FLOWSTUDIO_CHECK_IMAGE"))
    parser.add_argument("--model")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()
    if args.config and (args.repo is None or args.base is None):
        parser.error("--config requires --repo and --base")
    try:
        out = args.output_dir.resolve()
        if args.repo:
            repo = args.repo.resolve(strict=True)
            if out.is_relative_to(repo) or repo.is_relative_to(out):
                raise AgentError("OUTPUT_INSIDE_TARGET_REPOSITORY")
        config = load_config(args.config) if args.config else None
        if args.config and (not isinstance(config, dict) or not isinstance(config.get("goal"), str)
                            or not {"goal", "acceptance", "read_paths", "write_paths", "checks"} <= config.keys()
                            or not isinstance(config.get("project", ""), str)):
            raise AgentError("CONFIG_INVALID")
        out.mkdir()
    except AgentError as exc:
        parser.error(exc.code)
    except OSError:
        parser.error("CONFIG_OR_OUTPUT_UNAVAILABLE")
    try:
        result = execute(args, out, CASES.get(args.case), config)
    except AgentError as exc:
        result = {"status": "FAILED", "reason": exc.code, "case": args.case}
    except (ExecutionError, OSError):
        result = {"status": "FAILED", "reason": "WORKSPACE_SETUP_FAILED", "case": args.case}
    (out / "result.json").write_text(json_line(result) + "\n", encoding="utf-8")
    print(json_line(result))
    return {"SUCCEEDED": 0, "BLOCKED": 2, "CANCELED": 130}.get(result["status"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
