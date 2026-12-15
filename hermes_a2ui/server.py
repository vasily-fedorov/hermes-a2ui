"""AG-UI + A2UI адаптер для Hermes Agent.

POST /awp  (alias: /ag-ui)  — RunAgentInput -> SSE с событиями AG-UI.
Между Hermes (:8642, OpenAI-совместимый) и рендерером A2UI.

Порядок событий в потоке (по спецификации AG-UI):
  RUN_STARTED -> TEXT_MESSAGE_START/CONTENT/END, TOOL_CALL_START/ARGS/END,
  ACTIVITY_SNAPSHOT(activityType="a2ui-surface") на поверхность -> RUN_FINISHED | RUN_ERROR

Поверхности A2UI едут в ACTIVITY_SNAPSHOT: content.a2ui_operations — массив
операций createSurface / updateComponents / updateDataModel / deleteSurface,
messageId = a2ui-surface-<surfaceId>, replace = true. Это конвенция референсной
реализации @ag-ui/a2ui-middleware (AG-UI-привязка A2UI). Прогресс инструментов и
статусы Hermes идут такими же activity с activityType hermes-progress /
hermes-status. CUSTOM не отправляется вообще: ошибки — RUN_ERROR.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from ag_ui.core import (
    ActivitySnapshotEvent,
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
from a2ui.utils import RendererState

from .bridge import (
    CATALOG_ID,
    A2uiBlockFilter,
    BridgeError,
    ThreadRegistry,
    build_hermes_messages,
    build_plain_messages,
    canonicalize_surface_ops,
    group_operations,
    read_capabilities,
    restore_surface_ops,
)
from .hermes_client import HermesError, delta_of, stream_chat
from .store import ThreadStore
from .agents import AgentConfig, agent_for_token, load_agents
from . import metrics as METRICS

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("a2ui.server")

A2UI_TOKEN = os.environ.get("A2UI_TOKEN", "").strip()
A2UI_MODEL = os.environ.get("A2UI_MODEL", "").strip() or None
RETRY_ON_INVALID = os.environ.get("A2UI_RETRY", "1").strip() != "0"
# Продолжать сессию Hermes по X-Hermes-Session-Id (история живёт в state.db Hermes).
USE_HERMES_SESSION = os.environ.get("A2UI_HERMES_SESSION", "1").strip() != "0"
SESSION_PREFIX = os.environ.get("A2UI_SESSION_PREFIX", "a2ui-")
# По какому ключу считать поток: "token" — один токен = одна сессия (клиент не плодит
# новые при перезагрузке), "client" — как прислал клиент в threadId.
THREAD_KEY_MODE = os.environ.get("A2UI_THREAD_KEY", "token").strip().lower()

app = FastAPI(title="AG-UI + A2UI adapter for Hermes Agent", version="0.3.0")
# Расширение-рендерер обращается к серверу напрямую из браузера (Origin:
# chrome-extension://...), поэтому CORS нужен. Без credentials — токен идёт
# заголовком Authorization, куки не используются.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)
ENCODER = EventEncoder()

# --- мультиагентный режим -------------------------------------------------------
# Список агентов: файл A2UI_AGENTS_FILE (YAML/JSON) или один агент из окружения.
# Токен клиента однозначно определяет агента; у каждого свой реестр поверхностей
# и своё хранилище, поэтому потоки разных агентов не пересекаются.


@dataclass
class AgentRuntime:
    config: AgentConfig
    registry: ThreadRegistry
    store: ThreadStore
    lock: threading.Lock = field(default_factory=threading.Lock)


AGENTS: dict[str, AgentConfig] = load_agents(os.environ.get("A2UI_AGENTS_FILE") or None)
_BASE_STATE_DIR = Path(os.environ.get("A2UI_STATE_DIR", str(Path(__file__).parent / "state" / "threads")))
_RUNTIMES: dict[str, AgentRuntime] = {}
_RUNTIMES_LOCK = threading.Lock()


def runtime_for(agent: AgentConfig) -> AgentRuntime:
    """Реестр и хранилище конкретного агента (создаётся при первом обращении)."""
    with _RUNTIMES_LOCK:
        runtime = _RUNTIMES.get(agent.id)
        if runtime is None:
            store = ThreadStore(_BASE_STATE_DIR / agent.safe_id)
            runtime = AgentRuntime(
                config=agent,
                registry=ThreadRegistry(),
                store=store,
            )
            _RUNTIMES[agent.id] = runtime
            log.info("агент %s: %s, состояние %s", agent.id, agent.url, store.dir)
        return runtime


def _extract_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.split()
    return parts[-1] if parts else None


def _sse(event: Any) -> str:
    return ENCODER.encode(event)


def activity_event(activity_type: str, content: dict[str, Any]) -> str:
    """Служебная activity (прогресс инструмента, статус Hermes).

    Штатное место в AG-UI для структурированного прогресса: `ACTIVITY_SNAPSHOT`
    с собственным `activityType`, без CUSTOM.
    """
    return _sse(
        ActivitySnapshotEvent(
            message_id=activity_type,
            activity_type=activity_type,
            content=content,
            replace=True,
        )
    )


def common_prefix_length(left: str, right: str) -> int:
    """Длина общего префикса: сколько символов повторной попытки уже показано."""
    limit = min(len(left), len(right))
    index = 0
    while index < limit and left[index] == right[index]:
        index += 1
    return index


def surface_activity_event(surface_id: str, operations: list[dict[str, Any]]) -> str:
    """A2UI-операции одной поверхности -> одно ACTIVITY_SNAPSHOT-событие."""
    return _sse(
        ActivitySnapshotEvent(
            message_id=f"a2ui-surface-{surface_id}",
            activity_type="a2ui-surface",
            content={"a2ui_operations": operations},
            replace=True,
        )
    )


def snapshot_events(payloads: list[dict[str, Any]]) -> list[str]:
    """A2UI-операции -> ACTIVITY_SNAPSHOT, по одной на поверхность.

    `messageId` стабилен для поверхности, `replace: true` — каждое событие
    заменяет предыдущее содержимое этой activity целиком.
    """
    return [
        surface_activity_event(surface_id, operations)
        for surface_id, operations in group_operations(payloads)
    ]


def resolve_thread(thread_id: str, token: str | None) -> str:
    """Ключ потока: по токену (один токен = одна сессия) или как дал клиент."""
    if THREAD_KEY_MODE == "token" and token:
        return "tok-" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return thread_id or "anon"


async def _attempt(
    processor: Any,
    entry: Any,
    thread_id: str,
    messages: list[dict[str, str]],
    message_id: str,
    outcome: dict[str, Any],
    *,
    emit_a2ui: bool = True,
    buffer_text: bool = False,
    already_sent: str = "",
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
) -> AsyncIterator[str]:
    """Одна попытка: поток Hermes -> события AG-UI; итог складывает в outcome.

    `emit_a2ui=False` — режим без поверхностей: блоки A2UI из текста вырезаются
    (в текст они попадать не должны), активности не отправляются.
    `buffer_text=True` — текст повторной попытки копится и отдаётся в конце без
    уже показанного префикса, иначе ответ дублируется.
    """
    text_open = False
    tools: dict[int, dict[str, str]] = {}
    pending: list[str] = []
    emitted_chars = 0
    state = (
        RendererState(processor.active_catalogs, assume_unknown_surfaces=True)
        if entry is not None
        else None
    )
    text_filter = A2uiBlockFilter() if entry is None else None

    def close_text() -> list[str]:
        nonlocal text_open
        if not text_open:
            return []
        text_open = False
        return [_sse(TextMessageEndEvent(message_id=message_id))]

    def text_events(text: str) -> list[str]:
        nonlocal text_open, emitted_chars
        if not text:
            return []
        emitted_chars += len(text)
        events = []
        if not text_open:
            text_open = True
            events.append(_sse(TextMessageStartEvent(message_id=message_id)))
        events.append(_sse(TextMessageContentEvent(message_id=message_id, delta=text)))
        return events

    def handle_part(part: Any) -> list[str]:
        if isinstance(part, TextPart):
            if buffer_text:
                pending.append(part.text)
                return []
            return text_events(part.text)
        if isinstance(part, A2uiPart):
            if not emit_a2ui:
                # Клиент не предлагал A2UI: разметку выбрасываем, текст не засоряем.
                outcome["dropped"] = outcome.get("dropped", 0) + 1
                return close_text()
            events = close_text()
            payloads = [message.model_dump(by_alias=True, exclude_none=True) for message in part.a2ui]
            outcome["a2ui"] += len(payloads)
            if payloads and outcome.get("first_surface_at") is None:
                outcome["first_surface_at"] = time.monotonic()
            outcome.setdefault("payloads", []).extend(payloads)
            return events
        if isinstance(part, ErrorPart):
            # Битый блок модели: в лог и в метрики. Клиенту показываем только если
            # автоповтор не помог — иначе он видел бы ошибку перед удачным ответом.
            log.warning("thread %s: A2UI-блок отклонён: %s", thread_id, part.error)
            outcome["rejected"] += 1
            outcome["error"] = str(part.error)
            METRICS.inc("a2ui_rejected_total")
            return []
        return []

    stream = (
        processor.open_stream(
            wrapped=True,
            state=state,
            after_rejected_block="continue",
        )
        if entry is not None
        else None
    )
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    async def pump() -> None:
        try:
            session = None
            if USE_HERMES_SESSION:
                safe = "".join(ch if ch.isalnum() or ch in "_.:-" else "_" for ch in thread_id)[:80]
                session = f"{SESSION_PREFIX}{safe}"
            async for event_name, payload in stream_chat(
                messages,
                model=model,
                session_id=session,
                base_url=base_url,
                api_key=api_key,
            ):
                await queue.put((event_name, payload))
        except Exception as exc:  # noqa: BLE001 — ошибку отдаём в основной цикл
            await queue.put(("__error__", exc))
        finally:
            await queue.put(("__done__", None))

    pump_task = asyncio.create_task(pump())
    try:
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
                yield activity_event(
                    "hermes-progress",
                    {
                        "tool": chunk.get("tool") or chunk.get("name") or "",
                        "label": chunk.get("label") or chunk.get("text") or "",
                        "status": chunk.get("status") or "",
                    },
                )
                continue
            if event_name.startswith("hermes.status"):
                yield activity_event(
                    "hermes-status", {"text": chunk.get("text") or chunk.get("message") or ""}
                )
                continue
            delta = delta_of(chunk)
            outcome["chunks"] = outcome.get("chunks", 0) + 1
            if not delta:
                if chunk.get("type") in ("approval_required", "approval.requested") or "approval" in chunk:
                    outcome["approval"] = True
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
                outcome["text"] += content
                if stream is None:
                    for event in text_events(text_filter.feed(content)):
                        yield event
                else:
                    assert stream is not None
                    for part in stream.feed(content):
                        for event in handle_part(part):
                            yield event
        if stream is not None:
            for part in stream.close():
                for event in handle_part(part):
                    yield event
        elif text_filter is not None:
            for event in text_events(text_filter.flush()):
                yield event
            if text_filter.saw_block:
                outcome["dropped"] = outcome.get("dropped", 0) + 1
        outcome["emitted"] = emitted_chars
        if buffer_text and pending:
            joined = "".join(pending)
            rest = joined[common_prefix_length(joined, already_sent) :]
            outcome["extra"] = rest
            for event in text_events(rest):
                yield event
    finally:
        pump_task.cancel()
        for event in close_text():
            yield event
        for call in tools.values():
            yield _sse(ToolCallEndEvent(tool_call_id=call["id"]))


def _parse_surface_ops(processor: Any, surface_ops: dict[str, list[dict[str, Any]]]) -> Any:
    """Применяет канонические операции к свежему RendererState через SDK."""
    fresh = processor.create_state()
    flat_ops = [
        operation
        for surface_id in surface_ops
        for operation in surface_ops[surface_id]
    ]
    if not flat_ops:
        return fresh
    block = "<a2ui-json>\n" + json.dumps(flat_ops, ensure_ascii=False) + "\n</a2ui-json>"
    try:
        processor.parse_response(block, True, state=fresh)
    except Exception as exc:  # noqa: BLE001 — сохранённое могло устареть
        log.info("сохранённые A2UI-операции пропущены: %s", exc)
        return processor.create_state()
    return fresh


def _replay_events(
    processor: Any,
    entry: Any,
    thread_id: str,
    store: ThreadStore,
) -> tuple[dict[str, list[dict[str, Any]]], Any]:
    """Восстанавливает канонические поверхности из хранилища.

    Возвращает `(restored_surfaces, fresh_state)`. Канонические операции
    применяются к свежему состоянию через SDK-парсер, чтобы модель видела те же
    поверхности; клиенту они уходят в единой activity уже в конце run.
    """
    payloads = store.load_payloads(thread_id)
    restored = restore_surface_ops(payloads)
    if not restored:
        if entry is not None and entry.surface_ops:
            restored = {sid: list(ops) for sid, ops in entry.surface_ops.items()}
        if not restored:
            return {}, None
    fresh = _parse_surface_ops(processor, restored)
    METRICS.inc("a2ui_replay_total")
    log.info("thread %s: восстановлено поверхностей: %s", thread_id, len(restored))
    return restored, fresh


async def _run(
    raw: dict[str, Any],
    run_input: RunAgentInput,
    token: str | None = None,
    agent: AgentConfig | None = None,
) -> AsyncIterator[str]:
    """Один run: входной RunAgentInput -> поток SSE-строк."""
    started = time.monotonic()
    if agent is None:
        agent = AGENTS.get("default") or next(iter(AGENTS.values()))
    runtime = runtime_for(agent)
    labels = {"agent": agent.id}
    run_id = run_input.run_id
    thread_id = resolve_thread(run_input.thread_id, token)
    yield _sse(RunStartedEvent(thread_id=thread_id, run_id=run_id))
    METRICS.inc("a2ui_runs_total", labels=labels)

    forwarded = raw.get("forwardedProps")
    replay_requested = bool(isinstance(forwarded, dict) and forwarded.get("a2uiReplay"))
    processor = entry = None
    created = False
    try:
        capabilities = read_capabilities(forwarded)
        if capabilities is None:
            # Клиент не предложил каталог: по спецификации A2UI это не ошибка,
            # отвечаем обычным текстом без поверхностей. Процессор нужен только
            # чтобы вырезать A2UI-разметку из текста, если модель её всё же вставит.
            messages = build_plain_messages(run_input.messages, forwarded)
            processor = None
            entry = None
        else:
            processor, entry, created = runtime.registry.processor(thread_id, capabilities)
            messages = build_hermes_messages(processor, run_input.messages, forwarded)
    except BridgeError as exc:
        log.warning("thread %s: %s", thread_id, exc)
        METRICS.inc("a2ui_run_errors_total")
        yield _sse(RunErrorEvent(message=str(exc), code=exc.code))
        return
    except Exception as exc:  # каталог не сошёлся и т.п. — не роняем сервер
        log.exception("thread %s: не собрал процессор", thread_id)
        METRICS.inc("a2ui_run_errors_total")
        yield _sse(RunErrorEvent(message=f"Каталог рендерера не принят: {exc}", code="catalog_error"))
        return

    base_messages = list(messages)
    attempts = 2 if RETRY_ON_INVALID else 1
    last_error: str | None = None
    last_text = ""
    all_payloads: list[dict[str, Any]] = []
    first_surface_at: float | None = None
    replay_ops: dict[str, list[dict[str, Any]]] = {}
    run_ops: dict[str, list[dict[str, Any]]] = {}
    replay_pending = False
    activities_emitted = False

    def collect_activity_events() -> list[str]:
        nonlocal replay_pending, activities_emitted
        if activities_emitted:
            return []
        activities_emitted = True
        if entry is None:
            return []
        affected: list[str] = []
        if replay_pending:
            affected.extend(replay_ops.keys())
        for surface_id in run_ops:
            if surface_id not in affected:
                affected.append(surface_id)
        events: list[str] = []
        for surface_id in affected:
            existing = entry.surface_ops.get(surface_id)
            new_ops = run_ops.get(surface_id, [])
            if not existing and not new_ops:
                continue
            activity_ops, updated = canonicalize_surface_ops(surface_id, new_ops, existing)
            if updated is None:
                entry.surface_ops.pop(surface_id, None)
            else:
                entry.surface_ops[surface_id] = updated
            if activity_ops:
                events.append(surface_activity_event(surface_id, activity_ops))
        entry.surfaces = set(entry.surface_ops)
        replay_pending = False
        return events

    def stored_payloads() -> list[dict[str, Any]]:
        if entry is not None:
            return [operation for ops in entry.surface_ops.values() for operation in ops]
        return all_payloads

    try:
        async with (entry.lock if entry is not None else contextlib.nullcontext()):
            if entry is not None and (created or replay_requested):
                replay_ops, fresh_state = _replay_events(processor, entry, thread_id, runtime.store)
                if replay_ops:
                    entry.surface_ops = {sid: list(ops) for sid, ops in replay_ops.items()}
                    entry.surfaces = set(entry.surface_ops)
                    replay_pending = True
                    if fresh_state is not None:
                        entry.state = fresh_state
            if entry is not None:
                # После восстановления список поверхностей изменился — собираем
                # сообщения заново, чтобы модель знала, что уже нарисовано.
                messages = build_hermes_messages(
                    processor, run_input.messages, forwarded, entry.surfaces
                )
            if entry is not None and not entry.surfaces:
                # У клиента ещё ничего не нарисовано: без этой подсказки модель присылает
                # обновление данных несуществующей поверхности, и уходит лишний повтор.
                messages.append(
                    {
                        "role": "system",
                        "content": "Сейчас у клиента нет ни одной поверхности: начни ответ с createSurface.",
                    }
                )
            sent_text = ""
            last_emitted = 0
            any_dropped = False
            for index in range(attempts):
                outcome: dict[str, Any] = {"a2ui": 0, "rejected": 0, "error": None, "text": "", "first_surface_at": None}
                message_id = f"msg_{uuid.uuid4().hex[:12]}"
                async for event in _attempt(
                    processor,
                    entry,
                    thread_id,
                    messages,
                    message_id,
                    outcome,
                    emit_a2ui=entry is not None,
                    buffer_text=index > 0,
                    already_sent=sent_text,
                    base_url=agent.url,
                    api_key=agent.resolved_key(),
                    model=agent.model or A2UI_MODEL,
                ):
                    yield event
                if index == 0:
                    sent_text = outcome["text"]
                else:
                    sent_text += outcome.get("extra") or ""
                last_emitted = outcome.get("emitted") or 0
                any_dropped = any_dropped or bool(outcome.get("dropped"))
                last_text = outcome["text"]
                log.info(
                    "thread %s: попытка %s — чанков %s, текста %s симв., a2ui=%s",
                    thread_id,
                    index + 1,
                    outcome.get("chunks", 0),
                    len(outcome["text"]),
                    outcome["a2ui"],
                )
                attempt_payloads = outcome.get("payloads") or []
                all_payloads.extend(attempt_payloads)
                for surface_id, operations in group_operations(attempt_payloads):
                    run_ops.setdefault(surface_id, []).extend(operations)
                if outcome.get("first_surface_at") and first_surface_at is None:
                    first_surface_at = outcome["first_surface_at"]
                if outcome.get("approval"):
                    for event in collect_activity_events():
                        yield event
                    METRICS.inc("a2ui_run_errors_total")
                    yield _sse(RunErrorEvent(
                        message="Hermes просит подтверждение инструмента (approval) — диалога approve нет.",
                        code="approval_required",
                    ))
                    return
                last_error = outcome.get("error")
                wants_plain_retry = (
                    entry is None
                    and outcome.get("dropped")
                    and not outcome.get("emitted")
                    and index < attempts - 1
                )
                if (
                    outcome["a2ui"]
                    or (not outcome["rejected"] and not wants_plain_retry)
                    or index == attempts - 1
                ):
                    if outcome["rejected"] and not outcome["a2ui"]:
                        # Блок так и не прошёл схему: по R5 это ошибка run, а не
                        # прикладное событие — клиент получает RUN_ERROR.
                        for event in collect_activity_events():
                            yield event
                        METRICS.inc("a2ui_run_errors_total")
                        yield _sse(
                            RunErrorEvent(
                                message=f"A2UI-блок не прошёл валидацию: {last_error}",
                                code="a2ui_invalid_block",
                            )
                        )
                        return
                    break
                # Валидного интерфейса нет, блок отклонён — одна попытка починить.
                METRICS.inc("a2ui_retries_total")
                log.info("thread %s: автоповтор после отклонения: %s", thread_id, last_error)
                if entry is None:
                    # Клиенту интерфейс не нужен: просим модель ответить текстом.
                    messages = base_messages + [
                        {
                            "role": "user",
                            "content": (
                                "Ответь обычным текстом: без A2UI-блоков, тегов и JSON. "
                                "Если нужен интерфейс — опиши его словами."
                            ),
                        }
                    ]
                    continue
                messages = base_messages + [
                    {"role": "assistant", "content": last_text[-6000:]},
                    {
                        "role": "user",
                        "content": (
                            f"Предыдущий блок отклонён валидатором: {last_error}. "
                            "Собери интерфейс заново: JSON полный и валидный, все ссылки children "
                            "указывают на существующие id, компоненты только из каталога. "
                            "Выведи только исправленный блок."
                        ),
                    },
                ]
            if entry is None and any_dropped and not last_emitted:
                # Модель так и ответила одним интерфейсом: не оставляем пустой ответ.
                note = (
                    "Модель ответила только интерфейсом A2UI, а этот клиент его "
                    "не поддерживает. Переформулируйте вопрос текстом."
                )
                note_id = f"msg_{uuid.uuid4().hex[:12]}"
                for event in (
                    _sse(TextMessageStartEvent(message_id=note_id)),
                    _sse(TextMessageContentEvent(message_id=note_id, delta=note)),
                    _sse(TextMessageEndEvent(message_id=note_id)),
                ):
                    yield event
                last_text = last_text or note
            for event in collect_activity_events():
                yield event
            if entry is not None:
                entry.state = _parse_surface_ops(processor, entry.surface_ops)
    except HermesError as exc:
        for event in collect_activity_events():
            yield event
        log.error("thread %s: Hermes API %s: %s", thread_id, exc.status, exc.body[:300])
        METRICS.inc("a2ui_run_errors_total")
        yield _sse(RunErrorEvent(message=str(exc), code=f"hermes_{exc.status}"))
        return
    except Exception as exc:  # noqa: BLE001 — сервер не должен падать от одного run
        for event in collect_activity_events():
            yield event
        log.exception("thread %s: run упал", thread_id)
        METRICS.inc("a2ui_run_errors_total")
        yield _sse(RunErrorEvent(message=str(exc), code="run_failed"))
        return

    payloads_to_store = stored_payloads()
    if last_text or payloads_to_store:
        runtime.store.save(thread_id, payloads_to_store, last_text)
    if first_surface_at is not None:
        METRICS.observe("a2ui_first_surface_seconds", first_surface_at - started)
    METRICS.observe("a2ui_run_seconds", time.monotonic() - started)
    yield _sse(RunFinishedEvent(thread_id=thread_id, run_id=run_id))


async def _endpoint(
    request: Request,
    authorization: str | None,
    agent_id: str | None = None,
) -> Response:
    token = _extract_token(authorization)
    agent = agent_for_token(AGENTS, token)
    if agent is None:
        raise HTTPException(status_code=401, detail="invalid token")
    if agent_id and agent.id != agent_id:
        raise HTTPException(status_code=403, detail="токен не принадлежит этому агенту")
    content_type = request.headers.get("content-type", "")
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        return JSONResponse(
            status_code=415,
            content={"error": "Content-Type должен быть application/json"},
        )
    accept = request.headers.get("accept")
    if accept is not None:
        ranges = [part.split(";", 1)[0].strip().lower() for part in accept.split(",")]
        if "text/event-stream" not in ranges and "*/*" not in ranges:
            return JSONResponse(
                status_code=406,
                content={"error": "Accept должен допускать text/event-stream"},
            )
    try:
        body = json.loads(await request.body())
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": f"тело не JSON: {exc}"},
        )
    if not isinstance(body, dict):
        return JSONResponse(
            status_code=400,
            content={"error": "тело должно быть объектом RunAgentInput"},
        )
    try:
        run_input = RunAgentInput.model_validate(body)
    except ValidationError as exc:
        return JSONResponse(
            status_code=400,
            content={"error": f"RunAgentInput не прошёл валидацию: {exc.errors()[:2]}"},
        )
    return StreamingResponse(
        _run(body, run_input, token, agent),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-A2UI-Agent": agent.id,
        },
    )


@app.post("/awp")
async def awp(request: Request, authorization: str | None = Header(default=None)) -> StreamingResponse:
    return await _endpoint(request, authorization)


@app.post("/ag-ui")
async def ag_ui(request: Request, authorization: str | None = Header(default=None)) -> StreamingResponse:
    return await _endpoint(request, authorization)


@app.post("/a/{agent_id}/awp")
async def awp_agent(
    agent_id: str, request: Request, authorization: str | None = Header(default=None)
) -> StreamingResponse:
    return await _endpoint(request, authorization, agent_id)


@app.post("/a/{agent_id}/ag-ui")
async def ag_ui_agent(
    agent_id: str, request: Request, authorization: str | None = Header(default=None)
) -> StreamingResponse:
    return await _endpoint(request, authorization, agent_id)


@app.get("/agents")
async def agents_list() -> dict[str, Any]:
    # Без токенов и ключей: только идентификаторы и адреса.
    return {
        "agents": [
            {"id": agent.id, "url": agent.url, "auth": bool(agent.token), "model": agent.model or None}
            for agent in AGENTS.values()
        ]
    }


@app.get("/health")
async def health() -> dict[str, Any]:
    from .bridge import CATALOG_ID, FORMAT

    return {
        "ok": True,
        "catalog_id": CATALOG_ID,
        "format": FORMAT,
        "model": A2UI_MODEL or "hermes-default",
        "auth": any(agent.token for agent in AGENTS.values()),
        "retry": RETRY_ON_INVALID,
        "thread_key": THREAD_KEY_MODE,
        "hermes_session": USE_HERMES_SESSION,
        "agents": [agent.id for agent in AGENTS.values()],
    }


@app.get("/metrics")
async def metrics_endpoint() -> Response:
    return Response(content=METRICS.render(), media_type="text/plain; version=0.0.4")


# Собранный клиент отдаём тем же процессом: один сервер вместо связки vite+адаптер.
WEB_DIR = Path(os.environ.get("A2UI_WEB_DIR", str(Path(__file__).parent / "web" / "dist")))
if WEB_DIR.is_dir():
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")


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
