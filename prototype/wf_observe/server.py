from __future__ import annotations

import argparse
import json
import mimetypes
import re
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .runtime import RunConflict, RunNotFound, RunStore, SimulationManager


WEB_ROOT = Path(__file__).resolve().parents[1] / "web"
RUN_PATH = re.compile(r"^/api/v1/runs/([^/]+)$")
EVENTS_PATH = re.compile(r"^/api/v1/runs/([^/]+)/events$")
STREAM_PATH = re.compile(r"^/api/v1/runs/([^/]+)/stream$")
REPORT_PATH = re.compile(r"^/api/v1/runs/([^/]+)/report$")
RUN_ACTION_PATH = re.compile(r"^/api/v1/runs/([^/]+)/actions$")
TASK_ACTION_PATH = re.compile(r"^/api/v1/runs/([^/]+)/tasks/([^/]+)/actions$")


class Application:
    def __init__(self, data_dir: str | Path | None = None, step_delay: float = 0.35) -> None:
        self.store = RunStore(data_dir=data_dir)
        self.manager = SimulationManager(self.store, step_delay=step_delay)


class ApiHandler(BaseHTTPRequestHandler):
    app: Application
    server_version = "WF-Observability/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        print(
            f"{self.address_string()} [{self.log_date_time_string()}] {format % args}",
            flush=True,
        )

    def _send_json(self, status: int, value: Any) -> None:
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json(
            status,
            {
                "error": {
                    "code": code,
                    "message": message,
                }
            },
        )

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 1_048_576:
            raise RunConflict("request body exceeds 1 MiB")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RunConflict(f"invalid JSON: {exc.msg}") from exc
        if not isinstance(value, dict):
            raise RunConflict("request body must be a JSON object")
        return value

    def _serve_static(self, path: str) -> None:
        if path == "/":
            target = WEB_ROOT / "index.html"
        else:
            target = WEB_ROOT / unquote(path.lstrip("/"))
        try:
            resolved = target.resolve(strict=True)
            if not resolved.is_relative_to(WEB_ROOT.resolve()) or not resolved.is_file():
                raise FileNotFoundError
            content = resolved.read_bytes()
        except (OSError, ValueError):
            self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", "static file not found")
            return
        content_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {
            "application/javascript",
            "application/json",
        }:
            content_type += "; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _stream(self, run_id: str, query: dict[str, list[str]]) -> None:
        if not self.app.store.exists(run_id):
            self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"unknown run: {run_id}")
            return
        after_seq = int(query.get("after_seq", ["0"])[0])
        last_event_id = self.headers.get("Last-Event-ID", "")
        if ":" in last_event_id:
            try:
                after_seq = max(after_seq, int(last_event_id.rsplit(":", 1)[1]))
            except ValueError:
                pass
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        cursor = after_seq
        last_write = time.monotonic()
        try:
            while True:
                events = self.app.store.events(run_id, after_seq=cursor, limit=1000)
                for event in events:
                    cursor = event["seq"]
                    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                    frame = (
                        f"id: {run_id}:{cursor}\n"
                        "event: run-event\n"
                        f"data: {data}\n\n"
                    )
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                    last_write = time.monotonic()
                snapshot = self.app.store.snapshot(run_id)
                if (
                    snapshot["run"]["status"]
                    in {"SUCCEEDED", "FAILED", "CANCELED"}
                    and not events
                ):
                    self.wfile.write(b"event: stream-end\ndata: {}\n\n")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if time.monotonic() - last_write > 15:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
                time.sleep(0.4)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Last-Event-ID")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path == "/api/v1/health":
                self._send_json(HTTPStatus.OK, {"status": "ok", "runtime": self.server_version})
                return
            if path == "/api/v1/runs":
                self._send_json(
                    HTTPStatus.OK,
                    {"runs": self.app.store.list_runs()},
                )
                return
            if path == "/api/v1/workflows/profiles":
                self._send_json(
                    HTTPStatus.OK,
                    {"profiles": self.app.store.profiles()},
                )
                return
            match = STREAM_PATH.match(path)
            if match:
                self._stream(unquote(match.group(1)), query)
                return
            match = EVENTS_PATH.match(path)
            if match:
                run_id = unquote(match.group(1))
                after_seq = int(query.get("after_seq", ["0"])[0])
                limit = int(query.get("limit", ["500"])[0])
                events = self.app.store.events(run_id, after_seq=after_seq, limit=limit)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "events": events,
                        "next_cursor": events[-1]["seq"] if events else after_seq,
                    },
                )
                return
            match = REPORT_PATH.match(path)
            if match:
                self._send_json(
                    HTTPStatus.OK,
                    self.app.store.report(unquote(match.group(1))),
                )
                return
            match = RUN_PATH.match(path)
            if match:
                at_seq_value = query.get("at_seq", [None])[0]
                at_seq = int(at_seq_value) if at_seq_value is not None else None
                self._send_json(
                    HTTPStatus.OK,
                    self.app.store.snapshot(unquote(match.group(1)), at_seq=at_seq),
                )
                return
            if path.startswith("/api/"):
                self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", "API route not found")
                return
            self._serve_static(path)
        except RunNotFound as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "RUN_NOT_FOUND", str(exc))
        except (ValueError, RunConflict) as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", str(exc))
        except Exception as exc:
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "INTERNAL_ERROR",
                str(exc),
            )

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json()
            if path == "/api/v1/runs":
                profile_id = str(body.get("profile_id", "lightweight-service-v1"))
                scenario = str(body.get("scenario", "success"))
                snapshot = self.app.manager.create(profile_id, scenario)
                self._send_json(HTTPStatus.CREATED, snapshot)
                return
            match = RUN_ACTION_PATH.match(path)
            if match:
                run_id = unquote(match.group(1))
                action = str(body.get("action", ""))
                reason = str(body.get("reason", ""))
                self._send_json(
                    HTTPStatus.OK,
                    self.app.manager.act(run_id, action, reason),
                )
                return
            match = TASK_ACTION_PATH.match(path)
            if match:
                run_id = unquote(match.group(1))
                task_id = unquote(match.group(2))
                action = str(body.get("action", ""))
                reason = str(body.get("reason", ""))
                self._send_json(
                    HTTPStatus.OK,
                    self.app.manager.act_task(run_id, task_id, action, reason),
                )
                return
            self._send_error_json(HTTPStatus.NOT_FOUND, "NOT_FOUND", "API route not found")
        except RunNotFound as exc:
            self._send_error_json(HTTPStatus.NOT_FOUND, "RUN_NOT_FOUND", str(exc))
        except RunConflict as exc:
            self._send_error_json(HTTPStatus.CONFLICT, "RUN_CONFLICT", str(exc))
        except Exception as exc:
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "INTERNAL_ERROR",
                str(exc),
            )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the workflow observability prototype.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument(
        "--step-delay",
        type=float,
        default=0.35,
        help="Simulated delay between observable execution steps.",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    application = Application(data_dir=args.data_dir, step_delay=args.step_delay)
    handler = type("BoundApiHandler", (ApiHandler,), {"app": application})
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"WF Observability running at http://{args.host}:{args.port}", flush=True)
    print(f"Event data: {application.store.data_dir}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
