"""Telemetry switched on: logs, traces and metrics reach an OTLP collector.

OpenTelemetry's providers are set once for a process, so the gateway runs in one of its own.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GATEWAY = """
from fastapi.testclient import TestClient
from app.config import GatewayConfig
from app.main import create_app
from opentelemetry import logs, metrics, trace

with TestClient(create_app(config=GatewayConfig(allow_anonymous=True))) as client:
    assert client.get("/apim/health").status_code == 200
    client.get("/no-such-api")
for provider in (trace.get_tracer_provider(), metrics.get_meter_provider(), logs.get_logger_provider()):
    provider.force_flush()
"""


def test_logs_traces_and_metrics_are_exported() -> None:
    received: dict[str, bytes] = {}

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received[self.path] = received.get(self.path, b"") + body
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    collector = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("OTEL_")}
    try:
        run = subprocess.run(
            [sys.executable, "-c", GATEWAY],
            env={
                **inherited,
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{collector.server_port}",
                "OTEL_EXPORTER_OTLP_COMPRESSION": "none",
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        collector.shutdown()
        collector.server_close()

    assert run.returncode == 0, run.stderr
    assert set(received) == {"/v1/logs", "/v1/metrics", "/v1/traces"}
    assert b"no-such-api" in received["/v1/logs"]
