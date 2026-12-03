"""DeepSeek Chat Completions transport with native tool calls and bounded subprocess I/O."""
import json
import os
from pathlib import Path
import sys

from ..execution.workspace import Budget, ExecutionError, child_environment, run_process
from .contracts import AgentError, ModelReply, ToolCall


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("non-finite number")


def parse_object(value):
    if not isinstance(value, str) or len(value) > 32_768:
        return None
    try:
        data = json.loads(value, object_pairs_hook=_object, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def decode_reply(response):
    try:
        usage = response["usage"]
        message = response["choices"][0]["message"]
        if not isinstance(message, dict):
            raise ValueError
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list) or len(calls) > 100:
            raise ValueError
        parsed = []
        for call in calls:
            name = call["function"]["name"]
            call_id = call["id"]
            if (call.get("type") != "function" or not isinstance(name, str) or not 0 < len(name) <= 80
                    or not isinstance(call_id, str) or not 0 < len(call_id) <= 128):
                raise ValueError
            parsed.append(ToolCall(call_id, name, parse_object(call["function"].get("arguments"))))
        return ModelReply(tuple(parsed), usage["prompt_tokens"], usage["completion_tokens"])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise AgentError("MODEL_PROTOCOL_ERROR") from None


class DeepSeekProvider:
    def __init__(self, *, model=None):
        self._key = os.environ.get("DEEPSEEK_API_KEY")
        if not self._key:
            raise AgentError("MISSING_DEEPSEEK_API_KEY")
        self.model = model or os.environ.get("FLOWSTUDIO_DEEPSEEK_MODEL") or "deepseek-flash"

    def complete(self, messages, tools, max_output_tokens, budget: Budget):
        env = child_environment()
        env["DEEPSEEK_API_KEY"] = self._key
        payload = json.dumps({
            "model": self.model, "messages": messages, "tools": tools, "tool_choice": "auto",
            "thinking": {"type": "disabled"}, "temperature": 0, "max_tokens": max_output_tokens,
        }, ensure_ascii=True, allow_nan=False).encode()
        worker = Path(__file__).with_name("transport_worker.py").resolve()
        try:
            code, data = run_process(
                [sys.executable, "-I", "-B", str(worker)], cwd=worker.parent,
                payload=payload, output_limit=1024 * 1024 + 256, budget=budget, env=env,
            )
        except ExecutionError as exc:
            if exc.status in {"ABANDONED", "TIMED_OUT"}:
                raise
            raise AgentError("MODEL_TRANSPORT_ERROR") from None
        except OSError:
            raise AgentError("MODEL_TRANSPORT_ERROR") from None
        try:
            response = json.loads(data)
        except (ValueError, RecursionError):
            raise AgentError("MODEL_TRANSPORT_ERROR") from None
        if code:
            error = response.get("error") if isinstance(response, dict) else None
            if isinstance(error, str) and error.startswith("MODEL_HTTP_") and error[11:].isdigit():
                raise AgentError(error)
            raise AgentError("MODEL_TRANSPORT_ERROR")
        return decode_reply(response)
