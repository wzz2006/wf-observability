from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from prototype.wf_observe.server import ApiHandler, Application


class QuietApiHandler(ApiHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


class HttpIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.application = Application(data_dir=cls.temp_dir.name, step_delay=0)
        handler = type(
            "TestApiHandler",
            (QuietApiHandler,),
            {"app": cls.application},
        )
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls._join()
        cls.temp_dir.cleanup()

    @classmethod
    def _join(cls) -> None:
        cls.thread.join(timeout=2)

    def request(self, method: str, path: str, body: dict | None = None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if payload else {}
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        content_type = response.getheader("Content-Type", "")
        data = response.read()
        connection.close()
        if "application/json" in content_type:
            return response.status, json.loads(data)
        return response.status, data

    def test_health_runs_snapshot_events_and_report(self) -> None:
        status, health = self.request("GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        status, runs = self.request("GET", "/api/v1/runs")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(runs["runs"]), 1)
        self.assertIn(
            "run_meeting_room_001",
            {run["id"] for run in runs["runs"]},
        )

        status, snapshot = self.request(
            "GET",
            "/api/v1/runs/run_meeting_room_001",
        )
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["run"]["status"], "SUCCEEDED")

        status, events = self.request(
            "GET",
            "/api/v1/runs/run_meeting_room_001/events?after_seq=26",
        )
        self.assertEqual(status, 200)
        self.assertEqual(events["events"][0]["seq"], 27)

        status, report = self.request(
            "GET",
            "/api/v1/runs/run_meeting_room_001/report",
        )
        self.assertEqual(status, 200)
        self.assertEqual(report["event_range"]["count"], 29)

    def test_create_run_and_follow_it_to_completion(self) -> None:
        status, created = self.request(
            "POST",
            "/api/v1/runs",
            {"profile_id": "lightweight-service-v1", "scenario": "success"},
        )
        self.assertEqual(status, 201)
        run_id = created["run"]["id"]
        deadline = time.monotonic() + 3
        snapshot = created
        while time.monotonic() < deadline:
            status, snapshot = self.request("GET", f"/api/v1/runs/{run_id}")
            if snapshot["run"]["status"] == "SUCCEEDED":
                break
            time.sleep(0.02)
        self.assertEqual(snapshot["run"]["status"], "SUCCEEDED")
        self.assertEqual(snapshot["counters"]["completed"], 4)

    def test_static_frontend_is_served(self) -> None:
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"WF Observatory", body)


if __name__ == "__main__":
    unittest.main()
