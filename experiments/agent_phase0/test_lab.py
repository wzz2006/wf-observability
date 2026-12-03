import asyncio
import tempfile
import unittest

from lab import AFTER, BEFORE, FILE, Fixture, call, run, scripted


class LocalLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.fixture = Fixture(root)
        self.events = []

    async def test_structured_result_and_events(self):
        receipt = await run(scripted, self.fixture, self.events.append)
        self.assertEqual(self.fixture.read(FILE), AFTER)
        self.assertEqual(receipt["result"]["changed_files"], [FILE])
        self.assertEqual(receipt["requests"], 5)
        started = [event["call_id"] for event in self.events if event["type"] == "tool.started"]
        finished = [event["call_id"] for event in self.events if event["type"] == "tool.finished"]
        self.assertEqual(started, finished)
        self.assertEqual(len(started), 5)

    async def test_request_limit(self):
        receipt = await run(scripted, self.fixture, self.events.append, requests=3)
        self.assertEqual(receipt["error"], "REQUEST_BUDGET")
        self.assertEqual(self.fixture.read(FILE), BEFORE)

    async def test_tool_budget_before_batch(self):
        async def batch(messages):
            return {"tool_calls": [call(0, "list_files", {}), call(1, "read_file", {"path": FILE})]}

        receipt = await run(batch, self.fixture, self.events.append, calls=1)
        self.assertEqual(receipt["error"], "TOOL_BUDGET")
        self.assertEqual(receipt["tool_calls"], 0)

    async def test_duplicate_id(self):
        async def repeat(messages):
            return {"tool_calls": [call(0, "list_files", {})]}

        receipt = await run(repeat, self.fixture, self.events.append)
        self.assertEqual(receipt["error"], "DUPLICATE_OR_EMPTY_CALL_ID")
        self.assertEqual(receipt["tool_calls"], 1)

    async def test_invalid_edit_and_early_finish(self):
        for name, args in [
            ("read_file", {"path": "../greeting.py"}),
            ("replace_text", {"path": "notes.txt", "old": "A", "new": "B"}),
            ("finish", {"summary": "Claimed success"}),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.fixture.invoke(name, args)

    async def test_deadline(self):
        async def pending(messages):
            await asyncio.Event().wait()

        receipt = await run(pending, self.fixture, self.events.append, seconds=0.01)
        self.assertEqual(receipt["error"], "DEADLINE")
        self.assertEqual(receipt["tool_calls"], 0)

    async def test_cancel_during_provider_wait(self):
        entered = asyncio.Event()

        async def pending(messages):
            entered.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(run(pending, self.fixture, self.events.append))
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.events[-1]["status"], "CANCELED")
        self.assertEqual(self.fixture.read(FILE), BEFORE)

class DeepSeekProtocolTests(unittest.TestCase):
    def test_wire_request_and_response(self):
        import json
        from unittest.mock import MagicMock, patch
        from lab import DeepSeek, TOOLS

        opener = MagicMock()
        assistant = {"role": "assistant", "tool_calls": [call(0, "list_files", {})]}
        opener.open.return_value.__enter__.return_value.read.return_value = json.dumps(
            {"choices": [{"message": assistant}]}
        ).encode()
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "fixture-token",
                                       "FLOWSTUDIO_DEEPSEEK_MODEL": "fixture-model"}):
            provider = DeepSeek()
        with patch("lab.urllib.request.build_opener", return_value=opener):
            messages = [{"role": "user", "content": "Inspect the fixture."}]
            self.assertEqual(provider.request(messages), assistant)
        request = opener.open.call_args.args[0]
        data = json.loads(request.data)
        self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
        self.assertEqual(data["model"], "fixture-model")
        self.assertEqual(data["messages"], messages)
        self.assertEqual(data["tools"], TOOLS)
        self.assertEqual(data["tool_choice"], "auto")

    def test_unconfigured_credential(self):
        from unittest.mock import patch
        from lab import DeepSeek, RunError

        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RunError, "^MISSING_DEEPSEEK_API_KEY$"):
                DeepSeek()
