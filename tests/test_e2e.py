"""E2E на моке: мок Hermes + адаптер + тестовый клиент.

Проверяет порядок событий RUN_STARTED -> TEXT_* / CUSTOM(a2ui) -> RUN_FINISHED
без вызовов реальной модели.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait(url: str, timeout: float = 25.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(url, timeout=1.0).status_code < 500:
                return
        except Exception:
            pass
        time.sleep(0.3)
    raise RuntimeError(f"{url} не поднялся")


@pytest.fixture(scope="module")
def servers():
    hermes_port = _free_port()
    adapter_port = _free_port()
    env = {**os.environ, "MOCK_MODE": "text_and_ui", "MOCK_API_KEY": "testkey"}
    mock = subprocess.Popen(
        [PY, "-m", "uvicorn", "mock_hermes:app", "--host", "127.0.0.1", "--port", str(hermes_port), "--log-level", "warning"],
        cwd=ROOT,
        env=env,
    )
    adapter_env = {
        **os.environ,
        "HERMES_API_URL": f"http://127.0.0.1:{hermes_port}",
        "HERMES_API_KEY": "testkey",
        "A2UI_TOKEN": "",
        "LOG_LEVEL": "WARNING",
    }
    adapter = subprocess.Popen(
        [PY, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(adapter_port), "--log-level", "warning"],
        cwd=ROOT,
        env=adapter_env,
    )
    try:
        _wait(f"http://127.0.0.1:{hermes_port}/docs")
        _wait(f"http://127.0.0.1:{adapter_port}/health")
        yield f"http://127.0.0.1:{adapter_port}/awp"
    finally:
        for process in (adapter, mock):
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def test_stream_order(servers):
    result = subprocess.run(
        [PY, "test_agui_client.py", "--url", servers],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "A2UI-сообщений: 12" in result.stdout
    assert "OK: порядок событий" in result.stdout


def test_missing_capabilities_yields_run_error(servers):
    body = {"threadId": "t", "runId": "r", "messages": [{"id": "m", "role": "user", "content": "привет"}]}
    with httpx.stream("POST", servers, json=body, timeout=30) as response:
        events = [line for line in response.iter_lines() if line.startswith("data:")]
    assert any('"RUN_ERROR"' in e for e in events), events
    assert any("no_capabilities" in e for e in events), events
