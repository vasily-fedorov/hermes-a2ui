"""Юнит-тесты моста: capabilities, история, действие виджета, промпт."""

from __future__ import annotations

import pytest

from hermes_a2ui.bridge import (
    BASE_INSTRUCTION,
    CATALOG_ID,
    BridgeError,
    action_to_text,
    build_hermes_messages,
    build_system_prompt,
    history_to_messages,
    read_capabilities,
)


class Msg:
    def __init__(self, role: str, content) -> None:
        self._data = {"role": role, "content": content}

    def model_dump(self):
        return dict(self._data)


def test_capabilities_v1_form():
    caps = read_capabilities(
        {"a2uiRendererCapabilities": {"1.0": {"supportedCatalogIds": [CATALOG_ID]}}}
    )
    assert "1.0" in caps
    assert caps["1.0"]["supportedCatalogIds"] == [CATALOG_ID]


def test_capabilities_bare_form_wrapped_to_10():
    caps = read_capabilities({"a2uiClientCapabilities": {"supportedCatalogIds": [CATALOG_ID]}})
    assert caps["1.0"]["supportedCatalogIds"] == [CATALOG_ID]


def test_capabilities_missing_is_none():
    # По спецификации A2UI отсутствие capabilities — «рендерер не предлагает
    # A2UI в этом ходе»: не ошибка, отвечаем текстом.
    assert read_capabilities({}) is None
    assert read_capabilities(None) is None


def test_capabilities_only_v09_is_none():
    caps = read_capabilities(
        {
            "a2uiClientCapabilities": {
                "v0.9": {"supportedCatalogIds": ["https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"]}
            }
        }
    )
    assert caps is None


def test_history_drops_system_and_flattens_tool():
    messages = [
        Msg("system", "старая системная инструкция"),
        Msg("user", "привет"),
        Msg("assistant", "здравствуйте"),
        Msg("tool", "результат"),
        Msg("user", [{"type": "text", "text": "ещё вопрос"}]),
    ]
    out = history_to_messages(messages)
    assert [m["role"] for m in out] == ["user", "assistant", "user", "user"]
    assert out[2]["content"].startswith("[результат инструмента]")
    assert out[3]["content"] == "ещё вопрос"


def test_action_to_text_has_surface_and_payload():
    text = action_to_text(
        {"a2uiAction": {"name": "submit", "surfaceId": "main", "sourceComponentId": "btn", "payload": {"x": 1}}}
    )
    assert text is not None
    assert "surfaceId: main" in text
    assert "компонент: btn" in text
    assert "'x': 1" in text


def test_action_to_text_canonical_user_action():
    # Канон референсной реализации: a2uiAction.userAction.
    text = action_to_text(
        {
            "a2uiAction": {
                "userAction": {
                    "name": "order_submit",
                    "surfaceId": "order_form",
                    "sourceComponentId": "submit_btn",
                    "timestamp": "2026-12-13T14:00:00Z",
                    "context": {"client": "Ромашка"},
                }
            }
        }
    )
    assert text is not None
    assert "order_submit" in text
    assert "surfaceId: order_form" in text
    assert "Ромашка" in text


def test_group_operations_one_group_per_surface():
    from hermes_a2ui.bridge import group_operations

    payloads = [
        {"version": "1.0", "createSurface": {"surfaceId": "a", "components": []}},
        {"version": "1.0", "updateDataModel": {"surfaceId": "a", "path": "/x", "value": 1}},
        {"version": "1.0", "createSurface": {"surfaceId": "b", "components": []}},
    ]
    groups = group_operations(payloads)
    assert [surface for surface, _ in groups] == ["a", "b"]
    assert len(groups[0][1]) == 2


def test_block_filter_cuts_blocks_from_text():
    from hermes_a2ui.bridge import A2uiBlockFilter

    flt = A2uiBlockFilter()
    # Блок разрезан по чанкам, тег тоже рвётся пополам.
    chunks = ["Вот сводка.\n", "<a2ui-j", "son>\n[{...}]\n</a2ui-", "json>\nГотово.", "<a2ui>{}</a2ui>"]
    text = "".join(flt.feed(chunk) for chunk in chunks) + flt.flush()
    assert "<a2ui" not in text
    assert "Вот сводка." in text and "Готово." in text
    assert flt.saw_block


def test_block_filter_keeps_plain_text():
    from hermes_a2ui.bridge import A2uiBlockFilter

    flt = A2uiBlockFilter()
    text = "".join(flt.feed(part) for part in ["Обычный ", "текст без ", "блоков"]) + flt.flush()
    assert text == "Обычный текст без блоков"
    assert not flt.saw_block


def test_block_filter_drops_unclosed_block():
    from hermes_a2ui.bridge import A2uiBlockFilter

    flt = A2uiBlockFilter()
    text = "".join(flt.feed(part) for part in ["До.", "<a2ui-json>[{\"broken\":"]) + flt.flush()
    assert text.strip() == "До."


def test_action_absent_returns_none():
    assert action_to_text({"a2uiRendererCapabilities": {}}) is None


def test_system_prompt_contains_catalog_schema():
    caps = read_capabilities(
        {"a2uiRendererCapabilities": {"1.0": {"supportedCatalogIds": [CATALOG_ID]}}}
    )
    from hermes_a2ui.bridge import GENERATOR

    processor = GENERATOR.create_processor(caps)
    prompt = build_system_prompt(processor)
    assert prompt.startswith(BASE_INSTRUCTION[:40])
    assert "A2UI JSON SCHEMA" in prompt  # схема каталога приехала из SDK
    assert "createSurface" in prompt


def test_build_messages_requires_user():
    caps = read_capabilities(
        {"a2uiRendererCapabilities": {"1.0": {"supportedCatalogIds": [CATALOG_ID]}}}
    )
    from hermes_a2ui.bridge import GENERATOR

    processor = GENERATOR.create_processor(caps)
    with pytest.raises(BridgeError):
        build_hermes_messages(processor, [Msg("assistant", "только ответ")], {})


def test_resolve_thread_by_token(monkeypatch):
    from hermes_a2ui import server as main

    monkeypatch.setattr(main, "THREAD_KEY_MODE", "token")
    key_a = main.resolve_thread("thr_1", "secret-token")
    key_b = main.resolve_thread("thr_2", "secret-token")
    assert key_a == key_b
    assert key_a.startswith("tok-")
    assert main.resolve_thread("thr_1", "other") != key_a


def test_resolve_thread_by_client(monkeypatch):
    from hermes_a2ui import server as main

    monkeypatch.setattr(main, "THREAD_KEY_MODE", "client")
    assert main.resolve_thread("thr_1", "secret") == "thr_1"
    assert main.resolve_thread("", None) == "anon"
