"""Мультиагентный режим: два мока Hermes за одним адаптером.

Проверяет, что токен определяет агента, запросы не пересекаются, состояния
потоков раздельные, а чужой токен на чужой путь получает 403.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
CATALOG = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"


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


@contextmanager
def _multi(state_dir: str):
    port_ui = _free_port()
    port_echo = _free_port()
    adapter_port = _free_port()
    procs = [
        subprocess.Popen(
            [PY, "-m", "uvicorn", "mock_hermes:app", "--host", "127.0.0.1", "--port", str(port_ui), "--log-level", "warning"],
            cwd=ROOT,
            env={**os.environ, "MOCK_MODE": "text_and_ui", "MOCK_API_KEY": "key_ui"},
        ),
        subprocess.Popen(
            [PY, "-m", "uvicorn", "mock_hermes:app", "--host", "127.0.0.1", "--port", str(port_echo), "--log-level", "warning"],
            cwd=ROOT,
            env={**os.environ, "MOCK_MODE": "echo_user", "MOCK_API_KEY": "key_echo"},
        ),
    ]
    config = Path(state_dir) / "agents.yaml"
    config.write_text(
        "agents:\n"
        f"  - id: ui\n    url: http://127.0.0.1:{port_ui}\n    api_key: key_ui\n    token: token-ui\n"
        f"  - id: echo\n    url: http://127.0.0.1:{port_echo}\n    api_key: key_echo\n    token: token-echo\n",
        encoding="utf-8",
    )
    adapter = subprocess.Popen(
        [PY, "-m", "uvicorn", "hermes_a2ui.server:app", "--host", "127.0.0.1", "--port", str(adapter_port), "--log-level", "warning"],
        cwd=ROOT,
        env={
            **os.environ,
            "A2UI_AGENTS_FILE": str(config),
            "A2UI_STATE_DIR": str(Path(state_dir) / "state"),
            "A2UI_RETRY": "1",
            "LOG_LEVEL": "WARNING",
        },
    )
    procs.append(adapter)
    try:
        _wait(f"http://127.0.0.1:{port_ui}/docs")
        _wait(f"http://127.0.0.1:{port_echo}/docs")
        _wait(f"http://127.0.0.1:{adapter_port}/health")
        yield f"http://127.0.0.1:{adapter_port}"
    finally:
        for process in procs:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def _body(thread: str, text: str = "Покажи сводку по полю") -> dict:
    return {
        "threadId": thread,
        "runId": "run_" + thread,
        "messages": [{"id": "m1", "role": "user", "content": text}],
        "forwardedProps": {"a2uiRendererCapabilities": {"1.0": {"supportedCatalogIds": [CATALOG]}}},
    }


def _events(base: str, token: str, body: dict, path: str = "/awp") -> list[dict]:
    events: list[dict] = []
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with httpx.stream("POST", base + path, json=body, headers=headers, timeout=90) as response:
        assert response.status_code == 200, response.status_code
        assert response.headers.get("x-a2ui-agent")
        for line in response.iter_lines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


def _text(events: list[dict]) -> str:
    return "".join(e.get("delta", "") for e in events if e.get("type") == "TEXT_MESSAGE_CONTENT")


def _activities(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "ACTIVITY_SNAPSHOT"]


def test_tokens_route_to_different_agents():
    with tempfile.TemporaryDirectory() as tmp, _multi(tmp) as base:
        ui_events = _events(base, "token-ui", _body("thr_ui"))
        echo_events = _events(base, "token-echo", _body("thr_echo", "привет UI-агенту"))

        # ui-мок отвечает текстом + поверхностью
        assert _activities(ui_events), [e.get("type") for e in ui_events]
        # echo-мок возвращает полученный текст и никаких поверхностей
        assert not _activities(echo_events)
        assert "привет UI-агенту" in _text(echo_events)

        listed = httpx.get(base + "/agents", timeout=10).json()["agents"]
        assert {row["id"] for row in listed} == {"ui", "echo"}
        # ключи и токены наружу не отдаются
        assert all("key" not in json.dumps(row) and "token" not in json.dumps(row) for row in listed)


def test_unknown_token_rejected_and_foreign_path_forbidden():
    with tempfile.TemporaryDirectory() as tmp, _multi(tmp) as base:
        headers = {"Content-Type": "application/json", "Authorization": "Bearer nope"}
        assert httpx.post(base + "/awp", json=_body("t"), headers=headers, timeout=10).status_code == 401
        headers = {"Content-Type": "application/json", "Authorization": "Bearer token-echo"}
        response = httpx.post(base + "/a/ui/awp", json=_body("t"), headers=headers, timeout=10)
        assert response.status_code == 403, response.status_code


def test_state_isolated_per_agent():
    with tempfile.TemporaryDirectory() as tmp, _multi(tmp) as base:
        _events(base, "token-ui", _body("thr_same"))
        _events(base, "token-echo", _body("thr_same", "второй агент"))
        state = Path(tmp) / "state"
        dirs = sorted(p.name for p in state.iterdir() if p.is_dir())
        assert dirs == ["echo", "ui"], dirs


def test_metrics_have_agent_labels():
    with tempfile.TemporaryDirectory() as tmp, _multi(tmp) as base:
        _events(base, "token-ui", _body("thr_metric"))
        text = httpx.get(base + "/metrics", timeout=10).text
        assert 'agent="ui"' in text, text[:400]
