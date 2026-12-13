"""Обратная совместимость: ``uvicorn main:app`` продолжает работать.

Настоящий код живёт в пакете ``hermes_a2ui``; этот файл оставлен для старых
скриптов и тестов. Новый запуск: ``hermes-a2ui serve``.
"""

from __future__ import annotations

from hermes_a2ui.server import app  # noqa: F401

__all__ = ["app"]
