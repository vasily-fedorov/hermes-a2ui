"""Юнит-тесты хранилища потоков и метрик."""

from __future__ import annotations

from hermes_a2ui.store import ThreadStore
from hermes_a2ui import metrics

SURFACE = {"version": "1.0", "createSurface": {"surfaceId": "main", "catalogId": "x", "components": []}}


def test_store_roundtrip(tmp_path):
    store = ThreadStore(tmp_path)
    store.save("thr_1", [SURFACE], "текст ответа")
    data = store.load("thr_1")
    assert data["payloads"] == [SURFACE]
    assert data["assistant"] == "текст ответа"
    assert "updated" in data


def test_store_load_payloads(tmp_path):
    store = ThreadStore(tmp_path)
    store.save("thr_1", [SURFACE])
    assert store.load_payloads("thr_1") == [SURFACE]
    assert store.load_payloads("нет_такого") == []


def test_store_overwrites_with_latest(tmp_path):
    store = ThreadStore(tmp_path)
    store.save("thr_1", [SURFACE, SURFACE])
    store.save("thr_1", [SURFACE])
    assert len(store.load_payloads("thr_1")) == 1


def test_store_ignores_empty(tmp_path):
    store = ThreadStore(tmp_path)
    store.save("thr_1", [], "   ")
    assert store.load("thr_1") == {}


def test_store_sanitizes_thread_id(tmp_path):
    store = ThreadStore(tmp_path)
    store.save("../../etc/passwd", [SURFACE])
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    assert "/" not in files[0].name
    assert files[0].parent == tmp_path


def test_store_survives_broken_json(tmp_path):
    store = ThreadStore(tmp_path)
    (tmp_path / "thr_bad.json").write_text("{не json", encoding="utf-8")
    assert store.load("thr_bad") == {}
    assert store.load_payloads("thr_bad") == []


def test_metrics_render_and_snapshot():
    metrics.inc("a2ui_test_counter", 2)
    metrics.observe("a2ui_test_seconds", 0.5)
    text = metrics.render()
    assert "a2ui_test_counter 2" in text
    assert "a2ui_test_seconds_count 1" in text
    counters = metrics.snapshot()["counters"]
    assert isinstance(counters, dict)
    assert counters["a2ui_test_counter"] >= 2
