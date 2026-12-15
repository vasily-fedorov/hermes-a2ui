# AGENTS.md — a2ui-adapter

Сервер AG-UI + A2UI поверх Hermes Agent. Подробности — в `README.md`.

## Правила работы с репозиторием

1. Пуш и MR — только по команде владельца. По умолчанию коммит локальный.
2. Своих парсеров A2UI не писать: промпт, разбор и валидация — из `a2ui-agent-sdk`.
   Если SDK чего-то не умеет, это отдельный вопрос, а не повод копировать схему.
3. Каталог компонентов — данные, не код: `hermes_a2ui/catalogs/basic_v1.json` рядом,
   правится заменой файла (`A2UI_CATALOG_PATH`).
4. Находки по запуску и тестам фиксировать в `README.md` (раздел «Найдено при сборке»)
   и здесь, если это правило, а не факт.

## Запуск для проверки

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python -m uvicorn hermes_a2ui.server:app --port 8090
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
7. Жизненный цикл поверхности канонизирует сервер, а не клиент: на повторный запрос и
   replay идёт `deleteSurface → createSurface → updates`; не полагаться на знание клиента
   о существующих поверхностях (`known`-множества в нормализации быть не должно).

## Тесты

`tests/test_unit.py` — разбор capabilities, история, действие виджета.
`tests/test_store.py` — хранилище потоков и метрики.
`tests/test_e2e.py` — мок Hermes + адаптер: порядок `RUN_STARTED → TEXT_* /
ACTIVITY_SNAPSHOT(a2ui-surface) → RUN_FINISHED`, автоповтор после отклонённого блока,
восстановление surface после рестарта (`deleteSurface → createSurface → updates`).

## Надёжность (v0.2)

1. `A2UI_RETRY=1` — один автоповтор с текстом ошибки валидатора, если интерфейс не собрался.
2. `A2UI_STATE_DIR` — до 200 операций на поток, до 300 потоков, 14 дней (`store.py`);
   после рестарта состояние восстанавливается через тот же парсер, клиенту в
   `ACTIVITY_SNAPSHOT(a2ui-surface)` уходит `deleteSurface → createSurface → updates`.
3. `GET /metrics` — Prometheus: запуски, ошибки, отклонённые блоки, ретраи, время до первой surface.

## Несколько агентов и контейнер

`agents.yaml` (пример — `agents.example.yaml`) описывает N агентов: `id`, `url`,
`api_key` или `env_file`, `token`. Токен клиента определяет агента; чужой токен — 401,
чужой путь `/a/<id>/…` — 403. Реестр поверхностей и хранилище раздельные
(`state/<agent>/`), метрики — `a2ui_runs_total{agent="…"}`.

Контейнер: `docker compose up -d --build` (образ `hermes-a2ui:0.4`, uid 10001,
HEALTHCHECK на `/health`). Порт в compose опубликован только на 127.0.0.1.

Проверка: `.venv/bin/python -m hermes_a2ui.cli check --url http://127.0.0.1:8090/awp --token …`
