"""C1 从可信上游读取签收、规格、计划与执行绑定，核验后冻结到 Run。"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

_REQUEST_FIELDS = ("session_id", "draft_id", "plan_revision_id", "binding_id", "mode")
_BINDING_FIELDS = ("schema_version", "plan_revision_id", "plan_hash", "profile_id", "profile_version", "target_id", "tasks")
_ROUTE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_PLAN_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_GIT_COMMIT = re.compile(r"[0-9a-f]{40}")
_WINDOWS_INVALID = re.compile(r'[<>:"\\|?*\x00-\x1f\x7f]')
_DOS_DEVICE = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.IGNORECASE)
_DOS_SHORT_ALIAS = re.compile(r"~[1-9][0-9]*(?:\.|$)")
_PLAN_PATH = "/plan_bundle/plan_revision"
_OUTPUTS = {
    "coding.codex": Counter(patch=1),
    "delivery.integrate": Counter(source_revision=1),
    "delivery.test": Counter(test_report=1),
    "human.approval": Counter(approval_record=1),
    "delivery.build": Counter(executable=1, delivery_manifest=1),
}
_DELIVERY_INPUTS = {
    "delivery.test": Counter(source_revision=1),
    "human.approval": Counter(source_revision=1, test_report=1),
    "delivery.build": Counter(source_revision=1, test_report=1),
}
_MAX_SOURCE_BYTES = 8 * 1024 * 1024
_SOURCE_TIMEOUT = 5
_MAX_WRITE_PATHS = 1024
_MAX_WRITE_PATH_LENGTH = 1024


class ExecutionError(Exception):
    """执行 API 使用的领域错误及定位字段。"""

    def __init__(self, code, message, *, status=422, retryable=False, path=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable
        self.path = path


def _check(condition, path, message, *, code="INVALID_BINDING"):
    if not condition:
        raise ExecutionError(code, message, path=path)


def _match(value, expected, path, message):
    _check(value == expected, path, message, code="SOURCE_MISMATCH")


def _list(value, path, *, minimum=0, maximum=None):
    _check(isinstance(value, list) and len(value) >= minimum and (maximum is None or len(value) <= maximum),
           path, "数组数量不符合执行契约")
    return value


def _id(value, path, *, pattern=_PLAN_ID, code="INVALID_BINDING"):
    _check(isinstance(value, str) and pattern.fullmatch(value), path, "标识格式无效", code=code)
    return value


def _indexed(entries, field, path):
    items = {}
    for index, entry in enumerate(entries):
        entry_path = f"{path}/{index}"
        _check(isinstance(entry, dict), entry_path, "记录必须是 JSON 对象")
        key = _id(entry.get(field), f"{entry_path}/{field}")
        _check(key not in items, f"{entry_path}/{field}", "标识重复")
        items[key] = entry
    return items


def _sha256(value, path, *, code="SOURCE_MISMATCH"):
    """沿用 SE-lib 规范化 JSON，包括非 ASCII 文本和禁止非有限数。"""
    try:
        body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(body.encode("utf-8")).hexdigest()
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        raise ExecutionError(code, "内容无法转换为规范化 UTF-8 JSON", path=path) from error


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _finite_number(raw):
    number = float(raw)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_json(url):
    """只读取已配置的来源，拒绝重定向及超出大小/时间限制的响应。"""
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    request = Request(url, headers={"Accept": "application/json"})
    deadline = time.monotonic() + _SOURCE_TIMEOUT
    body = bytearray()
    with opener.open(request, timeout=_SOURCE_TIMEOUT) as response:
        content_length = response.headers.get("Content-Length")
        if content_length is not None and not 0 <= int(content_length) <= _MAX_SOURCE_BYTES:
            raise ValueError("invalid JSON response size")
        while chunk := response.read1(min(65536, _MAX_SOURCE_BYTES + 1 - len(body))):
            if time.monotonic() >= deadline:
                raise TimeoutError("source response exceeded deadline")
            body.extend(chunk)
            if len(body) > _MAX_SOURCE_BYTES:
                raise ValueError("JSON response exceeds size limit")
    if content_length is not None and len(body) != int(content_length):
        raise ValueError("incomplete JSON response")
    return json.loads(body.decode("utf-8"), object_pairs_hook=_json_object,
                      parse_constant=_finite_number, parse_float=_finite_number)


def _source_url(config, key, suffix, path):
    base = config.get(key)
    try:
        parts = urlsplit(base) if isinstance(base, str) and not any(c.isspace() for c in base) else None
        if (parts and parts.scheme in {"http", "https"} and parts.hostname and parts.username is None
                and not parts.query and not parts.fragment and "?" not in base and "#" not in base):
            # 读取 port 会主动发现配置中的无效端口。
            if parts.port is None or parts.port > 0:
                return base.rstrip("/") + suffix
    except ValueError:
        pass
    raise ExecutionError("SOURCE_UNAVAILABLE", "上游服务 URL 未正确配置", status=503, path=path)


def _signoff_context(signoff, ids):
    _match(signoff.get("session_id"), ids["session_id"], "/session_id", "签收会话不匹配")
    _match(signoff.get("draft_id"), ids["draft_id"], "/draft_id", "签收稿件不匹配")
    _match(signoff.get("review_verdict"), "PASS", "/signoff/review_verdict", "稿件未通过审查")
    review_id = _id(signoff.get("review_id"), "/signoff/review_id", pattern=_ROUTE_ID, code="SOURCE_MISMATCH")
    for field in ("draft_version", "input_version"):
        version = signoff.get(field)
        _check(type(version) is int and version >= 1, f"/signoff/{field}", "签收版本无效", code="SOURCE_MISMATCH")
    confirmed_at = signoff.get("confirmed_at")
    try:
        confirmed = datetime.fromisoformat(confirmed_at) if isinstance(confirmed_at, str) else None
    except ValueError:
        confirmed = None
    _check(confirmed is not None and confirmed.utcoffset() is not None, "/signoff/confirmed_at",
           "签收时间缺失或没有时区", code="SOURCE_MISMATCH")
    return review_id


def _plan_tasks(plan, bundle):
    path = _PLAN_PATH
    report = plan.get("validation_report")
    _check(isinstance(report, dict) and report.get("valid") is True, f"{path}/validation_report",
           "计划未通过上游校验")
    raw_tasks = _list(plan.get("tasks"), f"{path}/tasks", minimum=1, maximum=100)
    tasks = _indexed(raw_tasks, "task_id", f"{path}/tasks")
    policy = plan.get("policy_snapshot")
    _check("policy_snapshot" in plan and "policy_snapshot" in bundle and (policy is None or isinstance(policy, dict)),
           f"{path}/policy_snapshot", "计划约束快照缺失或无效", code="SOURCE_MISMATCH")
    _match(bundle["policy_snapshot"], policy, "/plan_bundle/policy_snapshot", "导出约束快照与计划不一致")
    origin = plan.get("origin_mode")
    source = plan.get("source")
    run_id = plan.get("planning_run_id")
    _check((origin == "NONE" and source == "MANUAL" and run_id is None)
           or (isinstance(run_id, str) and _ROUTE_ID.fullmatch(run_id)
               and ((origin == "REAL" and source in ("AI", "MANUAL"))
                    or (origin == "TEST" and source in ("TEST", "MANUAL")))),
           f"{path}/origin_mode", "计划的来源模式与规划回执不一致", code="SOURCE_MISMATCH")
    assumptions = _list(plan.get("confirmed_assumption_ids"), f"{path}/confirmed_assumption_ids", maximum=200)
    for index, assumption in enumerate(assumptions):
        _id(assumption, f"{path}/confirmed_assumption_ids/{index}")
    _check(len(set(assumptions)) == len(assumptions), f"{path}/confirmed_assumption_ids", "确认假设标识重复")
    plan_hash = _sha256({
        "spec_revision_id": plan["spec_revision_id"], "tasks": [tasks[key] for key in sorted(tasks)], "policy": policy,
        "source": source, "origin_mode": origin, "confirmed_assumption_ids": sorted(assumptions),
    }, f"{path}/hash")
    _match(plan.get("hash"), plan_hash, f"{path}/hash", "计划正文摘要与已保存版本不一致")
    return tasks, plan_hash


def _plan_dependencies(plan, tasks):
    order_path = f"{_PLAN_PATH}/ordered_task_ids"
    order = _list(plan.get("ordered_task_ids"), order_path, minimum=1, maximum=len(tasks))
    order_index = {}
    for index, entry in enumerate(order):
        task_id = _id(entry, f"{order_path}/{index}")
        _check(task_id in tasks and task_id not in order_index, f"{order_path}/{index}", "排序包含未知或重复任务")
        order_index[task_id] = index
    _check(len(order) == len(tasks), order_path, "排序没有覆盖全部任务")
    dependencies = {}
    deliverables = {}
    for index, (task_id, task) in enumerate(tasks.items()):
        path = f"{_PLAN_PATH}/tasks/{index}"
        for field in ("name", "stage"):
            value = task.get(field)
            _check(isinstance(value, str) and value.strip(), f"{path}/{field}", "任务字段缺失")
        edges = _list(task.get("dependencies"), f"{path}/dependencies", maximum=99)
        for edge_index, entry in enumerate(edges):
            dependency = _id(entry, f"{path}/dependencies/{edge_index}")
            _check(dependency in tasks, f"{path}/dependencies/{edge_index}", "依赖任务不存在")
            _check(order_index[dependency] < order_index[task_id], order_path, "任务排序违反依赖或存在依赖环")
        _check(len(edges) == len(set(edges)), f"{path}/dependencies", "依赖重复")
        dependencies[task_id] = set(edges)
        entries = _list(task.get("deliverables"), f"{path}/deliverables", minimum=1, maximum=30)
        deliverables[task_id] = _indexed(entries, "id", f"{path}/deliverables")
    _check(sum(map(len, dependencies.values())) <= 1000, f"{_PLAN_PATH}/tasks", "依赖数量超出计划上限")
    return order, dependencies, deliverables


def _write_paths(paths, path, registered_paths):
    for index, value in enumerate(paths):
        item_path = f"{path}/{index}"
        _check(isinstance(value, str) and not _WINDOWS_INVALID.search(value) and len(value) <= _MAX_WRITE_PATH_LENGTH,
               item_path, "需要 Windows 安全的仓库相对文件路径")
        segments = value.split("/")
        for segment in segments:
            stem = segment.split(".", 1)[0].rstrip(" ")
            _check(segment and segment == segment.strip() and not segment.endswith(".")
                   and len(segment.encode("utf-16-le")) <= 510 and segment.casefold() != ".git"
                   and not _DOS_DEVICE.fullmatch(stem) and not _DOS_SHORT_ALIAS.search(segment),
                   item_path, "写入范围包含不安全的 Windows 路径段")
        directory = registered_paths
        for segment_index, segment in enumerate(segments):
            key = segment.casefold()
            spelling, children = directory.setdefault(key, (segment, {}))
            _check(spelling == segment, item_path, "路径存在 Windows 大小写冲突")
            _check(children is not None, item_path, "写入范围重叠")
            if segment_index == len(segments) - 1:
                _check(not children, item_path, "文件与目录的写入范围重叠")
                directory[key] = (segment, None)
            else:
                directory = children


def _binding_tasks(bindings, target, deliverables):
    _check(bindings.keys() == deliverables.keys(), "/binding/tasks", "执行绑定必须覆盖每个计划任务且一一对应")
    commands = target.get("check_commands")
    _check(isinstance(commands, dict), "/binding/target_id", "目标没有登记检查命令表")
    outputs = {}
    registered_paths = {}
    for index, (task_id, item) in enumerate(bindings.items()):
        path = f"/binding/tasks/{index}"
        _check(set(item) == {"task_id", "executor_id", "write_paths", "check_ids", "outputs"}, path,
               "任务绑定字段与协议不符")
        executor = item.get("executor_id")
        _check(isinstance(executor, str) and executor in _OUTPUTS, f"{path}/executor_id", "执行器未登记")
        coding = executor == "coding.codex"
        write_paths = _list(item.get("write_paths"), f"{path}/write_paths", minimum=int(coding),
                            maximum=_MAX_WRITE_PATHS if coding else 0)
        _write_paths(write_paths, f"{path}/write_paths", registered_paths)
        checks = _list(item.get("check_ids"), f"{path}/check_ids", minimum=int(coding))
        for check_index, check in enumerate(checks):
            argv = commands.get(check) if isinstance(check, str) else None
            _check(isinstance(argv, list) and argv and all(isinstance(arg, str) and "\x00" not in arg for arg in argv)
                   and argv[0].strip(),
                   f"{path}/check_ids/{check_index}", "任务检查名没有对应的已登记命令")
        _check(len(checks) == len(set(checks)), f"{path}/check_ids", "任务检查名重复")
        task_outputs = _indexed(_list(item.get("outputs"), f"{path}/outputs", minimum=1, maximum=30),
                                "deliverable_id", f"{path}/outputs")
        _check(task_outputs.keys() == deliverables[task_id].keys(), f"{path}/outputs", "绑定输出与任务交付物不对应")
        kinds = []
        for output_id, output in task_outputs.items():
            kind = output.get("kind")
            _check(set(output) == {"deliverable_id", "kind"} and isinstance(kind, str), f"{path}/outputs", "输出类型无效")
            kinds.append(kind)
            outputs[task_id, output_id] = kind
        _check(Counter(kinds) == _OUTPUTS[executor], f"{path}/outputs", "执行器的输出类型或数量不匹配")
    return outputs


def _typed_inputs(tasks, dependencies, spec, bindings, outputs, approval_required):
    requirements = _indexed(_list(spec.get("requirements"), "/spec/content/requirements", minimum=1, maximum=200),
                            "id", "/spec/content/requirements")
    known_requirements = set(requirements)
    covered_requirements = set()
    inputs_by_task = {}
    for index, (task_id, task) in enumerate(tasks.items()):
        path = f"{_PLAN_PATH}/tasks/{index}"
        references = _list(task.get("source_requirement_ids"), f"{path}/source_requirement_ids", maximum=200)
        for ref_index, reference in enumerate(references):
            _check(isinstance(reference, str) and reference in known_requirements,
                   f"{path}/source_requirement_ids/{ref_index}", "任务引用的规格需求不存在")
        covered_requirements.update(references)
        artifact_inputs = []
        seen = set()
        for input_index, reference in enumerate(_list(task.get("inputs"), f"{path}/inputs", maximum=200)):
            input_path = f"{path}/inputs/{input_index}"
            _check(isinstance(reference, dict), input_path, "输入引用必须是 JSON 对象")
            if reference.get("kind") == "spec":
                key = _id(reference.get("requirement_id"), input_path)
                _check(set(reference) == {"kind", "requirement_id"} and key in requirements,
                       input_path, "输入引用的规格需求不存在或结构无效")
            else:
                _check(reference.get("kind") == "task" and set(reference) == {"kind", "task_id", "deliverable_id"},
                       input_path, "未知任务输入类型或结构无效")
                producer = _id(reference.get("task_id"), input_path)
                deliverable = _id(reference.get("deliverable_id"), input_path)
                key = (producer, deliverable)
                _check(producer in dependencies[task_id] and key in outputs, input_path, "输入引用缺少直接依赖或对应交付物")
                artifact_inputs.append(key)
            _check(key not in seen, input_path, "输入引用重复")
            seen.add(key)
        inputs_by_task[task_id] = artifact_inputs
        executor = bindings[task_id]["executor_id"]
        actual = Counter(outputs[key] for key in artifact_inputs)
        if executor == "delivery.integrate":
            valid = bool(actual) and actual.keys() == {"patch"}
        elif executor == "coding.codex":
            valid = not actual
        else:
            expected = _DELIVERY_INPUTS[executor].copy()
            if executor == "delivery.build" and (approval_required or actual.get("approval_record")):
                expected["approval_record"] = 1
            valid = actual == expected
        _check(valid, f"{path}/inputs", "任务依赖的产物类型或数量不符合执行器要求")
    _check(all(item.get("priority") != "must" or key in covered_requirements for key, item in requirements.items()),
           f"{_PLAN_PATH}/tasks", "计划未覆盖全部必须需求")

    # 构建与审批引用的测试、源版本和审批记录必须由同一条来源链提供。
    typed = {task_id: {outputs[key]: key for key in entries} for task_id, entries in inputs_by_task.items()}
    for index, task_id in enumerate(tasks):
        entries = typed[task_id]
        tested = entries.get("test_report")
        approved = entries.get("approval_record")
        path = f"{_PLAN_PATH}/tasks/{index}/inputs"
        if tested:
            _check(typed[tested[0]].get("source_revision") == entries.get("source_revision"), path,
                   "测试和当前任务必须引用同一份集成源码")
        if approved:
            prior = typed[approved[0]]
            _check(prior.get("source_revision") == entries.get("source_revision") and prior.get("test_report") == tested,
                   path, "审批必须对应本次构建的源码和测试报告")


def _configured_limits(config, binding):
    profile_id = _id(binding.get("profile_id"), "/binding/profile_id", pattern=_ROUTE_ID)
    target_id = _id(binding.get("target_id"), "/binding/target_id", pattern=_ROUTE_ID)
    profiles = config.get("profiles")
    targets = config.get("targets")
    profile = profiles.get(profile_id) if isinstance(profiles, dict) else None
    target = targets.get(target_id) if isinstance(targets, dict) else None
    _check(isinstance(profile, dict) and profile.get("id") == profile_id, "/binding/profile_id", "Profile 未登记")
    profile_version = profile.get("version")
    _check(isinstance(profile_version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", profile_version)
           and profile_version == binding.get("profile_version"), "/binding/profile_version", "Profile 版本未登记")
    _check(isinstance(target, dict), "/binding/target_id", "执行目标未登记")
    _check(isinstance(target.get("base_commit"), str) and _GIT_COMMIT.fullmatch(target["base_commit"]),
           "/binding/target_id", "执行目标缺少规范的 Git 基线提交")
    execution = profile.get("execution")
    _check(isinstance(execution, dict), "/profile/execution", "Profile 缺少执行设置")
    for field, limit in (("max_concurrency", 2), ("max_attempts", 2), ("task_timeout_seconds", None)):
        value = execution.get(field)
        _check(type(value) is int and value >= 1 and (limit is None or value <= limit),
               f"/profile/execution/{field}", "Profile 执行限额无效")
    max_launches = target.get("max_agent_launches")
    _check(type(max_launches) is int and 1 <= max_launches <= 3, "/binding/target_id", "执行目标启动预算无效")
    approvals = _list(profile.get("approvals"), "/profile/approvals")
    return profile, target, execution, bool(approvals)


class SourceResolver:
    """从注册服务读取业务标识对应的记录，返回已验证的可持久化计划。"""

    def __init__(self, config: dict, fetch_json=None):
        self.config = config
        self.fetch_json = fetch_json if fetch_json is not None else _read_json

    def _read(self, key, suffix, path):
        url = _source_url(self.config, key, suffix, path)
        try:
            record = self.fetch_json(url)
        except HTTPError as error:
            error.close()
            if error.code >= 500 or error.code in (408, 429):
                raise ExecutionError("SOURCE_UNAVAILABLE", f"上游服务暂不可用（HTTP {error.code}）",
                                     status=503, retryable=True, path=path) from error
            raise ExecutionError("SOURCE_MISMATCH", f"上游没有返回请求记录（HTTP {error.code}）", path=path) from error
        except (URLError, OSError, HTTPException) as error:
            raise ExecutionError("SOURCE_UNAVAILABLE", "无法读取上游服务", status=503, retryable=True, path=path) from error
        except (ValueError, RecursionError) as error:
            raise ExecutionError("SOURCE_MISMATCH", "上游响应不是有效的受限 UTF-8 JSON", path=path) from error
        _check(isinstance(record, dict), path, "上游响应必须是 JSON 对象", code="SOURCE_MISMATCH")
        return deepcopy(record)

    def resolve(self, request: dict) -> dict:
        _check(isinstance(request, dict), None, "启动请求必须是 JSON 对象", code="SOURCE_MISMATCH")
        for key in request.keys() - set(_REQUEST_FIELDS):
            escaped = str(key).replace("~", "~0").replace("/", "~1")
            raise ExecutionError("SOURCE_MISMATCH", "启动请求只接受业务标识和执行模式", path=f"/{escaped}")
        ids = {key: _id(request.get(key), f"/{key}", pattern=_ROUTE_ID, code="SOURCE_MISMATCH")
               for key in _REQUEST_FIELDS if key != "mode"}
        mode = request.get("mode")
        _check(mode in ("MOCK", "REAL"), "/mode", "执行模式必须为 MOCK 或 REAL", code="SOURCE_MISMATCH")
        session_id, draft_id = ids["session_id"], ids["draft_id"]
        plan_path = f"/api/v1/plan-revisions/{ids['plan_revision_id']}"
        signoff = self._read("discussion_url", f"/api/v1/discussions/{session_id}/handoffs/{draft_id}", "/draft_id")
        review_id = _signoff_context(signoff, ids)
        bundle = self._read("planning_url", f"{plan_path}/export", "/plan_revision_id")
        _match(bundle.get("schema_version"), "1.0", "/plan_bundle/schema_version", "不支持的计划导出版本")
        plan = bundle.get("plan_revision")
        _check(isinstance(plan, dict), _PLAN_PATH, "计划导出缺少版本正文", code="SOURCE_MISMATCH")
        _match(plan.get("id"), ids["plan_revision_id"], "/plan_revision_id", "计划版本标识不匹配")
        spec_id = _id(plan.get("spec_revision_id"), "/spec_revision_id", pattern=_ROUTE_ID, code="SOURCE_MISMATCH")
        spec = self._read("planning_url", f"/api/v1/spec-revisions/{spec_id}", "/spec_revision_id")
        _match(spec.get("id"), spec_id, "/spec_revision_id", "规格版本标识不匹配")
        content = spec.get("content")
        _check(isinstance(content, dict) and content.get("schema_version") == "1.0",
               "/spec/content", "规格正文缺失或版本不受支持", code="SOURCE_MISMATCH")
        spec_hash = _sha256(content, "/spec/content")
        _match(spec.get("hash"), spec_hash, "/spec/hash", "规格摘要与已保存正文不一致")
        _match(signoff.get("content_hash"), spec_hash, "/signoff/content_hash", "签收规格摘要与计划引用的规格不一致")
        if "content" in signoff:
            _match(_sha256(signoff["content"], "/signoff/content"), spec_hash, "/signoff/content", "签收正文与已保存规格不一致")
        _match(_sha256(bundle.get("spec_snapshot"), "/plan_bundle/spec_snapshot"), spec_hash,
               "/plan_bundle/spec_snapshot", "导出规格正文与保存的规范不一致")
        tasks, plan_hash = _plan_tasks(plan, bundle)
        order, dependencies, deliverables = _plan_dependencies(plan, tasks)
        binding = self._read("planning_url", f"{plan_path}/execution-bindings/{ids['binding_id']}", "/binding_id")
        _match(binding.get("id"), ids["binding_id"], "/binding_id", "执行绑定标识不匹配")
        _match(binding.get("plan_revision_id"), ids["plan_revision_id"], "/binding/plan_revision_id", "绑定归属的计划不匹配")
        _match(binding.get("plan_hash"), plan_hash, "/binding/plan_hash", "绑定引用的计划摘要不匹配")
        _check(binding.get("schema_version") == "1.0", "/binding/schema_version", "不支持的绑定版本")
        entries = _list(binding.get("tasks"), "/binding/tasks", minimum=1, maximum=len(tasks))
        bindings = _indexed(entries, "task_id", "/binding/tasks")
        hash_input = {key: binding.get(key) for key in _BINDING_FIELDS}
        hash_input["tasks"] = [bindings[key] for key in sorted(bindings)]
        binding_hash = _sha256(hash_input, "/binding/binding_hash")
        _match(binding.get("binding_hash"), binding_hash, "/binding/binding_hash", "执行绑定摘要不匹配")

        profile, target, execution, approval_required = _configured_limits(self.config, binding)
        outputs = _binding_tasks(bindings, target, deliverables)
        executors = Counter(item["executor_id"] for item in bindings.values())
        _check(not approval_required or executors["human.approval"], "/binding/tasks", "Profile 要求审批任务")
        _check(mode != "REAL" or executors["coding.codex"] <= target["max_agent_launches"],
               "/binding/target_id", "真实启动预算不足以运行计划中的开发任务")
        _typed_inputs(tasks, dependencies, content, bindings, outputs, approval_required)

        context = {
            **ids, "mode": mode, "origin_mode": plan["origin_mode"], "correlation_id": session_id,
            "review_id": review_id, "spec_revision_id": spec_id, "spec_hash": spec_hash, "plan_hash": plan_hash,
            "binding_hash": binding_hash, "profile_id": binding["profile_id"], "profile_version": binding["profile_version"],
            "profile_hash": _sha256(profile, "/profile", code="INVALID_BINDING"), "target_id": binding["target_id"],
            "base_commit": target["base_commit"], "max_agent_launches": target["max_agent_launches"],
            "approval_required": approval_required,
        }
        return {
            "context": context, "tasks": plan["tasks"], "bindings": bindings, "ordered_task_ids": order,
            "max_concurrency": execution["max_concurrency"], "max_attempts": execution["max_attempts"],
            "timeout_seconds": execution["task_timeout_seconds"],
            "source": {"signoff": signoff, "spec": spec, "plan_bundle": bundle, "binding": binding,
                       "profile": deepcopy(profile), "read_at": datetime.now(timezone.utc).isoformat()},
        }
