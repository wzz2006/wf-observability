"""Native tool declarations and argument validation."""
from dataclasses import dataclass

from .contracts import AgentError


@dataclass(frozen=True)
class Tool:
    description: str
    fields: dict


def string(limit, minimum=1):
    return {"type": "string", "minLength": minimum, "maxLength": limit}


PATH = string(256)
PREFIX = string(256, 0)
LINE = {"type": "integer", "minimum": 1, "maximum": 1_000_000}
TOOLS = {
    "list_files": Tool("List existing authorized files below prefix. Use an empty prefix for the project.",
                       {"prefix": PREFIX}),
    "read_file": Tool("Read a 1-based inclusive range of at most 200 lines.",
                      {"path": PATH, "start_line": LINE, "end_line": LINE}),
    "search_code": Tool("Search authorized files for literal text, case-insensitively.",
                        {"query": string(160), "prefix": PREFIX}),
    "apply_patch": Tool("Replace exactly one matching old snippet in an authorized file. Include context for uniqueness.",
                        {"path": PATH, "old": string(4096), "new": string(4096, 0)}),
    "create_file": Tool("Create a new authorized text file in an existing directory.",
                        {"path": PATH, "content": string(8192, 0)}),
    "git_diff": Tool("Inspect a bounded excerpt of the actual Git diff against the frozen baseline.", {}),
    "run_checks": Tool("Run all registered self-checks in the isolated environment.", {}),
    "inspect_failure": Tool("Read the latest failed check or independent validation evidence.", {}),
    "submit_result": Tool("Submit a candidate summary. Call this tool alone; the host verifies the actual changes.",
                          {"summary": string(500)}),
}
WRITE_TOOLS = {"apply_patch", "create_file"}


class ToolRegistry:
    def __init__(self, definition, project, validation):
        available = definition.tools - (set() if definition.allow_writes else WRITE_TOOLS)
        self.tools = {name: tool for name, tool in TOOLS.items() if name in available}
        self.project = project
        self.validation = validation

    def schemas(self):
        return [{"type": "function", "function": {
            "name": name, "description": tool.description, "parameters": {
                "type": "object", "properties": tool.fields, "required": list(tool.fields),
                "additionalProperties": False,
            },
        }} for name, tool in self.tools.items()]

    def dispatch(self, call):
        if call.name not in self.tools:
            raise AgentError("TOOL_DENIED")
        args = call.arguments
        fields = self.tools[call.name].fields
        if not isinstance(args, dict) or args.keys() != fields.keys():
            raise AgentError("INVALID_TOOL_ARGUMENTS")
        for key, value in args.items():
            schema = fields[key]
            if schema["type"] == "string":
                if (not isinstance(value, str) or not schema["minLength"] <= len(value) <= schema["maxLength"]
                        or any(0xD800 <= ord(char) <= 0xDFFF for char in value)):
                    raise AgentError("INVALID_TOOL_ARGUMENTS")
            elif type(value) is not int or not schema["minimum"] <= value <= schema["maximum"]:
                raise AgentError("INVALID_TOOL_ARGUMENTS")

        if call.name == "submit_result":
            if not args["summary"].strip():
                raise AgentError("INVALID_TOOL_ARGUMENTS")
            return self.validation.submit(args["summary"].strip())
        if call.name == "inspect_failure":
            return {"failure": self.validation.last_failure}
        if call.name == "run_checks":
            return self.validation.self_check()
        return getattr(self.project, call.name)(**args)
