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


def _key(name: str, labels: dict[str, str] | None) -> str:
    if not labels:
        return name
    body = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items()))
    return f"{name}{{{body}}}"


def inc(name: str, value: float = 1.0, labels: dict[str, str] | None = None) -> None:
    key = _key(name, labels)
    with _lock:
        _counters[key] = _counters.get(key, 0.0) + value


def observe(name: str, value: float, labels: dict[str, str] | None = None) -> None:
    key = _key(name, labels)
    with _lock:
        item = _histograms.setdefault(key, {"count": 0.0, "sum": 0.0})
        item["count"] += 1
        item["sum"] += value


def render() -> str:
    lines: list[str] = []
    with _lock:
        for name, value in sorted(_counters.items()):
            base = name.split("{", 1)[0]
            if base in HELP:
                lines.append(f"# HELP {base} {HELP[base]}")
                lines.append(f"# TYPE {base} counter")
            lines.append(f"{name} {value:g}")
        for name, item in sorted(_histograms.items()):
            base = name.split("{", 1)[0]
            lines.append(f"# TYPE {base} summary")
            lines.append(f"{name}_count {item['count']:g}")
            lines.append(f"{name}_sum {item['sum']:.3f}")
    return "\n".join(lines) + "\n"


def snapshot() -> dict[str, object]:
    with _lock:
        return {"counters": dict(_counters), "histograms": {k: dict(v) for k, v in _histograms.items()}}
