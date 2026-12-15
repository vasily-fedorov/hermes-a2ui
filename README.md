# AG-UI + A2UI адаптер для Hermes Agent

Мост между OpenAI-совместимым API Hermes (`:8642`) и рендерером A2UI.
Клиент присылает `RunAgentInput` (спецификация AG-UI) со своим каталогом
компонентов, сервер собирает по нему системную инструкцию, гонит запрос в
Hermes и отдаёт поток событий AG-UI: текст — обычными `TEXT_MESSAGE_*`,
интерфейс — событием `ACTIVITY_SNAPSHOT` (`activityType: "a2ui-surface"`),
внутри которого массив операций A2UI v1.0.

```
рендерер ──POST /awp (RunAgentInput)──▶ адаптер ──/v1/chat/completions──▶ Hermes
   ▲                                      │
   └──── SSE: RUN_STARTED, TEXT_MESSAGE_*, ACTIVITY_SNAPSHOT, RUN_FINISHED ───┘
```

## Что берётся из SDK, а что написано здесь

| Задача | Откуда |
|---|---|
| Системная инструкция по каталогу | `a2ui.agent` → `processor.prompt_snippet` (44 КБ со JSON-схемой) |
| Парсинг и валидация ответа модели | `processor.open_stream()` → `TextPart` / `A2uiPart` / `ErrorPart` |
| Учёт surface между ходами | `processor.create_state()` → `RendererState` по `threadId` |
| Типы и кодирование событий | `ag_ui.core` + `ag_ui.encoder.EventEncoder` |
| Транспорт к Hermes | `hermes_client.py` (httpx, SSE) |

Своих парсеров A2UI в проекте нет намеренно: сообщения валидируются схемой каталога.

## Установка пакетом (для других агентов)

Пакет `hermes-a2ui` ставится в любое окружение и даёт одну команду:

```bash
pipx install hermes-a2ui            # или: pip install hermes-a2ui
hermes-a2ui serve --port 8090 --token <токен> \
    --hermes-url http://127.0.0.1:8642 --hermes-env-file ~/.hermes/.env
```

Что внутри команды:

- `serve` — поднимает сервис и раздаёт собранный клиент по `/` (собранный `web/dist`
  лежит внутри пакета, отдельная сборка не нужна);
- `check --url … --token …` — проверка любого живого endpoint по контракту: порядок
  событий, операции в `ACTIVITY_SNAPSHOT`, отсутствие `CUSTOM`. Годится как приёмка
  для чужого клиента и как smoke-тест после деплоя.

Ключи и параметры можно задавать флагами или переменными окружения
(`HERMES_API_URL`, `HERMES_API_KEY`, `HERMES_ENV_FILE`, `A2UI_TOKEN`, `A2UI_STATE_DIR`,
`A2UI_WEB_DIR`, `A2UI_CATALOG_PATH`, `A2UI_THREAD_KEY`, `A2UI_RETRY`, `PORT`).

Сборка колеса и проверка установки:

```bash
pip wheel . --no-deps -w dist && python3 -m venv /tmp/v && /tmp/v/bin/pip install dist/*.whl
/tmp/v/bin/hermes-a2ui check --url http://127.0.0.1:8090/awp --token <токен>
```

## Несколько агентов за одним адаптером

Один процесс обслуживает N Hermes-агентов. Токен клиента однозначно определяет
агента: чужой токен получает 401, а чужой путь `/a/<id>/…` — 403.

```yaml
# agents.yaml
agents:
  - id: alisa
    url: http://hermes-alisa:8642
    env_file: /config/alisa.env     # файл с API_SERVER_KEY=<ключ>
    token: <токен клиентов Алисы>
  - id: coder
    url: http://hermes-coder:8642
    api_key: <ключ API_SERVER_KEY>
    token: <токен клиентов кодера>
    model: hermes-default           # опционально
```

```bash
hermes-a2ui serve --agents-file agents.yaml --port 8090
```

Два равноправных способа позвать агента (достаточно первого):

```bash
# 1. Один адрес на всех: агент определяется токеном
curl -H 'Authorization: Bearer <токен-кодера>' -X POST http://127.0.0.1:8090/awp -d @body.json

# 2. Явный маршрут: удобно, когда клиенту нужен свой URL на агента
curl -H 'Authorization: Bearer <токен-кодера>' -X POST http://127.0.0.1:8090/a/coder/awp -d @body.json

curl http://127.0.0.1:8090/agents      # id/url/наличие авторизации, без ключей и токенов
```

Что разделено: реестр поверхностей и хранилище (`state/<agent>/…`), сессии Hermes,
метрики (`a2ui_runs_total{agent="…"}`). Что общее: каталог компонентов и клиент.

Без `--agents-file` режим прежний: один агент `default` из переменных окружения.

### Контейнер

```bash
cp agents.example.yaml agents.yaml && mkdir -p secrets   # ключи — в secrets/, не в git
docker compose up -d --build
docker compose logs -f a2ui
```

`Dockerfile` двухступенчатый: `node:22-alpine` собирает клиент, `python:3.12-slim`
ставит пакет (собранный `web/dist` копируется внутрь), процесс работает от uid 10001,
есть `HEALTHCHECK` на `/health`. `docker-compose.yml` публикует порт только на
`127.0.0.1` и держит состояние в томе `a2ui-state`.

## Запуск из исходников

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env          # вписать HERMES_API_KEY (в Hermes это API_SERVER_KEY)
.venv/bin/python -m uvicorn hermes_a2ui.server:app --port 8090
```

Код живёт в пакете `hermes_a2ui/`; `main.py` в корне — совместимость для
`uvicorn main:app`. Клиент собирается в `hermes_a2ui/web/dist`
(`cd web && npm run build`).

Проверка без модели (мок Hermes):

```bash
.venv/bin/python -m uvicorn mock_hermes:app --port 8643 &
HERMES_API_URL=http://127.0.0.1:8643 HERMES_API_KEY=testkey .venv/bin/python -m uvicorn hermes_a2ui.server:app --port 8090 &
.venv/bin/hermes-a2ui check --url http://127.0.0.1:8090/awp
```

Проверка на живом Hermes — то же без `HERMES_API_URL` и с ключом из `~/.hermes/.env`.

## API

`POST /awp` (alias `/ag-ui`), `Authorization: Bearer $A2UI_TOKEN` — если токен задан.
Заголовки: `Content-Type: application/json`, `Accept: text/event-stream` → 200 SSE;
неверный `Content-Type` → 415 JSON, недопустимый `Accept` → 406 JSON (до открытия потока).

```jsonc
{
  "threadId": "thr_1",
  "runId": "run_1",
  "messages": [{"id": "m1", "role": "user", "content": [{"type": "text", "text": "Покажи сводку по полю"}]}],
  "state": {},
  "context": [],
  "tools": [],
  "forwardedProps": {
    "a2uiRendererCapabilities": {
      "1.0": {
        "supportedCatalogIds": ["https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"],
        "inlineCatalogs": []
      }
    },
    // клик в виджете — следующим run-ом, каноническая форма
    "a2uiAction": {
      "userAction": {
        "name": "submit",
        "surfaceId": "main",
        "sourceComponentId": "btn_save",
        "timestamp": "2026-12-13T14:00:00Z",
        "context": {}
      }
    }
  }
}
```

Плоская форма (`"a2uiAction": {"name": ..., "surfaceId": ...}`) тоже принимается —
это legacy-формат этого сервера, в лог пишется предупреждение.

Каталог: по умолчанию официальный **basic v1.0** (18 компонентов, файл
`catalogs/basic_v1.json`). Свой каталог можно прислать в `inlineCatalogs` —
сервер стартует с `accepts_inline_catalogs=True`. Ключ `a2uiClientCapabilities`
принимается наравне с `a2uiRendererCapabilities`; запись `"1.0"` внутри —
обязательное условие генерации поверхностей. Если capabilities нет вообще или
в них только `v0.9`, сервер отвечает обычным текстом без A2UI (это не ошибка
по спецификации A2UI).

## События

| Событие AG-UI | Когда |
|---|---|
| `RUN_STARTED` / `RUN_FINISHED` | границы run |
| `TEXT_MESSAGE_START/CONTENT/END` | текст модели вне блоков A2UI |
| `ACTIVITY_SNAPSHOT{messageId:"a2ui-surface-<id>", activityType:"a2ui-surface", content:{a2ui_operations:[...]}, replace:true}` | A2UI-операции поверхностями: одна activity на поверхность, операции массивом в порядке применения |
| `ACTIVITY_SNAPSHOT{activityType:"hermes-progress", content:{tool,label,status}}` | агент пошёл в инструмент (показывать статусом) |
| `ACTIVITY_SNAPSHOT{activityType:"hermes-status", content:{text}}` | служебный статус Hermes |
| `TOOL_CALL_START/ARGS/END` | обычные вызовы инструментов |
| `RUN_ERROR` | ошибка после открытия SSE: `a2ui_invalid_block` (блок не прошёл схему после повтора), `approval_required`, `hermes_401` |

Невалидный JSON или `RunAgentInput` — это HTTP 400 JSON `{"error": ...}` до открытия SSE,
`RUN_ERROR` для них не шлётся.

`CUSTOM`-события адаптер не отправляет вообще: всё, что не текст, — activity или ошибка.

## Надёжность и состояние

1. **Автоповтор.** Если модель выдала блок, схема его отклонила и валидного интерфейса
   в ответе не было — адаптер один раз переспрашивает агента с текстом ошибки
   («ссылки children указывают на несуществующие id», «JSON неполный»). Выключается `A2UI_RETRY=0`.
2. **Персистентность surface.** Канонические операции поверхностей потока пишутся в
   `A2UI_STATE_DIR` (до 200 операций на поток, до 300 потоков, 14 дней). После рестарта
   адаптера состояние восстанавливается прогоном сохранённых операций через тот же парсер;
   клиент получает в `ACTIVITY_SNAPSHOT(activityType="a2ui-surface")` массив операций
   `deleteSurface → createSurface → updates` (одна activity на поверхность, `replace: true`).
   Файлы локальные, в контейнере.
3. **Метрики.** `GET /metrics` в формате Prometheus: `a2ui_runs_total`,
   `a2ui_run_errors_total`, `a2ui_a2ui_messages_total`, `a2ui_rejected_total`,
   `a2ui_retries_total`, `a2ui_replay_total`, суммы `a2ui_first_surface_seconds`
   и `a2ui_run_seconds`.

Как подключить свой клиент (контракт, события, минимальный SDK-пример) — `INTEGRATION.md`.


## Экраны в клиенте

Каждый вопрос — новый экран: клиент хранит вопрос, текст ответа и список A2UI-сообщений,
поэтому «← назад» и «вперёд →» листают прошлые ответы. Протокол A2UI не нарушается:
на экран свой `MessageProcessor`, `surfaceId` живёт в его пределах, сервер о навигации
не знает. Перед каждым запуском сервер присылает сохранённые поверхности (`a2uiReplay`) в
`ACTIVITY_SNAPSHOT`: массив `deleteSurface → createSurface → updates`, `replace: true`,
одна activity на поверхность — клиент строит текущее состояние заново из этого массива.
Так модель, которая обновляет уже существующую поверхность, попадает в готовый интерфейс.

## Доступ

`A2UI_TOKEN` задаётся на сервере; клиент спрашивает его при первом открытии страницы
(форма входа), хранит в `localStorage` и отправляет заголовком `Authorization: Bearer`.
Неверный токен — 401, клиент сбрасывает его и просит ввести заново. В ссылке токена нет:
ссылку можно передавать, доступ — только у того, кому выдан токен. В открытом виде
токен нужен лишь тем, кто ходит в API без браузера (`test_agui_client.py --token`).

## Каталог рендерера

Референс-клиент — `web/` (Vite + React): `@a2ui/react@0.17.1` +
`@a2ui/web_core@0.18.0` (каталог `@a2ui/web_core/catalogs/basic/v1`), транспорт —
свой парсер SSE, ~180 строк. Собранный клиент адаптер отдаёт сам по `/`
(`npm run build` в `web/`, путь меняется через `A2UI_WEB_DIR`) — один процесс,
один порт, без dev-сервера в цепочке.

```bash
cd web && npm install && npm run dev   # http://127.0.0.1:5173, прокси /awp -> :8090
```

Официальный shell-сэмпл A2UI (`samples/client/react/shell` из репозитория
a2ui-project) работает по **A2A**, не по AG-UI: как готовый рендерер он не годится,
пока не заменить ему транспорт на события `ACTIVITY_SNAPSHOT(a2ui-surface)`.

## Найдено при сборке (не очевидно из ТЗ)

1. `a2ui` в Python — namespace-пакет без `__init__.py`: фасад импортируется как
   `from a2ui.agent import ...`, а не `from a2ui import ...`.
2. Версии: `ag-ui-protocol==1.0.0`, `a2ui-agent-sdk==0.14.1` (не «v1.0»).
   В v1.0 возможности рендерера лежат в `a2uiRendererCapabilities` с ключом версии;
   `a2uiClientCapabilities` — это v0.8/v0.9.
3. Форматы ответа модели: `json` (по умолчанию) — массив сообщений в тегах
   `<a2ui-json>`; `express` — DSL в тегах `<a2ui>`. Переключается `A2UI_FORMAT`.
4. `createSurface` в v1.0 законно принимает `components` и `dataModel` прямо в себе —
   это не ошибка модели, и разбивать сообщение на `updateComponents` не нужно.
5. Системное сообщение Hermes **докладывает** инструкцию поверх своего SOUL
   (`ephemeral_system_prompt`), а не заменяет её. Модель слышит и «строй A2UI»,
   и «отвечай кратко, 🌀» — качество генерации надо мерить, а не предполагать.
6. `session_id` в Hermes выводится из системного промпта и первого user-сообщения:
   при смене каталога сессия другая. Поэтому история — из `RunAgentInput.messages`,
   Hermes-сессию адаптер не использует.
7. Ключ Hermes называется `API_SERVER_KEY` (в `~/.hermes/.env`), не `HERMES_API_KEY`.
8. Поток Hermes несёт `tool_calls`, reasoning, status и `__approval__`. Диалога
   approve в MVP нет: пришёл запрос подтверждения — отдаём `RUN_ERROR approval_required`.
9. `deleteSurface` по неизвестному `surfaceId` принимается официальным SDK
   (`a2ui-agent-sdk`) и `@a2ui/web_core@0.18.0`, поэтому replay с `deleteSurface →
   createSurface` безопасен и для свежего клиента. Сервер канонизирует жизненный цикл
   поверхности сам, не полагаясь на память клиента.

## Сессии

Диалог живёт в Hermes: адаптер передаёт `X-Hermes-Session-Id: a2ui-<threadId>`, и Hermes
берёт историю из своего `state.db` (`api_server_openai_routes.py:899`). Практика:

1. Ключ сессии считает сервер: при `A2UI_THREAD_KEY=token` (по умолчанию) это
   `tok-<sha256(токен)>` — один токен = одна сессия Hermes. Клиентский `threadId`
   в этом режиме игнорируется, перезагрузка страницы не создаёт новую сессию.
   `A2UI_THREAD_KEY=client` возвращает прежнюю схему «один `threadId` = одна сессия».
   Реальный ключ приходит в `RUN_STARTED.threadId`.
2. Из тела запроса используется только последнее сообщение; полная история `messages`
   нужна лишь при `A2UI_HERMES_SESSION=0` (тогда сессии нет, история — от клиента).
3. История переживает рестарт адаптера, потому что лежит у Hermes, а не у нас.
4. Побочный эффект: агент пишет в свою долговременную память (`memory/YYYY-MM-DD.md`) —
   эти записи общие для всех потоков и видны другим сессиям. Для показа внешним людям
   нужен отдельный профиль без памяти.
5. При `A2UI_THREAD_KEY=client` каждый новый `threadId` создаёт сессию в Hermes;
   с ключом по токену сессия одна на токен.

## Известные ограничения

- Поддержка только A2UI v1.0 (v0.8/v0.9 не генерируются намеренно).
- `ACTIVITY_DELTA` не поддержан (ТЗ: «если понадобятся»).
- `messageId` без суффиксов вложенных генераций (у middleware — с суффиксами).
- `state`/`context`/`tools` из `RunAgentInput` не используются.

## Границы MVP

Не сделано намеренно: сохранение сессий между рестартами, reattach к потоку,
диалог approve инструментов, несколько каталогов одновременно, персональная
авторизация к Hermes (адаптер ходит одним ключом).

## Тесты

```bash
.venv/bin/python -m pytest -q          # юнит + e2e на моке
```
