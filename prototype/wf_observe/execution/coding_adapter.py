"""在隔离基线上运行 Codex、独立验证改动并暂存补丁。"""

import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import sys
import tempfile
from threading import Event
import time
import uuid

from .workspace import Budget, ExecutionError, child_environment, detached_workspace, git_command, is_reparse, run_process


MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_PATCH_BYTES = 16 * 1024 * 1024
MAX_INPUT_BYTES = 2 * MAX_PATCH_BYTES
MAX_PROMPT_BYTES = 128 * 1024
MAX_CHANGED_PATHS = 1024
USAGE_COUNTERS = {"input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens"}
CHECK_SANDBOX_PROBE = """
from pathlib import Path
import sys

Path(sys.argv[1]).touch(exist_ok=False)
try:
    Path(sys.argv[2]).touch(exist_ok=False)
except (PermissionError, FileNotFoundError):
    raise SystemExit(0)
raise SystemExit(20)
"""


def _path_key(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if any(char in '\\:<>"|?*' or ord(char) < 32 for char in value):
        return None
    parts = value.split("/")
    if any(not part or part.endswith((".", " ")) or part.casefold() == ".git"
           or PureWindowsPath(part).is_reserved() for part in parts):
        return None
    return value.casefold()


def _argv(command):
    if not isinstance(command, list) or not command or any(
        not isinstance(arg, str) or "\0" in arg for arg in command
    ) or not command[0]:
        raise ExecutionError("INVALID_BINDING", "执行命令必须是已登记的参数数组")
    executable = shutil.which(command[0])
    if not executable or (os.name == "nt" and Path(executable).suffix.casefold() in {".cmd", ".bat"}):
        raise ExecutionError("EXECUTOR_UNAVAILABLE", "找不到已登记的可执行程序", retryable=True)
    return [str(Path(executable).resolve()), *command[1:]]


def _codex_command(target):
    configured = target.get("codex_command", ["codex"])
    if configured != ["codex"]:
        return _argv(configured)
    if os.name == "nt":
        if executable := shutil.which("codex.exe"):
            return _argv([executable])
        if shim := shutil.which("codex.cmd"):
            entry = Path(shim).parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            if entry.is_file():
                return _argv(["node.exe", str(entry)])
    return _argv(["codex"])


def _binding(request, target):
    invalid = ExecutionError("INVALID_BINDING", "编码任务需要精确的文件范围、验证命令和一个补丁产物")
    binding = request.get("binding")
    if request.get("executor_id") != "coding.codex" or not isinstance(binding, dict):
        raise invalid
    paths = binding.get("write_paths")
    check_ids = binding.get("check_ids")
    outputs = binding.get("outputs")
    commands = target.get("check_commands", {})
    if not isinstance(paths, list) or not paths or len(paths) > MAX_CHANGED_PATHS:
        raise invalid
    allowed = {_path_key(path) for path in paths}
    if None in allowed or len(allowed) != len(paths):
        raise invalid
    if not isinstance(check_ids, list) or not check_ids or not isinstance(commands, dict):
        raise invalid
    if any(not isinstance(check, str) or not check or check not in commands for check in check_ids):
        raise invalid
    if not isinstance(outputs, list) or len(outputs) != 1 or not isinstance(outputs[0], dict):
        raise invalid
    output = outputs[0]
    if output.get("kind") != "patch" or not isinstance(output.get("deliverable_id"), str) or not output["deliverable_id"]:
        raise invalid
    return allowed, [(check, _argv(commands[check])) for check in check_ids], output["deliverable_id"]


def _directory(value):
    if isinstance(value, (str, Path)):
        path = Path(value)
        if path.is_absolute() and path.is_dir() and path.resolve() == path and not is_reparse(path.lstat()):
            return path
    raise ExecutionError("MISSING_INPUT", "需要已登记的目标目录和服务端产物目录")


def _separate_paths(*paths):
    for index, path in enumerate(paths):
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in paths[:index]):
            raise ExecutionError("MISSING_INPUT", "目标仓、工作区和产物目录必须隔离")


def _prompt(request):
    task_context = {key: request[key] for key in ("task", "binding", "inputs", "base_commit")}
    if "spec_context" in request:
        task_context["spec_context"] = request["spec_context"]
    prompt = (
        "Implement the approved software task in this detached Git worktree. "
        "Only edit files explicitly listed in binding.write_paths. Do not write outside the worktree, "
        "change Git metadata or create commits. Use the acceptance criteria and leave the changes in the worktree. "
        "The service will run the registered checks independently and create the patch.\n\n"
        + json.dumps(task_context, ensure_ascii=False, allow_nan=False)
    ).encode("utf-8")
    if len(prompt) > MAX_PROMPT_BYTES:
        raise ExecutionError("INVALID_BINDING", "任务上下文超过大小限制")
    return prompt


def _assert_base(checkout, budget, base, git_marker):
    marker = checkout / ".git"
    if (is_reparse(checkout.lstat()) or not stat.S_ISREG(marker.lstat().st_mode)
            or marker.stat().st_size != len(git_marker) or marker.read_bytes() != git_marker):
        raise ExecutionError("BASE_MISMATCH", "编码工作区的 Git 元数据指向发生变化")
    head = git_command(checkout, budget, "rev-parse", "HEAD", "--abbrev-ref", "HEAD").splitlines()
    if head != [base.encode("ascii"), b"HEAD"]:
        raise ExecutionError("BASE_MISMATCH", "编码工作区已离开固定基线")


def _files(checkout, budget):
    """遍历文件系统而非依赖 Git 忽略规则，且跳过工作区的 Git 指针文件。"""
    files = set()
    todo = [checkout]
    while todo:
        directory = todo.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                budget.check()
                if directory == checkout and entry.name == ".git":
                    continue
                info = entry.stat(follow_symlinks=False)
                if entry.name.casefold() == ".git" or is_reparse(info):
                    raise ExecutionError("WRITE_SCOPE_VIOLATION", "改动包含链接、重解析点或嵌套 Git 目录")
                path = Path(entry.path)
                if stat.S_ISDIR(info.st_mode):
                    todo.append(path)
                elif stat.S_ISREG(info.st_mode):
                    files.add(path.relative_to(checkout).as_posix())
                else:
                    raise ExecutionError("WRITE_SCOPE_VIOLATION", "改动包含非常规文件")
    return files


def _git_names(output):
    return {os.fsdecode(path) for path in output.split(b"\0") if path}


def _make_patch(checkout, scratch, budget, base, git_marker, allowed, *, exact_paths=None):
    _assert_base(checkout, budget, base, git_marker)
    files = _files(checkout, budget)
    # 独立索引比较磁盘最终内容，生成的 Git 对象也只写入临时目录。
    index = scratch / "validation.index"
    local_objects = scratch / "objects"
    local_objects.mkdir(exist_ok=True)
    source_objects = git_command(checkout, budget, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    objects = (local_objects, Path(os.fsdecode(source_objects.rstrip(b"\r\n"))))
    staging = {"index": index, "objects": objects}
    index.unlink(missing_ok=True)
    git_command(checkout, budget, "read-tree", base, **staging)
    tracked = {}
    for entry in git_command(checkout, budget, "ls-files", "--stage", "-z", **staging).split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            mode, object_id, _stage = metadata.split()
            tracked[os.fsdecode(path)] = (mode, object_id)
    names = (files - tracked.keys()) | _git_names(git_command(
        checkout, budget, "diff", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv", "-z", base, "--", **staging,
    ))
    entries = git_command(
        checkout, budget, "diff", "--cached", "--raw", "--no-renames", "--no-ext-diff", "--no-textconv", "-z", base, "--",
    ).split(b"\0")
    staged = set()
    for metadata, path in zip(entries[::2], entries[1::2]):
        old_mode, new_mode, *_ = metadata.removeprefix(b":").split()
        if {old_mode, new_mode} - {b"000000", b"100644", b"100755"}:
            raise ExecutionError("WRITE_SCOPE_VIOLATION", "暂存区包含链接、Git 子模块或未解决的冲突")
        staged.add(os.fsdecode(path))
    changed = names | staged
    normalized = {_path_key(path) for path in changed}
    if len(changed) > MAX_CHANGED_PATHS:
        raise ExecutionError("PATCH_TOO_LARGE", "变更文件数量超过限制")
    if None in normalized or normalized - allowed or len(normalized) != len(changed):
        raise ExecutionError("WRITE_SCOPE_VIOLATION", "改动超出绑定的文件范围")
    if exact_paths is not None and changed - exact_paths:
        raise ExecutionError("WRITE_SCOPE_VIOLATION", "改动文件名与精确写入范围不匹配")
    if not names:
        raise ExecutionError("NO_CHANGES", "编码执行未产生有效变更", retryable=True)
    total_size = 0
    for path in sorted(changed):
        budget.check()
        if path in tracked:
            mode, object_id = tracked[path]
            if mode not in {b"100644", b"100755"}:
                raise ExecutionError("WRITE_SCOPE_VIOLATION", "改动包含链接或 Git 子模块")
            size = int(git_command(checkout, budget, "cat-file", "-s", object_id.decode("ascii")))
            if size > MAX_FILE_BYTES:
                raise ExecutionError("PATCH_TOO_LARGE", "基线文件超过补丁大小限制")
            total_size += size
        if path in files:
            info = (checkout / path).lstat()
            if not stat.S_ISREG(info.st_mode) or is_reparse(info) or info.st_nlink > 1:
                raise ExecutionError("WRITE_SCOPE_VIOLATION", "改动包含链接或非常规文件")
            if info.st_size > MAX_FILE_BYTES:
                raise ExecutionError("PATCH_TOO_LARGE", "变更文件超过大小限制")
            total_size += info.st_size
        if total_size > MAX_INPUT_BYTES:
            raise ExecutionError("PATCH_TOO_LARGE", "补丁对应的文件总大小超过限制")

    payload = b"".join(os.fsencode(path) + b"\0" for path in sorted(names))
    git_command(checkout, budget, "add", "--force", "--all", "--pathspec-from-file=-", "--pathspec-file-nul",
                payload=payload, **staging)
    patch = git_command(
        checkout, budget, "diff", "--cached", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv",
        "--no-color", "--src-prefix=a/", "--dst-prefix=b/", base, "--", output_limit=MAX_PATCH_BYTES, **staging,
    )
    if not patch:
        raise ExecutionError("NO_CHANGES", "编码执行未产生可应用的补丁", retryable=True)
    git_command(checkout, budget, "read-tree", base, **staging)
    git_command(checkout, budget, "apply", "--check", "--cached", "-", payload=patch, **staging)
    return patch


def _stage_patch(output_dir, patch, budget):
    _directory(output_dir)
    output = output_dir / "patch.diff"
    with tempfile.NamedTemporaryFile(dir=output_dir, delete=False) as temporary:
        pending = Path(temporary.name)
        try:
            temporary.write(patch)
            temporary.close()
            budget.check()
            # 独占发布，防止用偶发的重复运行覆盖已经登记的产物。
            os.link(pending, output)
        finally:
            pending.unlink(missing_ok=True)
    return output


def _record_usage(line, counters):
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return
    if not isinstance(event, dict) or event.get("type") != "turn.completed" or not isinstance(event.get("usage"), dict):
        return
    counters.update({key: value for key, value in event["usage"].items()
                     if key in USAGE_COUNTERS and type(value) is int and 0 <= value <= 2**63 - 1})


def _check_sandbox(command_prefix, checkout, scratch, budget):
    """在模型启动前验证注册测试可运行，且沙箱阻挡对工作区邻接目录的写入。"""
    unavailable = ExecutionError(
        "CHECK_SANDBOX_UNAVAILABLE", "独立验证的 Codex 工作区沙箱不可用，请检查本机沙箱环境", retryable=True,
    )
    config = checkout / ".codex" / "config.toml"
    if config.exists() or config.is_symlink():
        raise ExecutionError("INVALID_BINDING", "目标仓包含影响隔离执行的项目级 Codex 配置")

    private_home = scratch / "checker-home"
    private_home.mkdir()
    env = child_environment()
    env["CODEX_HOME"] = str(private_home)
    launcher = [*command_prefix, "sandbox", "-P", ":workspace", "-C", str(checkout), "--"]
    marker_name = f".check-sandbox-{uuid.uuid4().hex}"
    inside, outside = checkout / marker_name, scratch / marker_name
    probe = [sys.executable, "-c", CHECK_SANDBOX_PROBE, str(inside), str(outside)]
    probe_budget = Budget(min(budget.deadline, time.monotonic() + 10), budget.cancelled)
    try:
        try:
            code, _ = run_process([*launcher, *probe], cwd=checkout, budget=probe_budget, env=env)
        except OSError:
            raise unavailable from None
        except ExecutionError as exc:
            budget.check()
            if exc.status == "TIMED_OUT":
                raise unavailable from None
            raise
        if code or not inside.is_file() or outside.exists():
            raise unavailable
    finally:
        inside.unlink(missing_ok=True)
        outside.unlink(missing_ok=True)
    return launcher, env


def execute_coding(request: dict, *, target: dict, workspace_root: Path, cancel_event: Event) -> dict:
    """执行一个已登记的编码任务并返回脱敏 AttemptResult。"""
    start = time.monotonic()
    result = {key: request.get(key) for key in ("run_id", "task_id", "attempt_id")}
    result.update(status="FAILED", exit_code=None, error=None, usage=None, artifacts=[], checks=[])
    usage = {}
    try:
        budget = Budget.start(request.get("timeout_seconds"), cancel_event)
        budget.check()
        allowed, checks, deliverable_id = _binding(request, target)
        repo = _directory(target.get("repo"))
        output_dir = _directory(request.get("output_dir"))
        root = workspace_root.resolve()
        _separate_paths(repo, output_dir, root)
        base = request.get("base_commit")
        bad_base = ExecutionError("BASE_MISMATCH", "目标仓无法解析已登记的基线提交")
        if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base) or base != target.get("base_commit"):
            raise bad_base
        toplevel = git_command(repo, budget, "rev-parse", "--show-toplevel", error=bad_base)
        if Path(os.fsdecode(toplevel.rstrip(b"\r\n"))).resolve() != repo:
            raise bad_base
        commit = git_command(repo, budget, "rev-parse", "--verify", f"{base}^{{commit}}", error=bad_base)
        if commit.strip() != base.encode("ascii"):
            raise bad_base
        command_prefix = _codex_command(target)
        prompt = _prompt(request)

        with detached_workspace(repo, root, base, budget) as (checkout, scratch):
            check_launcher, check_env = _check_sandbox(command_prefix, checkout, scratch, budget)
            git_marker = (checkout / ".git").read_bytes()
            command = [
                *command_prefix, "-a", "never", "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                "--disable", "hooks", "--disable", "plugins", "--disable", "apps", "-c", "mcp_servers={}",
                "--sandbox", "workspace-write", "--cd", str(checkout), "-",
            ]
            exit_code, _ = run_process(command, cwd=checkout, budget=budget, payload=prompt,
                                       line_visitor=lambda line: _record_usage(line, usage))
            result["exit_code"] = exit_code
            if exit_code:
                raise ExecutionError("EXECUTOR_FAILED", "Codex CLI 返回非零退出码", retryable=True, exit_code=exit_code)
            patch = _make_patch(checkout, scratch, budget, base, git_marker, allowed)
            for check_id, command in checks:
                check_start = time.monotonic()
                exit_code, _ = run_process([*check_launcher, *command], cwd=checkout, budget=budget, env=check_env)
                result["checks"].append({
                    "check_id": check_id, "exit_code": exit_code, "duration_ms": round((time.monotonic() - check_start) * 1000),
                })
                if exit_code:
                    raise ExecutionError("TEST_FAILED", "登记的独立验证未通过", retryable=True, exit_code=exit_code)
            if _make_patch(checkout, scratch, budget, base, git_marker, allowed) != patch:
                raise ExecutionError("TEST_FAILED", "独立验证改变了待提交改动", retryable=True)

        output = _stage_patch(output_dir, patch, budget)
        result.update(status="SUCCEEDED", artifacts=[{
            "deliverable_id": deliverable_id, "kind": "patch", "path": str(output), "source_commit": base,
        }])
    except ExecutionError as exc:
        result.update(status=exc.status, error={"code": exc.code, "message": str(exc), "retryable": exc.retryable})
        if exc.exit_code is not None or exc.status in {"TIMED_OUT", "ABANDONED"}:
            result["exit_code"] = exc.exit_code
    except (KeyError, TypeError, ValueError):
        result["error"] = {"code": "INVALID_BINDING", "message": "执行请求包含无效数据", "retryable": False}
    except OSError:
        result["error"] = {"code": "WORKSPACE_INTERRUPTED", "message": "工作区或执行环境无法访问", "retryable": True}
    result["usage"] = usage or None
    result["duration_ms"] = round((time.monotonic() - start) * 1000)
    return result
