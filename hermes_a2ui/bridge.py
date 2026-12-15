"""Мост AG-UI -> A2UI -> Hermes.

Здесь всё, что не про транспорт:
  * разбор forwardedProps и возможностей рендерера (A2UI v1.0),
  * генерация системной инструкции по каталогу через a2ui-agent-sdk,
  * сборка messages для Hermes (system + история AG-UI + действие пользователя),
  * хранение RendererState по threadId.

Ни одного рукописного парсера A2UI: промпт, парсер и валидация берутся из SDK.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from a2ui.agent import (
    A2uiGenerator,
    A2uiRequestProcessor,
    CatalogConfig,
    read_renderer_capabilities,
)
from a2ui.inference_formats import DirectJsonFormatFactory, ExpressFormatFactory
from a2ui.utils import RendererState

log = logging.getLogger("a2ui.bridge")

CATALOG_PATH = Path(
    os.environ.get(
        "A2UI_CATALOG_PATH",
        str(Path(__file__).parent / "catalogs" / "basic_v1.json"),
    )
)
CATALOG_ID = os.environ.get(
    "A2UI_CATALOG_ID", "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
)
# json — блоки JSON в <a2ui-json> (по умолчанию, так проще отлаживать и так ждёт ТЗ);
# express — компактный DSL Google в <a2ui>, короче промпт и ответ модели.
FORMAT = os.environ.get("A2UI_FORMAT", "json").strip().lower()
_FORMAT_FACTORY = ExpressFormatFactory() if FORMAT == "express" else DirectJsonFormatFactory()

# Один генератор на процесс: каталог читается с диска один раз, дальше кеш SDK.
GENERATOR = A2uiGenerator(
    catalogs=[CatalogConfig.from_path(str(CATALOG_PATH), protocol_version="1.0")],
    accepts_inline_catalogs=True,
    inference_format_factory=_FORMAT_FACTORY,
)

BASE_INSTRUCTION = (
    "Ты — агент, который отвечает пользователю и, когда это уместно, строит "
    "интерфейс на A2UI.\n"
    "Правила:\n"
    "1. Интерфейс строй строго по схеме каталога, которая идёт ниже: формат блока, "
    "теги и порядок сообщений заданы там — не меняй их.\n"
    "2. Обычный текст для человека пиши вне блоков разметки.\n"
    "3. Не выдумывай компоненты, свойства и функции, которых нет в каталоге.\n"
    "4. Если интерфейс уже показан пользователю — обновляй существующий surfaceId, "
    "а не создавай новый.\n"
    "5. Данные для виджетов держи в data model, а не в тексте сообщения.\n"
    "6. Если просят показать данные, список, таблицу или форму — построй surface "
    "обязательно, текстом одним не отвечай.\n"
    "7. ЧАТОВОЕ ФОРМАТИРОВАНИЕ ЗДЕСЬ НЕ ПРИМЕНЯЕТСЯ: никаких <details>, <summary>, "
    "markdown-таблиц, заголовков, списков-карточек и эмодзи-меток. Любые правила "
    "оформления ответов для Telegram к этому каналу не относятся. Ответ — обычный "
    "текст, блок A2UI или оба.\n"
)


class BridgeError(Exception):
    """Ошибка входных данных: клиент прислал не то, что мы умеем."""

    def __init__(self, message: str, code: str = "invalid_request") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- capabilities


def _shape_capabilities(raw: Any) -> dict[str, Any]:
    """Приводит forwardedProps к виду, который ждёт SDK.

    v1.0: {"1.0": {"supportedCatalogIds": [...], "inlineCatalogs": [...]}}
    Голый вход v0.8/0.9: {"supportedCatalogIds": [...]} — оборачиваем в "1.0",
    потому что зарегистрированный каталог у нас v1.0.
    """
    if any(k in raw for k in ("supportedCatalogIds", "inlineCatalogs", "catalogs")):
        return {"1.0": raw}
    return raw


def read_capabilities(forwarded_props: Any) -> dict[str, Any] | None:
    """Capabilities клиента или None, если A2UI в этом ходе не предложен.

    Ключи принимаем оба: `a2uiRendererCapabilities` (канон v1.0) и устаревший
    `a2uiClientCapabilities`. Запись `"1.0"` обязательна — без неё каталог
    неизвестен. Отсутствие capabilities — не ошибка: по спецификации A2UI это
    значит «рендерер не предлагает A2UI в этом ходе», и ответ должен быть
    обычным текстом.
    """
    if not isinstance(forwarded_props, dict):
        return None
    raw = forwarded_props.get("a2uiRendererCapabilities") or forwarded_props.get(
        "a2uiClientCapabilities"
    )
    if not isinstance(raw, dict) or not raw:
        return None
    shaped = _shape_capabilities(raw)
    if not isinstance(shaped.get("1.0"), dict) or not shaped["1.0"]:
        log.info("capabilities без записи 1.0 — отвечаем текстом, без A2UI")
        return None
    try:
        caps = read_renderer_capabilities(
            {"a2uiRendererCapabilities": {"1.0": shaped["1.0"]}}, "1.0"
        )
    except Exception as exc:  # A2uiCatalogError / A2uiValidationError
        raise BridgeError(f"Каталог рендерера не разобран: {exc}", code="bad_capabilities") from exc
    if not caps:
        return None
    return caps


# ------------------------------------------------------------------ thread state


@dataclass
class _Thread:
    state: RendererState
    lock: asyncio.Lock
    surfaces: set[str] = field(default_factory=set)
    surface_ops: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


class ThreadRegistry:
    """RendererState по threadId: SDK ведёт в нём учёт surface.

    Живёт в памяти процесса: рестарт адаптера = рендерер должен прислать
    surface заново. Для MVP приемлемо, в README это записано.
    """

    MAX_THREADS = 500

    def __init__(self) -> None:
        self._threads: dict[str, _Thread] = {}
        self._guard = threading.Lock()

    def processor(
        self, thread_id: str, capabilities: dict[str, Any]
    ) -> tuple[A2uiRequestProcessor, "_Thread", bool]:
        """Возвращает (процессор, запись потока, создан_ли_сейчас)."""
        with self._guard:
            entry = self._threads.get(thread_id)
            if entry is None:
                if len(self._threads) >= self.MAX_THREADS:
                    self._threads.pop(next(iter(self._threads)), None)
                processor = GENERATOR.create_processor(capabilities)
                entry = _Thread(state=processor.create_state(), lock=asyncio.Lock())
                self._threads[thread_id] = entry
                return processor, entry, True
        try:
            processor = GENERATOR.create_processor(capabilities, state=entry.state)
        except Exception:
            # Каталог сменился — старая state не годится, начинаем заново.
            log.warning("thread %s: каталог сменился, state сброшен", thread_id)
            processor = GENERATOR.create_processor(capabilities)
            entry.state = processor.create_state()
            return processor, entry, True
        return processor, entry, False


# ---------------------------------------------------------------------- prompt


def build_system_prompt(processor: A2uiRequestProcessor) -> str:
    return f"{BASE_INSTRUCTION}\n{processor.prompt_snippet}"


# -------------------------------------------------------------------- messages


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                text = part.get("text") or part.get("content")
                if isinstance(text, str):
                    chunks.append(text)
        return "\n".join(chunks)
    return "" if content is None else str(content)


def action_to_text(forwarded_props: Any) -> str | None:
    """Действие пользователя в виджете -> отдельная user-реплика для модели.

    Канон (референсная реализация `@ag-ui/a2ui-middleware`):
    `a2uiAction.userAction = {name, surfaceId, sourceComponentId, timestamp, context}`.
    Плоские поля прямо в `a2uiAction` — legacy этого сервера, поддерживаем.
    """
    if not isinstance(forwarded_props, dict):
        return None
    raw_action = forwarded_props.get("a2uiAction")
    action: Any = None
    if isinstance(raw_action, dict) and raw_action:
        nested = raw_action.get("userAction")
        if isinstance(nested, dict) and nested:
            action = nested
        else:
            action = raw_action
            log.warning("действие в legacy-форме a2uiAction без userAction")
    if action is None:
        action = forwarded_props.get("userAction") or forwarded_props.get("action")
    if not isinstance(action, dict) or not action:
        return None
    name = action.get("name") or action.get("actionName") or "action"
    surface = action.get("surfaceId") or action.get("surface_id")
    source = action.get("sourceComponentId") or action.get("componentId")
    payload = action.get("payload") or action.get("context")
    return (
        "[Действие пользователя в интерфейсе]\n"
        f"действие: {name}\n"
        f"surfaceId: {surface or '-'}\n"
        f"компонент: {source or '-'}\n"
        f"payload: {payload if payload is not None else '-'}"
    )


def group_operations(
    payloads: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """A2UI-операции -> [(surfaceId, [операции...])] с сохранением порядка.

    Одна activity на поверхность: так требует конвенция AG-UI-привязки
    (`ACTIVITY_SNAPSHOT`, `activityType="a2ui-surface"`).
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for message in payloads:
        surface_id = None
        for key in ("createSurface", "updateComponents", "updateDataModel", "deleteSurface"):
            body = message.get(key)
            if isinstance(body, dict):
                surface_id = body.get("surfaceId")
                break
        key = surface_id or "default"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(message)
    return [(key, groups[key]) for key in order]


class A2uiBlockFilter:
    """Вырезает A2UI-разметку из текста, не разбирая её.

    Режим без поверхностей: клиент не отрисует интерфейс, поэтому блоки
    `<a2ui-json>…</a2ui-json>` и `<a2ui>…</a2ui>` выбрасываются целиком, а текст
    вокруг них идёт как есть. Поток режется на чанки, поэтому неполные теги
    придерживаем до следующего куска.
    """

    OPEN_TAGS = ("<a2ui-json>", "<a2ui>")

    def __init__(self) -> None:
        self._buffer = ""
        self._in_block = False
        self._close_tag = ""
        self.saw_block = False

    def feed(self, chunk: str) -> str:
        self._buffer += chunk
        out: list[str] = []
        while True:
            if self._in_block:
                index = self._buffer.find(self._close_tag)
                if index == -1:
                    keep = len(self._close_tag) - 1
                    self._buffer = self._buffer[-keep:] if keep else ""
                    return "".join(out)
                self._buffer = self._buffer[index + len(self._close_tag) :]
                self._in_block = False
                continue
            found = [(self._buffer.find(tag), tag) for tag in self.OPEN_TAGS]
            found = [(pos, tag) for pos, tag in found if pos != -1]
            if not found:
                keep = 0
                for tag in self.OPEN_TAGS:
                    for length in range(1, len(tag)):
                        if self._buffer.endswith(tag[:length]):
                            keep = max(keep, length)
                if keep:
                    out.append(self._buffer[:-keep])
                    self._buffer = self._buffer[-keep:]
                else:
                    out.append(self._buffer)
                    self._buffer = ""
                return "".join(out)
            position, tag = min(found)
            out.append(self._buffer[:position])
            self._buffer = self._buffer[position + len(tag) :]
            self._in_block = True
            self._close_tag = "</" + tag[1:]
            self.saw_block = True

    def flush(self) -> str:
        rest = "" if self._in_block else self._buffer
        self._buffer = ""
        self._in_block = False
        return rest


def build_plain_messages(agui_messages: list[Any], forwarded_props: Any) -> list[dict[str, str]]:
    """Сообщения для ответа без A2UI: клиент не предложил каталог.

    Никакой инструкции про интерфейс не даём — модель отвечает обычным текстом.
    """
    messages = [
        {
            "role": "system",
            "content": (
                "Ты полезный ассистент. Отвечай кратко, по делу, на русском языке. "
                "Интерфейсные блоки A2UI в этом ответе не нужны: клиент их не отрисует. "
                "Дай обычный текстовый ответ."
            ),
        }
    ]
    messages.extend(history_to_messages(agui_messages))
    action = action_to_text(forwarded_props)
    if action:
        messages.append({"role": "user", "content": action})
    if not any(m["role"] == "user" for m in messages):
        raise BridgeError("В RunAgentInput нет ни одного пользовательского сообщения.")
    return messages


def history_to_messages(agui_messages: list[Any], *, limit: int = 40) -> list[dict[str, str]]:
    """AG-UI messages -> OpenAI messages.

    system/developer отдаём пустыми: системную инструкцию задаёт адаптер.
    tool превращаем в user-реплику, чтобы Hermes не искал tool_call_id,
    которого в его сессии нет.
    """
    out: list[dict[str, str]] = []
    for message in agui_messages[-limit:]:
        data = message.model_dump() if hasattr(message, "model_dump") else dict(message)
        role = (data.get("role") or "user").lower()
        text = _content_to_text(data.get("content")).strip()
        if not text:
            continue
        if role in ("system", "developer"):
            continue
        if role == "assistant":
            out.append({"role": "assistant", "content": text})
        elif role == "tool":
            out.append({"role": "user", "content": f"[результат инструмента]\n{text}"})
        else:
            out.append({"role": "user", "content": text})
    return out


_OP_KEYS = ("createSurface", "updateComponents", "updateDataModel", "deleteSurface")


def _op_kind(operation: dict[str, Any]) -> str | None:
    for key in _OP_KEYS:
        if isinstance(operation.get(key), dict):
            return key
    return None


def _op_surface(operation: dict[str, Any]) -> str | None:
    for key in _OP_KEYS:
        body = operation.get(key)
        if isinstance(body, dict):
            surface_id = body.get("surfaceId")
            return surface_id if isinstance(surface_id, str) else None
    return None


def _suffix_from_last_create(ops: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Операции поверхности от последнего createSurface до конца списка."""
    for index in range(len(ops) - 1, -1, -1):
        if _op_kind(ops[index]) == "createSurface":
            return list(ops[index:])
    return None


def _version_of(ops: list[dict[str, Any]], default: str = "1.0") -> str:
    for operation in ops:
        version = operation.get("version")
        if isinstance(version, str) and version:
            return version
    return default


def canonicalize_surface_ops(
    surface_id: str,
    new_ops: list[dict[str, Any]],
    existing_ops: list[dict[str, Any]] | None,
    *,
    catalog_id: str = CATALOG_ID,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    """Канонизирует операции одной поверхности для ACTIVITY_SNAPSHOT.

    Знание клиента серверу не нужно: каждый run самодостаточен. Возвращает
    `(activity_ops, updated_surface_ops)`:

    * новая поверхность без createSurface получает синтезированный createSurface
      (с components из updateComponents или без components для updateDataModel);
    * существующая поверхность перед любыми новыми операциями получает
      deleteSurface и полный прежний набор, чтобы клиент пересоздал её с нуля;
    * createSurface никогда не подменяется на updateComponents.
    """
    existing = list(existing_ops or [])
    version = _version_of(new_ops or existing)

    if not new_ops:
        # Пустой запрос на существующую поверхность — её повторный показ (replay).
        if existing:
            delete = {"version": _version_of(existing), "deleteSurface": {"surfaceId": surface_id}}
            return [delete, *existing], existing
        return [], None

    first = _op_kind(new_ops[0])
    if not existing:
        if first == "createSurface":
            updated = _suffix_from_last_create(new_ops)
            return list(updated or []), updated
        if first == "updateComponents":
            body = new_ops[0]["updateComponents"]
            created = {
                "version": new_ops[0].get("version", version),
                "createSurface": {
                    "surfaceId": surface_id,
                    "catalogId": catalog_id,
                    "components": body.get("components") or [],
                },
            }
            updated = [created, *new_ops]
            return list(updated), updated
        if first == "updateDataModel":
            # createSurface с пустым components парсер SDK отвергает
            # (minItems: 1), поэтому components не указываем: поверхность
            # создаётся пустой и сразу получает данные.
            log.warning(
                "surface %s: updateDataModel для неизвестной поверхности — "
                "синтезирую createSurface с пустыми components",
                surface_id,
            )
            created = {
                "version": new_ops[0].get("version", version),
                "createSurface": {"surfaceId": surface_id, "catalogId": catalog_id},
            }
            updated = [created, *new_ops]
            return list(updated), updated
        if first == "deleteSurface":
            updated = _suffix_from_last_create(new_ops)
            return list(new_ops), updated
        return list(new_ops), None

    # Поверхность уже известна серверу: клиент мог не знать о ней (новый
    # клиент/рестарт), поэтому всегда отдаём полный жизненный цикл.
    delete = {"version": version, "deleteSurface": {"surfaceId": surface_id}}
    if first == "createSurface":
        updated = _suffix_from_last_create(new_ops)
        activity = [delete, *new_ops]
        return activity, updated
    if first in ("updateComponents", "updateDataModel"):
        updated = [*existing, *new_ops]
        activity = [delete, *existing, *new_ops]
        return activity, updated
    if first == "deleteSurface":
        # Не дублируем deleteSurface, если он уже первый в новых операциях.
        activity = list(new_ops)
        updated = _suffix_from_last_create(new_ops)
        return activity, updated
    activity = [delete, *existing, *new_ops]
    return activity, [*existing, *new_ops]


def restore_surface_ops(payloads: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Восстанавливает канонические операции поверхностей из плоского списка.

    Порядок поверхностей — по первому появлению. Для каждой берётся суффикс от
    последнего createSurface; обновления без createSurface пропускаются с
    предупреждением.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        surface_id = _op_surface(payload)
        if not surface_id:
            continue
        grouped.setdefault(surface_id, []).append(payload)
    restored: dict[str, list[dict[str, Any]]] = {}
    for surface_id, ops in grouped.items():
        suffix = _suffix_from_last_create(ops)
        if suffix is None:
            log.warning(
                "surface %s: сохранённые операции без createSurface пропущены",
                surface_id,
            )
            continue
        restored[surface_id] = suffix
    return restored


def build_hermes_messages(
    processor: A2uiRequestProcessor,
    agui_messages: list[Any],
    forwarded_props: Any,
    known_surfaces: set[str] | None = None,
) -> list[dict[str, str]]:
    messages = [{"role": "system", "content": build_system_prompt(processor)}]
    if isinstance(forwarded_props, dict) and forwarded_props.get("a2uiNewSurface"):
        # Новый экран клиента: своя поверхность, чтобы не менять предыдущие ответы.
        messages.append(
            {
                "role": "system",
                "content": (
                    "Для этого ответа создай НОВЫЙ surfaceId (уникальный для ответа, "
                    "например s_<короткий номер>) и не изменяй поверхности из прошлых ответов."
                ),
            }
        )
    if known_surfaces:
        # Поверхности уже отрисованы клиенту: повторный createSurface рендерер отвергнет.
        messages.append(
            {
                "role": "system",
                "content": (
                    "Эти поверхности уже показаны клиенту: "
                    + ", ".join(sorted(known_surfaces))
                    + ". Не создавай их заново — меняй через updateComponents и updateDataModel."
                ),
            }
        )
    messages.extend(history_to_messages(agui_messages))
    action = action_to_text(forwarded_props)
    if action:
        messages.append({"role": "user", "content": action})
    if not any(m["role"] == "user" for m in messages):
        raise BridgeError("В RunAgentInput нет ни одного пользовательского сообщения.")
    return messages
