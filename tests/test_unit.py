"""Юнит-тесты моста: capabilities, история, действие виджета, промпт."""

from __future__ import annotations

import pytest

from agui_a2ui_bridge import (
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


def test_capabilities_missing_raises():
    with pytest.raises(BridgeError) as err:
        read_capabilities({})
    assert err.value.code == "no_capabilities"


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


def test_action_absent_returns_none():
    assert action_to_text({"a2uiRendererCapabilities": {}}) is None


def test_system_prompt_contains_catalog_schema():
    caps = read_capabilities(
        {"a2uiRendererCapabilities": {"1.0": {"supportedCatalogIds": [CATALOG_ID]}}}
    )
    from agui_a2ui_bridge import GENERATOR

    processor = GENERATOR.create_processor(caps)
    prompt = build_system_prompt(processor)
    assert prompt.startswith(BASE_INSTRUCTION[:40])
    assert "A2UI JSON SCHEMA" in prompt  # схема каталога приехала из SDK
    assert "createSurface" in prompt


def test_build_messages_requires_user():
    caps = read_capabilities(
        {"a2uiRendererCapabilities": {"1.0": {"supportedCatalogIds": [CATALOG_ID]}}}
    )
    from agui_a2ui_bridge import GENERATOR

    processor = GENERATOR.create_processor(caps)
    with pytest.raises(BridgeError):
        build_hermes_messages(processor, [Msg("assistant", "только ответ")], {})


def test_resolve_thread_by_token(monkeypatch):
    import main

    monkeypatch.setattr(main, "THREAD_KEY_MODE", "token")
    key_a = main.resolve_thread("thr_1", "secret-token")
    key_b = main.resolve_thread("thr_2", "secret-token")
    assert key_a == key_b
    assert key_a.startswith("tok-")
    assert main.resolve_thread("thr_1", "other") != key_a


def test_resolve_thread_by_client(monkeypatch):
    import main

    monkeypatch.setattr(main, "THREAD_KEY_MODE", "client")
    assert main.resolve_thread("thr_1", "secret") == "thr_1"
    assert main.resolve_thread("", None) == "anon"
