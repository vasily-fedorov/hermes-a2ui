# AGENTS.md — a2ui-adapter

Сервер AG-UI + A2UI поверх Hermes Agent. Подробности — в `README.md`.

## Правила работы с репозиторием

1. Пуш и MR — только по команде владельца. По умолчанию коммит локальный.
2. Своих парсеров A2UI не писать: промпт, разбор и валидация — из `a2ui-agent-sdk`.
   Если SDK чего-то не умеет, это отдельный вопрос, а не повод копировать схему.
3. Каталог компонентов — данные, не код: `catalogs/basic_v1.json` рядом,
   правится заменой файла (`A2UI_CATALOG_PATH`).
4. Находки по запуску и тестам фиксировать в `README.md` (раздел «Найдено при сборке»)
   и здесь, если это правило, а не факт.

## Запуск для проверки

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python main.py                        # :8090
.venv/bin/python -m pytest -q                   # юнит + e2e на моке
```

Живой Hermes: `HERMES_API_URL=http://127.0.0.1:8642`, ключ берётся из
`HERMES_API_KEY` или из `HERMES_ENV_FILE` (`API_SERVER_KEY`).

## Грабли

1. `a2ui` — namespace-пакет: импорт только `from a2ui.agent import ...`.
2. A2UI v1.0: capabilities в `a2uiRendererCapabilities` с ключом `"1.0"`;
   `a2uiClientCapabilities` — v0.8/v0.9, только fallback.
3. Инструкция A2UI в Hermes ложится ПОВЕРХ SOUL, а не вместо: любое ужесточение
   промпта проверять живым прогоном, а не рассуждением.
4. `createSurface` с `components` и `dataModel` внутри — валидный v1.0, не «починить».
5. Порт 8642 — собственный API Hermes, не занимать. Адаптер — 8090 (8080 занят).
6. Эндпоинт `/awp` отдаёт SSE; не буферизовать (`X-Accel-Buffering: no`).

## Тесты

`tests/test_unit.py` — разбор capabilities, история, действие виджета.
`tests/test_store.py` — хранилище потоков и метрики.
`tests/test_e2e.py` — мок Hermes + адаптер: порядок `RUN_STARTED → TEXT_* / CUSTOM(a2ui)
→ RUN_FINISHED`, автоповтор после отклонённого блока, восстановление surface после рестарта.

## Надёжность (v0.2)

1. `A2UI_RETRY=1` — один автоповтор с текстом ошибки валидатора, если интерфейс не собрался.
2. `A2UI_STATE_DIR` — последние 5 ответов на поток; после рестарта состояние восстанавливается
   через тот же парсер, клиенту уходит `a2ui_reset` и сообщения `a2ui` заново.
3. `GET /metrics` — Prometheus: запуски, ошибки, отклонённые блоки, ретраи, время до первой surface.
