"""Персистентность поверхностей по threadId.

Хранит последние сырые ответы модели на поток: по ним после рестарта адаптера
можно восстановить `RendererState` (пропустив их через тот же парсер) и отдать
рендереру сохранённые поверхности заново.

Не хранит ничего, кроме того, что модель уже отдала в этом потоке; каталог и
состояние SDK не сериализуются — они восстанавливаются из текста.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("a2ui.store")

STATE_DIR = Path(os.environ.get("A2UI_STATE_DIR", str(Path(__file__).parent / "state" / "threads")))
MAX_RAW = 5
MAX_THREADS = 300
MAX_AGE_SECONDS = 14 * 24 * 3600
_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def _safe_name(thread_id: str) -> str:
    return _SAFE.sub("_", thread_id)[:120]


class ThreadStore:
    def __init__(self, directory: Path = STATE_DIR) -> None:
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, thread_id: str) -> Path:
        return self.dir / f"{_safe_name(thread_id)}.json"

    def load(self, thread_id: str) -> dict[str, Any]:
        path = self._path(thread_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return data

    def save(self, thread_id: str, raw_response: str, user_text: str = "", assistant_text: str = "") -> None:
        if not raw_response.strip():
            return
        data = self.load(thread_id)
        raws = list(data.get("raw") or [])[-MAX_RAW + 1 :]
        raws.append(raw_response[-40000:])
        payload = {
            "updated": time.time(),
            "raw": raws,
            "user": (user_text or data.get("user", ""))[-2000:],
            "assistant": (assistant_text or data.get("assistant", ""))[-4000:],
        }
        path = self._path(thread_id)
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            log.warning("state не сохранён для %s: %s", thread_id, exc)
            return
        self._prune()

    def _prune(self) -> None:
        try:
            files = sorted(self.dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
        except OSError:
            return
        now = time.time()
        excess = files[:-MAX_THREADS] if len(files) > MAX_THREADS else []
        for path in excess + [p for p in files if now - p.stat().st_mtime > MAX_AGE_SECONDS]:
            try:
                path.unlink()
            except OSError:
                pass
