"""Минимальные метрики в формате Prometheus, без зависимостей.

Счётчики и суммы наблюдаемых величин; отдаются на GET /metrics.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_counters: dict[str, float] = {}
_histograms: dict[str, dict[str, float]] = {}

HELP = {
    "a2ui_runs_total": "Запуски агента через адаптер",
    "a2ui_run_errors_total": "Запуски, завершившиеся RUN_ERROR",
    "a2ui_a2ui_messages_total": "Отправленные клиенту A2UI-сообщения",
    "a2ui_rejected_total": "Блоки, отклонённые схемой каталога",
    "a2ui_retries_total": "Автоповторы после невалидного блока",
    "a2ui_replay_total": "Восстановленные из хранилища потоки",
}


def inc(name: str, value: float = 1.0) -> None:
    with _lock:
        _counters[name] = _counters.get(name, 0.0) + value


def observe(name: str, value: float) -> None:
    with _lock:
        item = _histograms.setdefault(name, {"count": 0.0, "sum": 0.0})
        item["count"] += 1
        item["sum"] += value


def render() -> str:
    lines: list[str] = []
    with _lock:
        for name, value in sorted(_counters.items()):
            if name in HELP:
                lines.append(f"# HELP {name} {HELP[name]}")
                lines.append(f"# TYPE {name} counter")
            lines.append(f"{name} {value:g}")
        for name, item in sorted(_histograms.items()):
            lines.append(f"# TYPE {name} summary")
            lines.append(f"{name}_count {item['count']:g}")
            lines.append(f"{name}_sum {item['sum']:.3f}")
    return "\n".join(lines) + "\n"


def snapshot() -> dict[str, object]:
    with _lock:
        return {"counters": dict(_counters), "histograms": {k: dict(v) for k, v in _histograms.items()}}
