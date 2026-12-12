"""AG-UI + A2UI адаптер для Hermes Agent.

POST /awp  (alias: /ag-ui)  — RunAgentInput -> SSE с событиями AG-UI.
Между Hermes (:8642, OpenAI-совместимый) и рендерером A2UI.

Порядок событий в потоке (по спецификации AG-UI):
  RUN_STARTED -> TEXT_MESSAGE_START/CONTENT/END, TOOL_CALL_START/ARGS/END,
  CUSTOM(name="a2ui") на каждое A2UI-сообщение -> RUN_FINISHED | RUN_ERROR
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from typing import Any, AsyncIterator

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from ag_ui.core import (
    CustomEvent,
    EventType,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder
from a2ui.agent import A2uiPart, ErrorPart, TextPart

from agui_a2ui_bridge import (
    BridgeError,
    ThreadRegistry,
    build_hermes_messages,
    read_capabilities,
)
from hermes_client import HermesError, delta_of, stream_chat

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("a2ui.server")

A2UI_TOKEN = os.environ.get("A2UI_TOKEN", "").strip()
A2UI_MODEL = os.environ.get("A2UI_MODEL", "").strip() or None

app = FastAPI(title="AG-UI + A2UI adapter for Hermes Agent", version="0.1.0")
REGISTRY = ThreadRegistry()
ENCODER = EventEncoder()


def _check_token(authorization: str | None) -> None:
    if not A2UI_TOKEN:
        return
    if not authorization or authorization.split()[-1] != A2UI_TOKEN:
        raise HTTPException(status_code=401, detail="invalid token")


def _sse(event: Any) -> str:
    return ENCODER.encode(event)


async def _run(raw: dict[str, Any]) -> AsyncIterator[str]:
    """Один run: входной RunAgentInput -> поток SSE-строк."""
    try:
        run_input = RunAgentInput.model_validate(raw)
    except ValidationError as exc:
        log.warning("битый RunAgentInput: %s", exc.errors()[:2])
        yield _sse(RunErrorEvent(message=f"RunAgentInput не прошёл валидацию: {exc.errors()[:2]}", code="invalid_request"))
        return

    thread_id, run_id = run_input.thread_id, run_input.run_id
    yield _sse(RunStartedEvent(thread_id=thread_id, run_id=run_id))

    forwarded = raw.get("forwardedProps")
    try:
        capabilities = read_capabilities(forwarded)
        processor, entry = REGISTRY.processor(thread_id, capabilities)
        messages = build_hermes_messages(processor, run_input.messages, forwarded)
    except BridgeError as exc:
        log.warning("thread %s: %s", thread_id, exc)
        yield _sse(RunErrorEvent(message=str(exc), code=exc.code))
        return
    except Exception as exc:  # каталог не сошёлся и т.п. — не роняем сервер
        log.exception("thread %s: не собрал процессор", thread_id)
        yield _sse(RunErrorEvent(message=f"Каталог рендерера не принят: {exc}", code="catalog_error"))
        return

    message_id = f"msg_{uuid.uuid4().hex[:12]}"
    text_open = False
    tools: dict[int, dict[str, str]] = {}

    def close_text() -> list[str]:
        nonlocal text_open
        if not text_open:
            return []
        text_open = False
        return [_sse(TextMessageEndEvent(message_id=message_id))]

    def handle_part(part: Any) -> list[str]:
        nonlocal text_open
        if isinstance(part, TextPart):
            if not part.text:
                return []
            events = []
            if not text_open:
                text_open = True
                events.append(_sse(TextMessageStartEvent(message_id=message_id)))
            events.append(_sse(TextMessageContentEvent(message_id=message_id, delta=part.text)))
            return events
        if isinstance(part, A2uiPart):
            events = close_text()
            for message in part.a2ui:
                payload = message.model_dump(by_alias=True, exclude_none=True)
                events.append(_sse(CustomEvent(name="a2ui", value=payload)))
            return events
        if isinstance(part, ErrorPart):
            # Битый блок модели: пишем в лог, поток не рвём (требование ТЗ).
            log.warning("thread %s: A2UI-блок отклонён: %s", thread_id, part.error)
            return [_sse(CustomEvent(name="a2ui_error", value={"message": str(part.error)}))]
        return []

    try:
        async with entry.lock:
            stream = processor.open_stream(
                wrapped=True, state=entry.state, after_rejected_block="continue"
            )
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

            async def pump() -> None:
                try:
                    async for event_name, payload in stream_chat(messages, model=A2UI_MODEL):
                        await queue.put((event_name, payload))
                except Exception as exc:  # noqa: BLE001 — ошибку отдаём в основной цикл
                    await queue.put(("__error__", exc))
                finally:
                    await queue.put(("__done__", None))

            pump_task = asyncio.create_task(pump())
            while True:
                try:
                    event_name, chunk = await asyncio.wait_for(queue.get(), timeout=8.0)
                except asyncio.TimeoutError:
                    # Агент молчит (думает или работает инструментом) — держим SSE
                    # живым, иначе прокси и туннель рвут соединение по тишине.
                    yield ": ping\n\n"
                    continue
                if event_name == "__done__":
                    break
                if event_name == "__error__":
                    raise chunk
                if event_name == "hermes.tool.progress":
                    yield _sse(CustomEvent(name="tool_progress", value=chunk))
                    continue
                if event_name.startswith("hermes.status"):
                    yield _sse(CustomEvent(name="status", value=chunk))
                    continue
                delta = delta_of(chunk)
                if not delta:
                    if chunk.get("type") in ("approval_required", "approval.requested") or "approval" in chunk:
                        yield _sse(RunErrorEvent(
                            message="Hermes просит подтверждение инструмента (approval) — в MVP диалога approve нет.",
                            code="approval_required",
                        ))
                        return
                    continue
                for call in delta.get("tool_calls") or []:
                    index = call.get("index", 0)
                    function = call.get("function") or {}
                    known = tools.get(index)
                    if known is None and (function.get("name") or call.get("id")):
                        for event in close_text():
                            yield event
                        call_id = call.get("id") or f"call_{index}_{uuid.uuid4().hex[:8]}"
                        tools[index] = {"id": call_id, "name": function.get("name") or "tool"}
                        yield _sse(ToolCallStartEvent(
                            tool_call_id=call_id,
                            tool_call_name=tools[index]["name"],
                            parent_message_id=message_id,
                        ))
                        if function.get("arguments"):
                            yield _sse(ToolCallArgsEvent(tool_call_id=call_id, delta=function["arguments"]))
                    elif known is not None and function.get("arguments"):
                        yield _sse(ToolCallArgsEvent(tool_call_id=known["id"], delta=function["arguments"]))
                content = delta.get("content")
                if content:
                    for part in stream.feed(content):
                        for event in handle_part(part):
                            yield event
            for part in stream.close():
                for event in handle_part(part):
                    yield event
            pump_task.cancel()
    except HermesError as exc:
        log.error("thread %s: Hermes API %s: %s", thread_id, exc.status, exc.body[:300])
        for event in close_text():
            yield event
        yield _sse(RunErrorEvent(message=str(exc), code=f"hermes_{exc.status}"))
        return
    except Exception as exc:  # noqa: BLE001 — сервер не должен падать от одного run
        log.exception("thread %s: run упал", thread_id)
        for event in close_text():
            yield event
        yield _sse(RunErrorEvent(message=str(exc), code="run_failed"))
        return

    for event in close_text():
        yield event
    for call in tools.values():
        yield _sse(ToolCallEndEvent(tool_call_id=call["id"]))
    yield _sse(RunFinishedEvent(thread_id=thread_id, run_id=run_id))


async def _endpoint(request: Request, authorization: str | None) -> StreamingResponse:
    _check_token(authorization)
    try:
        body = await request.json()
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"тело не JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="тело должно быть объектом RunAgentInput")
    return StreamingResponse(
        _run(body),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/awp")
async def awp(request: Request, authorization: str | None = Header(default=None)) -> StreamingResponse:
    return await _endpoint(request, authorization)


@app.post("/ag-ui")
async def ag_ui(request: Request, authorization: str | None = Header(default=None)) -> StreamingResponse:
    return await _endpoint(request, authorization)


@app.get("/health")
async def health() -> dict[str, Any]:
    from agui_a2ui_bridge import CATALOG_ID, FORMAT

    return {
        "ok": True,
        "catalog_id": CATALOG_ID,
        "format": FORMAT,
        "model": A2UI_MODEL or "hermes-default",
        "auth": bool(A2UI_TOKEN),
    }


def main() -> None:  # pragma: no cover - точка входа для python main.py
    import uvicorn

    uvicorn.run(
        "main:app",
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8090")),
        log_level=os.environ.get("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":  # pragma: no cover
    main()
