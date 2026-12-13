"""Мок Hermes API для тестов без модели.

POST /v1/chat/completions — OpenAI-совместимый SSE: текстовые дельты с одним
A2UI-блоком внутри <a2ui-json>. Нужен, чтобы гонять e2e адаптера без вызовов LLM.

Запуск: uvicorn mock_hermes:app --port 8643
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

HERE = Path(__file__).parent
EXAMPLE = HERE / "tests" / "fixtures" / "stats-card.messages.json"

app = FastAPI(title="mock Hermes API")

_calls = 0

TEXT_HEAD = "Вот сводка по полю:\n"
TEXT_TAIL = "\nКарточку можно обновить по клику."
BAD_BLOCK = "<a2ui-json>\n[{\"version\":\"1.0\",\"createSurface\":{\"surfaceId\":\"main\",\"catalogId\":\"x\",\"components\":[{\"id\":\"root\",\"component\":\"Card\",\"child\":\"nope\"}]}}]\n</a2ui-json>"


def _block() -> str:
    messages = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    return "<a2ui-json>\n" + json.dumps(messages, ensure_ascii=False) + "\n</a2ui-json>"


def _chunks(text: str, size: int = 24) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Any:
    global _calls
    _calls += 1
    body = await request.json()
    expected = os.environ.get("MOCK_API_KEY", "").strip()
    if expected:
        header = request.headers.get("authorization", "")
        if header.split()[-1] != expected:
            return JSONResponse({"error": {"message": "bad key"}}, status_code=401)
    if not body.get("messages"):
        return JSONResponse({"error": {"message": "messages required"}}, status_code=400)

    mode = os.environ.get("MOCK_MODE", "text_and_ui")
    response_text = ""
    if mode == "text_and_ui":
        response_text = TEXT_HEAD + _block() + TEXT_TAIL
    elif mode == "text_only":
        response_text = TEXT_HEAD + TEXT_TAIL
    elif mode == "bad_json":
        response_text = "Держи:\n<a2ui-json>\n{\"createSurface\": {\"surfaceId\": }}\n</a2ui-json>"
    elif mode == "invalid_once":
        # Первый ответ — битый блок (ссылка на несуществующий компонент), второй — валидный.
        response_text = TEXT_HEAD + (BAD_BLOCK if _calls == 1 else _block()) + TEXT_TAIL
    elif mode == "update_only":
        # Хорошая модель: поверхность уже показана, отвечаем обновлением данных.
        response_text = TEXT_HEAD + "<a2ui-json>\n" + json.dumps([
            {"version": "1.0", "updateDataModel": {"surfaceId": "gallery-stats-card", "path": "/title", "value": "Обновлено"}}
        ], ensure_ascii=False) + "\n</a2ui-json>" + TEXT_TAIL
    elif mode == "approval":
        response_text = "Надо подтверждение."
    elif mode == "echo_user":
        # Режим для проверки, что адаптер донёс действие пользователя до модели.
        users = [
            m.get("content") if isinstance(m.get("content"), str) else json.dumps(m.get("content"), ensure_ascii=False)
            for m in body.get("messages", [])
            if m.get("role") == "user"
        ]
        response_text = "\n".join(users)

    async def stream() -> AsyncIterator[str]:
        if mode == "approval":
            yield "data: " + json.dumps({"type": "approval_required"}) + "\n\n"
            return
        for piece in _chunks(response_text):
            chunk = {
                "id": "chatcmpl-mock",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": body.get("model") or "mock",
                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
            }
            yield "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")
