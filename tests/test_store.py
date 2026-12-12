"""Юнит-тесты хранилища потоков и метрик."""

from __future__ import annotations

import json

from store import ThreadStore
import metrics


def test_store_roundtrip(tmp_path):
    store = ThreadStore(tmp_path)
    raw = "текст <a2ui-json>[]</a2ui-json>"
    store.save("thr_1", raw)
    data = store.load("thr_1")
    assert data["raw"] == [raw]
    assert "updated" in data


def test_store_keeps_last_raws(tmp_path):
    store = ThreadStore(tmp_path)
    for index in range(8):
        store.save("thr_1", f"ответ {index}")
    raws = store.load("thr_1")["raw"]
    assert len(raws) == 5
    assert raws[-1] == "ответ 7"


def test_store_ignores_empty(tmp_path):
    store = ThreadStore(tmp_path)
    store.save("thr_1", "   ")
    assert store.load("thr_1") == {}


def test_store_sanitizes_thread_id(tmp_path):
    store = ThreadStore(tmp_path)
    store.save("../../etc/passwd", "ответ")
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    assert "/" not in files[0].name
    assert files[0].parent == tmp_path


def test_store_survives_broken_json(tmp_path):
    store = ThreadStore(tmp_path)
    (tmp_path / "thr_bad.json").write_text("{не json", encoding="utf-8")
    assert store.load("thr_bad") == {}


def test_metrics_render_and_snapshot():
    metrics.inc("a2ui_test_counter", 2)
    metrics.observe("a2ui_test_seconds", 0.5)
    text = metrics.render()
    assert "a2ui_test_counter 2" in text
    assert "a2ui_test_seconds_count 1" in text
    counters = metrics.snapshot()["counters"]
    assert isinstance(counters, dict)
    assert counters["a2ui_test_counter"] >= 2
