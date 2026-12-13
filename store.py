"""Персистентность поверхностей по threadId.

Хранит последний набор A2UI-сообщений, отправленных клиенту (уже нормализованных:
createSurface вместо updateComponents там, где поверхности не было). По ним после
рестарта адаптера состояние восстанавливается прогоном через тот же парсер — без
сырого текста модели и без повторной валидации того, что могло устареть.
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
MAX_PAYLOADS = 200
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

    def load_payloads(self, thread_id: str) -> list[dict[str, Any]]:
        payloads = self.load(thread_id).get("payloads")
        if not isinstance(payloads, list):
            return []
        return [item for item in payloads if isinstance(item, dict)]

    def save(self, thread_id: str, payloads: list[dict[str, Any]], assistant_text: str = "") -> None:
        if not payloads and not assistant_text.strip():
            return
        payload = {
            "updated": time.time(),
            "payloads": payloads[-MAX_PAYLOADS:],
            "assistant": (assistant_text or "")[-4000:],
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
