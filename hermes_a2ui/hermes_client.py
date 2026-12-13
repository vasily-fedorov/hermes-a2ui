"""Стриминг-клиент к OpenAI-совместимому API Hermes Agent.

Эндпоинт: POST {HERMES_API_URL}/v1/chat/completions, "stream": true,
Authorization: Bearer $HERMES_API_KEY (в Hermes это API_SERVER_KEY).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, AsyncIterator

import httpx

DEFAULT_URL = os.environ.get("HERMES_API_URL", "http://127.0.0.1:8642")

# Ключ берём из окружения; если адаптер запущен на той же машине, что и Hermes,
# можно прочитать его из ~/.hermes/.env (там он называется API_SERVER_KEY).
def _api_key() -> str:
    key = os.environ.get("HERMES_API_KEY", "").strip()
    if key:
        return key
    env_file = Path(os.environ.get("HERMES_ENV_FILE", str(Path.home() / ".hermes" / ".env")))
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("API_SERVER_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


class HermesError(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"Hermes API {status}: {body[:300]}")
        self.status = status
        self.body = body


def _headers(session_id: str | None = None, api_key: str | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    key = api_key if api_key is not None else _api_key()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if session_id:
        # Hermes продолжает свою сессию: история берётся из его state.db,
        # а не из тела запроса (api_server_openai_routes.py:899).
        headers["X-Hermes-Session-Id"] = session_id
    return headers


async def stream_chat(
    messages: list[dict[str, str]],
    *,
    model: str | None = None,
    session_id: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Отдаёт (event, payload): event = "" для обычного чанка chat.completions.

    `base_url`/`api_key` — для мультиагентного режима: у каждого агента свой
    адрес и свой ключ. Без них берётся глобальная настройка из окружения.

    Hermes кроме чанков шлёт именованные события (hermes.tool.progress,
    hermes.status) — без их разбора клиент видит мёртвый экран, пока агент
    работает инструментом.
    """
    url = (base_url or DEFAULT_URL).rstrip("/") + "/v1/chat/completions"
    payload: dict[str, Any] = {"messages": messages, "stream": True}
    if model:
        payload["model"] = model
    headers = _headers(session_id, api_key)

    timeout = httpx.Timeout(None, connect=15.0, read=None)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", url, json=payload, headers=headers) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", "replace")
                raise HermesError(response.status_code, body)
            event_name = ""
            async for line in response.aiter_lines():
                if not line:
                    event_name = ""
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                if not data:
                    continue
                try:
                    parsed = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    yield event_name, parsed
                event_name = ""


def delta_of(chunk: dict[str, Any]) -> dict[str, Any]:
    """Достаёт delta из чанка chat.completions, не падая на нестандартных."""
    choices = chunk.get("choices") or []
    if not choices:
        return {}
    delta = choices[0].get("delta") or {}
    return delta if isinstance(delta, dict) else {}
