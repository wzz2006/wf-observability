"""Offline comparison using the same tool handlers and fixture as the local loop."""
import asyncio
import tempfile
import unittest

from pydantic import BaseModel
from pydantic_ai import Agent, ModelRetry
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import UsageLimits

from lab import AFTER, BEFORE, FILE, TASK, Fixture, scenario


class Completion(BaseModel):
    summary: str


async def fixture_model(messages, info):
    index = sum(isinstance(part, ToolReturnPart) for message in messages for part in message.parts)
    name, args = scenario()[index]
    if name == "finish":
        name = info.output_tools[0].name
    return ModelResponse(parts=[ToolCallPart(name, args, f"call-{index}")])


def build_agent(fixture, events, model):
    agent = Agent(FunctionModel(model), output_type=Completion)

    def use(name, args):
        events.append(("started", name))
        try:
            return fixture.invoke(name, args)
        finally:
            events.append(("finished", name))

    @agent.tool_plain
    async def list_files():
        return use("list_files", {})

    @agent.tool_plain
    async def search_code(query: str):
        return use("search_code", {"query": query})

    @agent.tool_plain
    async def read_file(path: str):
        return use("read_file", {"path": path})

    @agent.tool_plain
    async def replace_text(path: str, old: str, new: str):
        return use("replace_text", {"path": path, "old": old, "new": new})

    @agent.output_validator
    async def verify(output: Completion) -> Completion:
        try:
            fixture.finish(output.summary)
        except ValueError as error:
            raise ModelRetry(str(error)) from error
        return output

    return agent


class PydanticLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.fixture = Fixture(root)
        self.events = []

    async def test_structured_result_and_tool_observations(self):
        result = await build_agent(self.fixture, self.events, fixture_model).run(
            TASK, usage_limits=UsageLimits(request_limit=8, tool_calls_limit=12))
        self.assertEqual(self.fixture.read(FILE), AFTER)
        self.assertEqual(self.fixture.finish(result.output.summary)["changed_files"], [FILE])
        self.assertEqual([name for phase, name in self.events if phase == "finished"],
                         ["list_files", "search_code", "read_file", "replace_text"])
        self.assertEqual(len(self.events), 8)
        ids = [part.tool_call_id for message in result.all_messages() for part in message.parts
               if isinstance(part, ToolCallPart)]
        self.assertEqual(ids, [f"call-{index}" for index in range(5)])

    async def test_request_limit(self):
        agent = build_agent(self.fixture, self.events, fixture_model)
        with self.assertRaises(UsageLimitExceeded):
            await agent.run(TASK, usage_limits=UsageLimits(request_limit=3))
        self.assertEqual(self.fixture.read(FILE), BEFORE)

    async def test_tool_limit(self):
        agent = build_agent(self.fixture, self.events, fixture_model)
        with self.assertRaises(UsageLimitExceeded):
            await agent.run(TASK, usage_limits=UsageLimits(tool_calls_limit=0))
        self.assertEqual(self.events, [])

    async def test_cancel_during_provider_wait(self):
        entered = asyncio.Event()

        async def pending(messages, info):
            entered.set()
            await asyncio.Event().wait()

        agent = build_agent(self.fixture, self.events, pending)
        task = asyncio.create_task(agent.run(TASK))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.events)
        self.assertEqual(self.fixture.read(FILE), BEFORE)
