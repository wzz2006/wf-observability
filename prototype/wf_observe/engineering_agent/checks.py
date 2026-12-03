"""Run registered Python checks in a verified local Linux container.

Check programs come from a trusted registry. Expected values stay on the host.
"""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from threading import Event
from typing import Protocol
import uuid

from ..execution.workspace import Budget, ExecutionError, child_environment, run_process
from .contracts import AgentError


@dataclass(frozen=True)
class CheckSpec:
    check_id: str
    description: str
    program: str
    expected: object


@dataclass(frozen=True)
class CheckEvidence:
    check_id: str
    status: str
    exit_code: int
    detail: str
    description: str

    def to_dict(self):
        return asdict(self)


class CheckRunner(Protocol):
    def probe(self, scratch: Path, budget: Budget) -> None: ...
    def run(self, project, ids: tuple[str, ...]) -> tuple[CheckEvidence, ...]: ...


PROBE = """import os
from pathlib import Path
s = {line.split(':', 1)[0]: line.split(':', 1)[1].strip()
     for line in Path('/proc/self/status').read_text().splitlines() if ':' in line}
assert os.getuid() == 65534 and int(s['CapEff'], 16) == 0
assert s['NoNewPrivs'] == '1' and s['Seccomp'] == '2'
assert set(os.listdir('/sys/class/net')) == {'lo'}
assert not Path('/var/run/docker.sock').exists()
assert 'DEEPSEEK_API_KEY' not in os.environ
mounts = [line.split() for line in Path('/proc/self/mountinfo').read_text().splitlines()]
assert any(m[4] == '/' and 'ro' in m[5].split(',') for m in mounts)
assert any(m[4] == '/project' and 'ro' in m[5].split(',') for m in mounts)
try:
    Path('/project/write-probe').write_text('blocked')
except OSError:
    print('flowstudio-isolation-v1')
else:
    raise SystemExit(20)
"""


def sandbox_prerequisites(image):
    issues = []
    if shutil.which("docker") is None:
        issues.append("SANDBOX_DOCKER_NOT_FOUND")
    if not image or re.fullmatch(r"sha256:[0-9a-f]{64}", image) is None:
        issues.append("SANDBOX_IMAGE_ID_REQUIRED")
    return issues


class DockerCheckRunner:
    def __init__(self, image, registry: dict[str, CheckSpec]):
        if issues := sandbox_prerequisites(image):
            raise AgentError(issues[0])
        self.image = image
        self.registry = dict(registry)
        self.prefix = [str(Path(shutil.which("docker")).resolve()), "--host",
                       "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"]
        self._verified = None

    def _docker(self, arguments, scratch, budget, *, limit=4096):
        env = child_environment()
        env["DOCKER_CONFIG"] = str(scratch / "empty-docker-config")
        return run_process([*self.prefix, *arguments], cwd=scratch, budget=budget,
                           output_limit=limit, env=env)

    def probe(self, scratch, budget):
        code, info = self._docker(["info", "--format", "{{.OSType}}"], scratch, budget)
        if code != 0 or info.strip() != b"linux":
            raise AgentError("SANDBOX_LINUX_DAEMON_REQUIRED")
        code, image = self._docker(["image", "inspect", "--format", "{{.Id}}", self.image], scratch, budget)
        if code != 0 or image.strip() != self.image.encode():
            raise AgentError("SANDBOX_IMAGE_NOT_LOCAL")
        with tempfile.TemporaryDirectory(prefix="sandbox-probe-", dir=scratch) as directory:
            code, output = self._execute(PROBE, Path(directory), scratch, budget)
        if code != 0 or output.strip() != b"flowstudio-isolation-v1":
            raise AgentError("SANDBOX_PROBE_FAILED")
        self._verified = scratch

    def _execute(self, program, snapshot, scratch, budget):
        if any(char in str(snapshot) for char in ',"\r\n'):
            raise AgentError("SANDBOX_UNSUPPORTED_MOUNT_PATH")
        name = "flowstudio-" + uuid.uuid4().hex
        argv = [
            "run", "--rm", "--pull=never", "--name", name, "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--user=65534:65534",
            "--pids-limit=64", "--memory=256m", "--memory-swap=256m", "--cpus=1",
            "--ulimit=nofile=128:128", "--log-driver=none",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m",
            "--mount", f"type=bind,source={snapshot},target=/project,readonly",
            "--workdir=/project", "--entrypoint=python3", self.image, "-I", "-B", "-c", program,
        ]
        try:
            deadline = min(budget.deadline, Budget.start(25, budget.cancelled).deadline)
            return self._docker(argv, scratch, Budget(deadline, budget.cancelled))
        finally:
            maintenance = Budget.start(8, Event())
            self._docker(["container", "rm", "-f", name], scratch, maintenance)
            code, names = self._docker(["container", "ls", "-a", "--filter", f"name={name}",
                                        "--format", "{{.Names}}"], scratch, maintenance)
            if code or names.strip():
                raise AgentError("SANDBOX_CLEANUP_UNCONFIRMED")

    def run(self, project, ids):
        if self._verified != project.scratch:
            raise AgentError("SANDBOX_NOT_VERIFIED")
        if any(check_id not in self.registry for check_id in ids):
            raise AgentError("CHECK_NOT_REGISTERED")
        with tempfile.TemporaryDirectory(prefix="check-input-", dir=project.scratch) as directory:
            snapshot = Path(directory)
            project.snapshot(snapshot)
            # The container runs without host user privileges.
            for item in (snapshot, *snapshot.rglob("*")):
                item.chmod(0o755 if item.is_dir() else 0o644)
            return tuple(self._check(self.registry[check_id], snapshot, project) for check_id in ids)

    def _check(self, spec, snapshot, project):
        program = (
            "import sys\nsys.path.insert(0, '/project')\n"
            f"try:\n    exec(compile({spec.program!r}, '<registered check>', 'exec'))\n"
            "except Exception as exc:\n"
            "    print('flowstudio-check-error:' + type(exc).__name__)\n"
            "    raise SystemExit(10)\n"
        )
        try:
            code, output = self._execute(program, snapshot, project.scratch, project.budget)
        except ExecutionError as exc:
            if exc.code != "PATCH_TOO_LARGE":
                raise
            return CheckEvidence(spec.check_id, "FAILED", 1, "CHECK_OUTPUT_LIMIT", spec.description)
        if code in {125, 126, 127}:
            raise AgentError("SANDBOX_CHECK_START_FAILED")
        if code != 0:
            marker = output.splitlines()[-1:] if code == 10 else []
            known = {b"AssertionError", b"ImportError", b"ModuleNotFoundError", b"NameError",
                     b"NotImplementedError", b"SyntaxError", b"TypeError", b"ValueError", b"IndexError"}
            error = marker[0].removeprefix(b"flowstudio-check-error:") if marker else b""
            detail = f"CHECK_EXCEPTION_{error.decode()}" if error in known else "CHECK_PROCESS_FAILED"
            return CheckEvidence(spec.check_id, "FAILED", code, detail, spec.description)
        try:
            actual = json.dumps(json.loads(output), sort_keys=True, allow_nan=False)
            expected = json.dumps(spec.expected, sort_keys=True, allow_nan=False)
        except (ValueError, RecursionError):
            return CheckEvidence(spec.check_id, "FAILED", code, "CHECK_INVALID_OUTPUT", spec.description)
        matched = actual == expected
        return CheckEvidence(spec.check_id, "PASSED" if matched else "FAILED", code,
                             "CHECK_MATCHED" if matched else "CHECK_EXPECTATION_MISMATCH", spec.description)
