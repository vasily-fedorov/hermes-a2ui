"""E2E на моке: мок Hermes + адаптер + тестовый клиент.

Проверяет порядок событий RUN_STARTED -> TEXT_* / ACTIVITY_SNAPSHOT(a2ui-surface) -> RUN_FINISHED,
автоповтор после отклонённого блока и восстановление surface из хранилища.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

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


@contextmanager
def _servers(mock_mode: str, state_dir: str, *, token: str = "", hermes_key: str = "testkey"):
    hermes_port = _free_port()
    adapter_port = _free_port()
    mock = subprocess.Popen(
        [PY, "-m", "uvicorn", "mock_hermes:app", "--host", "127.0.0.1", "--port", str(hermes_port), "--log-level", "warning"],
        cwd=ROOT,
        env={**os.environ, "MOCK_MODE": mock_mode, "MOCK_API_KEY": "testkey"},
    )
    adapter = subprocess.Popen(
        [PY, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(adapter_port), "--log-level", "warning"],
        cwd=ROOT,
        env={
            **os.environ,
            "HERMES_API_URL": f"http://127.0.0.1:{hermes_port}",
            "HERMES_API_KEY": hermes_key,
            "A2UI_TOKEN": token,
            "A2UI_RETRY": "1",
            "A2UI_STATE_DIR": state_dir,
            "LOG_LEVEL": "WARNING",
        },
    )
    try:
        _wait(f"http://127.0.0.1:{hermes_port}/docs")
        _wait(f"http://127.0.0.1:{adapter_port}/health")
        yield f"http://127.0.0.1:{adapter_port}"
    finally:
        for process in (adapter, mock):
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def _body(thread: str = "thr_e2e") -> dict:
    from hermes_a2ui.cli import build_input

    return build_input("Покажи сводку по полю", thread, "run_e2e")


def _events(base: str, body: dict) -> list[dict]:
    events: list[dict] = []
    with httpx.stream("POST", base + "/awp", json=body, timeout=90) as response:
        for line in response.iter_lines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


def _customs(events: list[dict]) -> list[str]:
    return [e.get("name", "") for e in events if e.get("type") == "CUSTOM"]


def _activities(events: list[dict]) -> list[dict]:
    return [e for e in events if e.get("type") == "ACTIVITY_SNAPSHOT"]


def test_stream_order(tmp_path):
    with _servers("text_and_ui", str(tmp_path)) as base:
        result = subprocess.run(
            [PY, "test_agui_client.py", "--url", f"{base}/awp"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "A2UI-сообщений: 12" in result.stdout
        assert "OK: порядок событий" in result.stdout


def test_missing_capabilities_answers_text(tmp_path):
    # Без capabilities — обычный текстовый ответ, никаких RUN_ERROR.
    with _servers("text_only", str(tmp_path)) as base:
        body = {"threadId": "t", "runId": "r", "messages": [{"id": "m", "role": "user", "content": "привет"}]}
        events = _events(base, body)
        assert not any(e.get("type") == "RUN_ERROR" for e in events)
        assert not _activities(events)
        assert any(e.get("type") == "TEXT_MESSAGE_CONTENT" for e in events)
        assert events[-1].get("type") == "RUN_FINISHED"


def test_client_capabilities_v09_no_error(tmp_path):
    # Только устаревший ключ с v0.9 — отвечаем текстом, но не отказываем.
    with _servers("text_only", str(tmp_path)) as base:
        body = {
            "threadId": "t2",
            "runId": "r2",
            "messages": [{"id": "m", "role": "user", "content": "привет"}],
            "forwardedProps": {
                "a2uiClientCapabilities": {
                    "v0.9": {"supportedCatalogIds": ["https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"]}
                }
            },
        }
        events = _events(base, body)
        assert not any(e.get("type") == "RUN_ERROR" for e in events)
        assert not _activities(events)


def test_user_action_canonical_and_legacy(tmp_path):
    # Т2 и Т5: действие доходит до модели в форме a2uiAction.userAction и в плоской.
    action = {
        "name": "order_submit",
        "surfaceId": "order_form",
        "sourceComponentId": "submit_btn",
        "timestamp": "2026-12-13T14:00:00Z",
        "context": {"client": "Ромашка"},
    }
    with _servers("echo_user", str(tmp_path)) as base:
        for nested in (True, False):
            body = {
                "threadId": "t3",
                "runId": "r3",
                "messages": [],
                "forwardedProps": {
                    "a2uiRendererCapabilities": {
                        "1.0": {"supportedCatalogIds": [  # наш каталог
                            "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
                        ]}
                    },
                    "a2uiAction": {"userAction": action} if nested else action,
                },
            }
            events = _events(base, body)
            text = "".join(
                e.get("delta", "") for e in events if e.get("type") == "TEXT_MESSAGE_CONTENT"
            )
            assert "order_submit" in text, (nested, text)
            assert "Ромашка" in text, (nested, text)


def test_retry_after_invalid_block(tmp_path):
    with _servers("invalid_once", str(tmp_path)) as base:
        events = _events(base, _body("thr_retry"))
        names = _customs(events)
        assert not names, names  # CUSTOM больше не отправляется вообще
        assert _activities(events), [e.get("type") for e in events]  # повтор собрал интерфейс
        assert not any(e.get("type") == "RUN_ERROR" for e in events)
        assert events[-1].get("type") == "RUN_FINISHED"


def test_invalid_block_reported_when_retry_fails(tmp_path):
    with _servers("bad_json", str(tmp_path)) as base:
        events = _events(base, _body("thr_bad"))
        assert not _customs(events), _customs(events)
        errors = [e for e in events if e.get("type") == "RUN_ERROR"]
        assert errors, [e.get("type") for e in events]
        assert errors[-1].get("code") == "a2ui_invalid_block"
        assert events[-1].get("type") == "RUN_ERROR"


def _surface_activities(events: list[dict], surface_id: str) -> list[dict]:
    return [
        event
        for event in _activities(events)
        if event.get("activityType") == "a2ui-surface"
        and event.get("messageId") == f"a2ui-surface-{surface_id}"
    ]


def test_surface_restored_from_store(tmp_path):
    with _servers("text_and_ui", str(tmp_path)) as base:
        first = _events(base, _body("thr_persist"))
        assert _activities(first)
    with _servers("update_only", str(tmp_path)) as base2:
        second = _events(base2, _body("thr_persist"))
        assert not any(e.get("type") == "RUN_ERROR" for e in second), second
        activities = _surface_activities(second, "gallery-stats-card")
        assert len(activities) == 1, activities
        operations = (activities[0].get("content") or {}).get("a2ui_operations", [])
        kinds = [next(key for key in operation if key != "version") for operation in operations]
        assert kinds[0] == "deleteSurface", kinds
        assert kinds[1] == "createSurface", kinds
        assert kinds.count("deleteSurface") == 1, kinds
        assert kinds.index("createSurface") < len(kinds) - 1
        assert kinds[-1] == "updateDataModel", kinds
        assert all(kinds.index("createSurface") < i for i, kind in enumerate(kinds) if kind.startswith("update")), kinds
        assert "a2ui_error" not in _customs(second), _customs(second)


def test_repeat_surface_has_create_before_updates(tmp_path):
    with _servers("text_and_ui", str(tmp_path)) as base:
        for run_index in range(2):
            events = _events(base, _body("thr_repeat"))
            assert not any(e.get("type") == "RUN_ERROR" for e in events), (run_index, events)
            activities = _surface_activities(events, "gallery-stats-card")
            assert len(activities) == 1, (run_index, activities)
            operations = (activities[0].get("content") or {}).get("a2ui_operations", [])
            kinds = [next(key for key in operation if key != "version") for operation in operations]
            assert kinds, (run_index, kinds)
            if run_index == 0:
                assert kinds[0] == "createSurface", kinds
            else:
                assert kinds[0] == "deleteSurface", kinds
                assert kinds[1] == "createSurface", kinds
                assert kinds.count("deleteSurface") == 1, kinds
            create_index = kinds.index("createSurface")
            assert all(
                create_index < index
                for index, kind in enumerate(kinds)
                if kind in ("updateComponents", "updateDataModel")
            ), kinds
            assert events[-1].get("type") == "RUN_FINISHED"

def _post_raw(base: str, content: str | bytes, headers: dict[str, str]) -> httpx.Response:
    return httpx.post(base + "/awp", content=content, headers=headers, timeout=30)


def test_headers_ok_streams_sse(tmp_path):
    with _servers("text_and_ui", str(tmp_path)) as base:
        body = _body("thr_headers_ok")
        headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "text/event-stream"}
        response = _post_raw(base, json.dumps(body), headers)
        assert response.status_code == 200, (response.status_code, response.text[:300])
        assert response.headers.get("content-type", "").startswith("text/event-stream")
        events = [
            json.loads(line[5:].strip())
            for line in response.text.splitlines()
            if line.startswith("data:")
        ]
        types = [event.get("type") for event in events]
        assert "RUN_STARTED" in types, types
        assert "RUN_FINISHED" in types, types


def test_invalid_body_http_400(tmp_path):
    with _servers("text_and_ui", str(tmp_path)) as base:
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        cases = [
            ("{bad json", "тело не JSON"),
            ("[]", "объектом RunAgentInput"),
            (json.dumps({"threadId": "t", "runId": "r"}), "не прошёл валидацию"),
            (
                json.dumps({"threadId": "t", "runId": "r", "messages": "bad"}),
                "не прошёл валидацию",
            ),
        ]
        for content, fragment in cases:
            response = _post_raw(base, content, headers)
            assert response.status_code == 400, (content, response.status_code, response.text[:300])
            assert "text/event-stream" not in response.headers.get("content-type", "")
            payload = response.json()
            assert "error" in payload, payload
            assert fragment in payload["error"], payload
            assert "data:" not in response.text
            assert "invalid_request" not in response.text


def test_wrong_content_type_415(tmp_path):
    with _servers("text_only", str(tmp_path)) as base:
        headers = {"Content-Type": "text/plain", "Accept": "text/event-stream"}
        response = _post_raw(base, json.dumps(_body("thr_ct")), headers)
        assert response.status_code == 415, (response.status_code, response.text[:300])
        assert "text/event-stream" not in response.headers.get("content-type", "")
        assert response.json() == {"error": "Content-Type должен быть application/json"}
        assert "data:" not in response.text


def test_wrong_accept_406(tmp_path):
    with _servers("text_only", str(tmp_path)) as base:
        headers = {"Content-Type": "application/json", "Accept": "text/html"}
        response = _post_raw(base, json.dumps(_body("thr_accept")), headers)
        assert response.status_code == 406, (response.status_code, response.text[:300])
        assert "text/event-stream" not in response.headers.get("content-type", "")
        assert response.json() == {"error": "Accept должен допускать text/event-stream"}
        assert "data:" not in response.text


def test_accept_absent_allowed(tmp_path):
    with _servers("text_and_ui", str(tmp_path)) as base:
        headers = {"Content-Type": "application/json"}
        response = _post_raw(base, json.dumps(_body("thr_no_accept")), headers)
        assert response.status_code == 200, (response.status_code, response.text[:300])
        assert response.headers.get("content-type", "").startswith("text/event-stream")


def test_approval_required(tmp_path):
    with _servers("approval", str(tmp_path)) as base:
        events = _events(base, _body("thr_approval"))
        errors = [e for e in events if e.get("type") == "RUN_ERROR"]
        assert errors, [e.get("type") for e in events]
        assert errors[-1].get("code") == "approval_required", errors
        assert not any(e.get("type") == "RUN_FINISHED" for e in events), [e.get("type") for e in events]


def test_single_mode_401(tmp_path):
    with _servers("text_and_ui", str(tmp_path), token="secret") as base:
        body = _body("thr_auth")
        base_headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        for auth in (None, "Bearer wrong"):
            headers = dict(base_headers)
            if auth:
                headers["Authorization"] = auth
            response = _post_raw(base, json.dumps(body), headers)
            assert response.status_code == 401, (auth, response.status_code, response.text[:300])
            content_type = response.headers.get("content-type", "")
            assert "text/event-stream" not in content_type, content_type
            assert "application/json" in content_type, content_type
            assert "error" in response.json() or "detail" in response.json(), response.text
            assert "data:" not in response.text

        headers = {**base_headers, "Authorization": "Bearer secret"}
        response = _post_raw(base, json.dumps(body), headers)
        assert response.status_code == 200, (response.status_code, response.text[:300])
        assert response.headers.get("content-type", "").startswith("text/event-stream")
        events = [
            json.loads(line[5:].strip())
            for line in response.text.splitlines()
            if line.startswith("data:")
        ]
        types = [event.get("type") for event in events]
        assert "RUN_STARTED" in types, types
        assert "RUN_FINISHED" in types, types


def test_text_and_surface_same_run(tmp_path):
    with _servers("text_and_ui", str(tmp_path)) as base:
        events = _events(base, _body("thr_text_surface"))
        text = "".join(e.get("delta", "") for e in events if e.get("type") == "TEXT_MESSAGE_CONTENT")
        assert text.strip(), text
        surfaces = [e for e in _activities(events) if e.get("activityType") == "a2ui-surface"]
        assert surfaces, [e.get("type") for e in events]
        operations = (surfaces[0].get("content") or {}).get("a2ui_operations")
        assert isinstance(operations, list) and operations, operations
        assert not any(e.get("type") == "RUN_ERROR" for e in events), events
        assert events[-1].get("type") == "RUN_FINISHED"


def test_hermes_error_code(tmp_path):
    with _servers("text_and_ui", str(tmp_path), hermes_key="wrong") as base:
        events = _events(base, _body("thr_hermes_error"))
        errors = [e for e in events if e.get("type") == "RUN_ERROR"]
        assert errors, [e.get("type") for e in events]
        assert errors[-1].get("code") == "hermes_401", errors
        assert not any(e.get("type") == "RUN_FINISHED" for e in events), [e.get("type") for e in events]
