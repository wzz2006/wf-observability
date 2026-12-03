"""Guarded text tools and independently generated Git patches."""
import hashlib
import os
from pathlib import Path
import stat
import tempfile

from ..execution.coding_adapter import MAX_FILE_BYTES, _make_patch, _path_key, _stage_patch
from ..execution.workspace import ExecutionError, is_reparse
from .contracts import AgentError, ArtifactRef


def scoped_path(name):
    if _path_key(name) is None:
        raise AgentError("PATH_DENIED")
    return name


def text_excerpt(value, limit=4096):
    raw = value.encode("utf-8")
    return {"text": raw[:limit].decode("utf-8", errors="ignore"), "truncated": len(raw) > limit}


class Project:
    def __init__(self, root, scratch, request, budget):
        self.root = root
        self.scratch = scratch
        self.request = request
        self.budget = budget
        self.readable = request.permission.read_paths | request.permission.write_paths
        self.writable = request.permission.write_paths
        self.marker = (root / ".git").read_bytes()
        self.revision = 0

    def path(self, name, *, write=False, missing=False):
        self.budget.check()
        scoped_path(name)
        if name not in (self.writable if write else self.readable):
            raise AgentError("PATH_DENIED")
        if self.root.resolve(strict=True) != self.root or is_reparse(self.root.lstat()):
            raise AgentError("PATH_DENIED")
        cursor = self.root
        parts = name.split("/")
        for index, part in enumerate(parts):
            cursor /= part
            last = index == len(parts) - 1
            try:
                info = cursor.lstat()
            except FileNotFoundError:
                if missing and last:
                    return cursor
                raise AgentError("FILE_NOT_FOUND") from None
            if is_reparse(info) or cursor.resolve(strict=True) != cursor:
                raise AgentError("PATH_DENIED")
            if last:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise AgentError("PATH_DENIED")
            elif not stat.S_ISDIR(info.st_mode):
                raise AgentError("PATH_DENIED")
        return cursor

    def list_files(self, prefix):
        if prefix:
            scoped_path(prefix)
        found = []
        for name in sorted(self.readable):
            if prefix and name != prefix and not name.startswith(prefix + "/"):
                continue
            try:
                self.path(name)
            except AgentError as exc:
                if exc.code not in {"FILE_NOT_FOUND", "PATH_DENIED"}:
                    raise
                continue
            found.append(name)
        return {"files": found[:32], "truncated": len(found) > 32}

    def read(self, name):
        path = self.path(name)
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise AgentError("FILE_TOO_LARGE")
        if b"\0" in data:
            raise AgentError("NOT_UTF8_TEXT")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise AgentError("NOT_UTF8_TEXT") from None

    def read_file(self, path, start_line, end_line):
        if not 1 <= start_line <= end_line <= start_line + 199:
            raise AgentError("INVALID_RANGE")
        lines = self.read(path).splitlines()
        selected = "\n".join(lines[start_line - 1:end_line])
        return {"path": path, "start_line": start_line, "total_lines": len(lines), **text_excerpt(selected)}

    def search_code(self, query, prefix):
        needle = query.casefold()
        if prefix:
            scoped_path(prefix)
        matches = []
        for name in sorted(self.readable):
            if prefix and name != prefix and not name.startswith(prefix + "/"):
                continue
            self.budget.check()
            try:
                lines = self.read(name).splitlines()
            except AgentError as exc:
                if exc.code in {"FILE_NOT_FOUND", "NOT_UTF8_TEXT", "FILE_TOO_LARGE", "PATH_DENIED"}:
                    continue
                raise
            for number, line in enumerate(lines, 1):
                if needle in line.casefold():
                    if len(matches) == 12:
                        return {"matches": matches, "truncated": True}
                    matches.append({"path": name, "line": number, **text_excerpt(line, 200)})
                if number % 128 == 0:
                    self.budget.check()
        return {"matches": matches, "truncated": False}

    def apply_patch(self, path, old, new):
        target = self.path(path, write=True)
        content = self.read(path)
        if "\r\n" in content and "\n" not in content.replace("\r\n", ""):
            old = old.replace("\r\n", "\n").replace("\n", "\r\n")
            new = new.replace("\r\n", "\n").replace("\n", "\r\n")
        if old == new:
            raise AgentError("NO_CHANGES")
        offset = content.find(old)
        if offset < 0 or content.find(old, offset + 1) >= 0:
            raise AgentError("PATCH_CONTEXT_MISMATCH")
        patched = (content[:offset] + new + content[offset + len(old):]).encode("utf-8")
        if len(patched) > MAX_FILE_BYTES or b"\0" in patched:
            raise AgentError("INVALID_PATCH_TEXT")
        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.scratch, delete=False) as stream:
                pending = Path(stream.name)
                stream.write(patched)
            target = self.path(path, write=True)
            pending.chmod(stat.S_IMODE(target.stat().st_mode))
            self.budget.check()
            os.replace(pending, target)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
        return self._changed(path)

    def create_file(self, path, content):
        target = self.path(path, write=True, missing=True)
        if "\0" in content:
            raise AgentError("INVALID_PATCH_TEXT")
        pending = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.scratch, delete=False) as stream:
                pending = Path(stream.name)
                stream.write(content.encode("utf-8"))
            target = self.path(path, write=True, missing=True)
            self.budget.check()
            os.link(pending, target)
        except FileExistsError:
            raise AgentError("FILE_ALREADY_EXISTS") from None
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)
        return self._changed(path)

    def _changed(self, path):
        self.revision += 1
        return {"path": path, "workspace_revision": self.revision}

    def verified_patch(self):
        return _make_patch(self.root, self.scratch, self.budget, self.request.base_commit, self.marker,
                           {name.casefold() for name in self.writable}, exact_paths=self.writable)

    def git_diff(self):
        try:
            patch = self.verified_patch()
        except ExecutionError as exc:
            if exc.code == "NO_CHANGES":
                return {"text": "", "truncated": False, "changed": False}
            raise
        return {**text_excerpt(patch.decode("utf-8", errors="replace")),
                "changed": True, "sha256": hashlib.sha256(patch).hexdigest()}

    def publish(self, patch):
        path = _stage_patch(self.request.output_dir, patch, self.budget)
        return ArtifactRef(path, hashlib.sha256(patch).hexdigest(), len(patch), self.request.base_commit)

    def snapshot(self, destination):
        total = 0
        for name in sorted(self.readable):
            try:
                source = self.path(name)
            except AgentError as exc:
                if exc.code == "FILE_NOT_FOUND":
                    continue
                raise
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as stream:
                data = stream.read(MAX_FILE_BYTES + 1)
            total += len(data)
            if len(data) > MAX_FILE_BYTES or total > 32 * 1024 * 1024:
                raise AgentError("CHECK_INPUT_TOO_LARGE")
            target.write_bytes(data)
