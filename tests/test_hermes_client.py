"""Юнит-тесты клиента Hermes: заголовки (ключ, сессия)."""

from __future__ import annotations

from hermes_a2ui import hermes_client
from hermes_a2ui.hermes_client import _headers


def test_headers_include_key(monkeypatch):
    monkeypatch.setenv("HERMES_API_KEY", "secret")
    headers = _headers()
    assert headers["Authorization"] == "Bearer secret"
    assert "X-Hermes-Session-Id" not in headers


def test_headers_include_session(monkeypatch):
    monkeypatch.setenv("HERMES_API_KEY", "secret")
    headers = _headers("a2ui-thr_1")
    assert headers["X-Hermes-Session-Id"] == "a2ui-thr_1"


def test_headers_without_key(monkeypatch):
    monkeypatch.setenv("HERMES_API_KEY", "")
    monkeypatch.setenv("HERMES_ENV_FILE", "/nonexistent/.env")
    headers = _headers("a2ui-x")
    assert "Authorization" not in headers
    assert headers["X-Hermes-Session-Id"] == "a2ui-x"


def test_api_key_read_from_env_file(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text('API_SERVER_KEY="from-file"\n', encoding="utf-8")
    monkeypatch.setenv("HERMES_API_KEY", "")
    monkeypatch.setenv("HERMES_ENV_FILE", str(env_file))
    assert hermes_client._api_key() == "from-file"
