"""`uvicorn app.main:app` still finds an app, though importing app.main no longer builds one."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import httpx


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_uvicorn_serves_the_process_app_built_on_first_read() -> None:
    port = _free_port()
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("OTEL_", "APIM_"))}
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=environment,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 60
        health = None
        while time.monotonic() < deadline:
            try:
                health = httpx.get(f"{base}/apim/health", timeout=2)
                break
            except httpx.TransportError:
                assert server.poll() is None, "uvicorn exited before it listened"
                time.sleep(0.2)
        assert health is not None, "uvicorn never listened"
        assert health.status_code == 200
        assert health.json() == {"status": "healthy"}
        assert httpx.get(f"{base}/apim/startup", timeout=5).json() == {"status": "started"}
        assert httpx.get(f"{base}/no-such-api", timeout=5).status_code == 404
    finally:
        server.terminate()
        try:
            server.wait(timeout=20)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
