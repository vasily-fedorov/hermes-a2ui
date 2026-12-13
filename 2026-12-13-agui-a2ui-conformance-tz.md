# ТЗ: привести AG-UI-сервер к стандартному виду для рендеринга A2UI

Дата: 2026-12-13. Получатель: команда агента `a2ui-demo.tun.memonik.ru` (эндпоинт `/awp`).
Отправитель: команда Chrome-расширения «A2UI Browser Viewer».

## 1. Задача

Сервер работает по AG-UI и отдаёт корректные A2UI v1.0-сообщения, но транспортный
формат поверхностей и действий отклоняется от стандарта. Из-за этого поверхности
рендерятся только клиентами, написанными специально под этот сервер. Требуется
привести транспорт к стандарту, не меняя A2UI-полезную нагрузку.

Четыре обязательных изменения (детали в §4):

- **R1** — поверхности отдавать событием `ACTIVITY_SNAPSHOT` вместо `CUSTOM`;
  переключение **одномоментное, без переходного периода** — старые `CUSTOM`-события
  прекращаются сразу;
- **R2** — действие принимать в `forwardedProps.a2uiAction.userAction`, сохранив
  текущую плоскую форму как legacy;
- **R3** — capabilities принимать по любому из двух ключей и не требовать оба;
- **R4** — текстовые ответы отдавать штатными `TEXT_MESSAGE_*` событиями и не
  заворачивать A2UI JSON в текст.

**Критерий выполнения**: Т1–Т4 и Т6 из §5 проходят; Т5 подтверждает, что приём
действия не сломан. Пока Т6 не проходит (в потоке есть `CUSTOM`), переключение
не завершено, даже если `ACTIVITY_SNAPSHOT` уже отправляется.

## 2. Что уже соответствует стандарту (менять не нужно)

Проверено не на глаз: ответ сервера прогнан через официальные схемы из
`@a2ui/web_core@0.18.0`.

- Сообщения `createSurface`, `updateComponents`, `updateDataModel`, `deleteSurface`
  валидны по `AgentToRendererMessageSchema` (спецификация A2UI v1.0).
- Все 12 компонентов поверхности `order_form` валидны по zod-схемам официального
  каталога v1.0, включая `@path`, `@checks`, `@call`, `variant`.
- `catalogId` совпадает с официальным:
  `https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json`.
- `RUN_STARTED` / `RUN_FINISHED` содержат `threadId` и `runId` — как требует схема
  `RunStartedEventSchema`.
- Повторный показ поверхности начинается с `deleteSurface` для того же `surfaceId` —
  корректный жизненный цикл.
- `TEXT_MESSAGE_START` / `TEXT_MESSAGE_CONTENT` / `TEXT_MESSAGE_END` с `messageId`
  корректны и используются правильно.

**Вывод: A2UI-слой у сервера качественный.** Ниже речь только о транспорте.

## 3. Нормативная база, на которую опираются требования

1. **AG-UI Protocol** — официальные схемы событий из пакета `@ag-ui/core` (проверено
   на версии `1.0.5`). В нём `CUSTOM` описан так: «The protocol's extension point for
   an application's own events. Anything a consumer does with one is outside the
   protocol». А `ACTIVITY_SNAPSHOT` — «Reports structured progress that is not
   conversation content, such as a step a UI renders as its own widget».
2. **A2UI v1.0** — `specification/v1_0/docs/a2ui_protocol.md`, раздел
   «Transport bindings». Спецификация прямо называет AG-UI **стандартной привязкой**
   A2UI: «**[AG-UI] is the standard transport binding for Agent-to-User Interaction**».
   Там же есть привязки к A2A и MCP.
3. **Отсутствие нормативного деталей для AG-UI** — важная оговорка. Для A2A и MCP
   в репозитории спецификации есть отдельные документы
   (`specification/v1_0/extensions/a2a`, `.../mcp`) с точным размещением метаданных.
   Для AG-UI такого документа **нет**: каталог `extensions/` содержит только `a2a` и
   `mcp`. Спецификация A2UI называет AG-UI стандартной привязкой, но не фиксирует,
   каким именно событием передаются A2UI-операции и куда кладутся capabilities, —
   это отдано документации AG-UI.
4. **AG-UI Protocol** — документация и схемы `@ag-ui/core` (проверено на `1.0.5`).
   AG-UI описывает *события*, но не описывает отображение A2UI на них. `CUSTOM`
   определён так: «The protocol's extension point for an application's own events.
   Anything a consumer does with one is outside the protocol». `ACTIVITY_SNAPSHOT` —
   «Reports structured progress that is not conversation content, such as a step a UI
   renders as its own widget».
5. **Де-факто привязка** — референсная реализация `@ag-ui/a2ui-middleware`
   (версия `0.0.16`, CopilotKit), поскольку именно она реализует недостающее звено
   между (2) и (4). Её формат читают готовые рендереры, поэтому конкретика §4
   опирается на неё.

Итог: AG-UI — не «самодельная» привязка, она официально назначена стандартной, но
нормативного описания проводного формата пока нет ни в A2UI, ни в AG-UI. Поэтому
требования §4 опираются на единственную существующую реализацию этой привязки.
Текущий сервер использует `CUSTOM`, то есть формально допустимый AG-UI, но именно
как «своё событие вне протокола»: универсальные потребители его не рендерят.

## 4. Требования

### R1. Поверхности — событием `ACTIVITY_SNAPSHOT` (обязательно)

**Сейчас** сервер отдаёт по одному `CUSTOM` на операцию:

```
data: {"type":"CUSTOM","name":"a2ui","value":{"version":"1.0","createSurface":{"surfaceId":"order_form","catalogId":"https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json","components":["…"]}}}
data: {"type":"CUSTOM","name":"a2ui","value":{"version":"1.0","updateComponents":{"surfaceId":"order_form","components":["…"]}}}
```

**Требуется**: одна activity на поверхность, операции — массивом в её содержимом.

```
data: {"type":"ACTIVITY_SNAPSHOT",
       "messageId":"a2ui-surface-order_form",
       "activityType":"a2ui-surface",
       "content":{"a2ui_operations":[{"version":"1.0","deleteSurface":{"surfaceId":"order_form"}},
                                     {"version":"1.0","createSurface":{"surfaceId":"order_form","catalogId":"https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json","components":["…"]}},
                                     {"version":"1.0","updateDataModel":{"surfaceId":"order_form","path":"/order","value":{"client":"Ромашка"}}}]},
       "replace":true}
```

Строка `"…"` в примерах — сокращение длинного массива компонентов; в реальном ответе
там полный массив объектов.

Правила:

- `type` — ровно `ACTIVITY_SNAPSHOT`; `activityType` — ровно `a2ui-surface`.
- `messageId` — стабильный идентификатор activity поверхности. Референсная реализация
  использует `a2ui-surface-<surfaceId>` с суффиксами для вложенных генераций.
- `content` — объект с ключом `a2ui_operations`, значение — **массив** операций A2UI
  (`createSurface` / `updateComponents` / `updateDataModel` / `deleteSurface`),
  в порядке применения. Одиночный объект вместо массива не допускается.
- `replace: true` — каждая activity заменяет предыдущее содержимое этого `messageId`
  целиком. Инкрементальные изменения (если понадобятся) — отдельным событием
  `ACTIVITY_DELTA` с тем же `messageId`/`activityType` и JSON Patch в `patch`.
- Схема события требует `messageId` (строка), `activityType` (строка) и `content`
  (объект) — все три обязательны.

**Почему нельзя оставить `CUSTOM`**: рендерер по AG-UI-спецификации не обязан
интерпретировать содержимое `CUSTOM`; `ACTIVITY_SNAPSHOT` — штатное место для
«виджета, который UI рисует сам». Клиенты на `@ag-ui/a2ui-middleware` (в том числе
наш рендерер) читают именно `ACTIVITY_SNAPSHOT`.

**Переходного периода нет.** Согласовано: переключение одномоментное. После выката
сервер не отправляет `CUSTOM` с `name: "a2ui"` **вообще** — ни как основной формат, ни
как параллельную копию. Причина: двойная отправка заставляет каждого потребителя
дедуплицировать поверхности по `surfaceId`, а при расхождении содержимого между
`CUSTOM` и `ACTIVITY_SNAPSHOT` поведение становится неопределённым. Один формат,
один источник истины.

Совместимость: рендереры на `@ag-ui/a2ui-middleware` уже читают `ACTIVITY_SNAPSHOT`,
поэтому переключение для них не ломающее. Клиенты, написанные специально под текущий
`CUSTOM`-формат (в том числе наша первая версия), обязаны обновиться — их список
сторона сервера называет до выката.

### R2. Действие — в `a2uiAction.userAction` (обязательно)

**Сейчас** сервер читает плоские поля:

```json
"forwardedProps": {"a2uiAction": {"name": "...", "surfaceId": "...", "sourceComponentId": "...", "context": {}}}
```

**Требуется** каноническая форма — поля внутри `userAction`:

```json
"forwardedProps": {
  "a2uiAction": {
    "userAction": {
      "name": "...",
      "surfaceId": "...",
      "sourceComponentId": "...",
      "timestamp": "...",
      "context": {}
    }
  }
}
```

Правила:

- Читать **сначала** `a2uiAction.userAction`; если его нет — падать на плоские поля
  `a2uiAction` (legacy этого сервера) и логировать такое использование как устаревшее.
- Не требовать `timestamp`: он информативный. Отсутствие `context` трактовать как `{}`.
- Ответ на действие — как сейчас: `RUN_STARTED` → (`TEXT_MESSAGE_*` и/или
  `ACTIVITY_SNAPSHOT`) → `RUN_FINISHED`.

**Почему**: `userAction` — формат референсной реализации `@ag-ui/a2ui-middleware`;
клиенты, собранные по ней, шлют только его. Сейчас такие клиенты получают ответ
«Пустое событие — данных нет. Что нужно сделать с интерфейсом?», то есть
действие теряется.

### R3. Capabilities — принимать по любому ключу (обязательно)

**Сейчас**: если в `forwardedProps` нет одновременно `a2uiRendererCapabilities` и
`a2uiClientCapabilities`, сервер отвечает
`RUN_ERROR` с кодом `no_capabilities` и текстом «В forwardedProps нет
a2uiRendererCapabilities (v1.0) и a2uiClientCapabilities (v0.9)». Если передан только
`a2uiClientCapabilities` с записью `v0.9`, приходит второй отказ: «В capabilities нет
записи для версии 1.0».

**Требуется**:

- Принимать любой из ключей: `forwardedProps.a2uiRendererCapabilities` (канон для
  v1.0, как в A2A-привязке) **или** `forwardedProps.a2uiClientCapabilities`
  (устаревшее имя, встречается у клиентов v0.9).
- Внутри — объект, ключи версий: `"1.0"` и/или `"v0.9"`; значение —
  `{"supportedCatalogIds": ["..."]}`. Наличие записи `"1.0"` — то, что реально нужно
  серверу для генерации v1.0-поверхностей; запись `"v0.9"` игнорировать, но не
  считать ошибкой.
- Отсутствие обоих ключей — **допустимая** ситуация: по спецификации A2UI v1.0
  отсутствие capabilities означает «рендерер не предлагает A2UI в этом ходе».
  Поэтому правильная реакция — обычный текстовый ответ без A2UI-поверхностей, а
  `RUN_ERROR` только если агент не может ответить иначе.
- Если capabilities есть, но без записи `"1.0"` — текстовый ответ без A2UI (как выше),
  а не ошибка.
- Тексты ошибок должны соответствовать фактической проверке: сейчас сообщение
  обещает `a2uiClientCapabilities (v0.9)`, а сервер требует запись `"1.0"`.

**Формат, который шлёт наш клиент** (проверено: проходит `RendererCapabilitiesSchema`
v1.0 и принимается сервером без ошибок):

```json
"forwardedProps": {
  "a2uiRendererCapabilities": {
    "1.0": {"supportedCatalogIds": ["https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"]}
  },
  "a2uiClientCapabilities": {
    "v0.9": {"supportedCatalogIds": ["https://a2ui.org/specification/v0_9/catalogs/basic/catalog.json"]}
  }
}
```

Каталоги разных версий **нельзя** смешивать в одной записи: спецификация v1.0 требует
единую версию в пределах поверхности.

### R4. Текстовые ответы — стандартны, не подавлять их (обязательно)

Текстовый ответ — не отклонение от протокола, а его базовая часть. В AG-UI это
отдельное семейство событий: `TEXT_MESSAGE_START` → `TEXT_MESSAGE_CONTENT*` →
`TEXT_MESSAGE_END` (и сокращённый `TEXT_MESSAGE_CHUNK`); роль — `assistant`, поле
`content` у `AssistantMessage` опционально, потому что ход может состоять только из
tool-call'ов.

A2UI этому не противоречит: A2UI описывает **интерфейс**, а не диалог. Поверхности и
текст сосуществуют в одном ходе — в A2A-привязке текстовые части и `DataPart` с
`mimeType: application/a2ui+json` лежат в одном сообщении, в AG-UI — это разные
семейства событий одного run. Референсный middleware текст не перехватывает, а
пропускает как есть, добавляя только A2UI-активности.

Требуется:

- текстовые ответы отдавать штатными `TEXT_MESSAGE_*` событиями, с `messageId`;
- текст и поверхность в одном ответе допустимы и предпочтительны, когда агент хочет
  что-то пояснить (например, «заказ принят» + обновлённая карточка);
- не заворачивать A2UI JSON в текст. При отсутствии capabilities (R3) правильный
  ответ — обычный текст без поверхностей; текущая обёртка `<a2ui-json>[…]</a2ui-json>`
  в текстовом сообщении не описана ни в A2UI, ни в AG-UI, рендерерами не
  интерпретируется и только засоряет переписку. Её следует убрать.

### R5. Ошибки — только через `RUN_ERROR` (обязательно)

- Любая ошибка обработки запроса после установления SSE-потока — событием
  `RUN_ERROR` с `message` (обязательно) и `code` (машинный код, желательно).
- HTTP-ошибки до открытия потока (401/400/500) — обычным HTTP-статусом и JSON-телом;
  не открывать SSE для ответа об ошибке авторизации.
- Не отдавать `200 OK` с пустым телом на невалидный запрос.

### R6. Транспорт и HTTP (обязательно)

- `POST` на эндпоинт с `Content-Type: application/json` и
  `Accept: text/event-stream` → `200` и `Content-Type: text/event-stream`.
- Тело запроса валидировать по `RunAgentInputSchema` (`@ag-ui/core`): обязательны
  `threadId` (строка), `runId` (строка), `messages` (массив). `state`, `tools`,
  `context`, `forwardedProps` — опциональны.
- `GET` на тот же путь может отдавать 404 — это нормально, но `POST` с валидным телом
  не должен давать 404.
- `threadId` в `RUN_STARTED` может отличаться от присланного (сейчас сервер подменяет
  его на `tok-…`) — это допустимо, но клиент обязан использовать значение из
  `RUN_STARTED`; просьба не менять это поведение без предупреждения.
- CORS: разрешить `Origin: chrome-extension://<id>` (или `*` без credentials) —
  иначе рендерер-расширение не сможет обращаться к серверу напрямую.

### R7. Порядок событий в ответе (обязательно)

```
RUN_STARTED →
  [TEXT_MESSAGE_START → TEXT_MESSAGE_CONTENT* → TEXT_MESSAGE_END]*
  [ACTIVITY_SNAPSHOT | ACTIVITY_DELTA]*
RUN_FINISHED
```

Группы могут идти в любом порядке и чередоваться: текст и активности — независимые
семейства событий одного run (см. R4). Каждая текстовая группа обязана быть закрыта
`TEXT_MESSAGE_END` с тем же `messageId`.

Ошибка — вместо остатка последовательности. Порядок A2UI-операций внутри
`content.a2ui_operations` значим: `deleteSurface` перед повторным `createSurface` того
же `surfaceId` — правильно, так и оставить.

## 5. Приёмочные тесты

Все команды — с токеном из переменной окружения; токен выдаётся отдельно и в
документ не попадает. Ожидаемые ответы — SSE-потоки.

**Т1. Поверхность приходит как `ACTIVITY_SNAPSHOT`.**

```bash
curl -sN -X POST "$A2UI_URL/awp" \
  -H "Authorization: Bearer $A2UI_TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: text/event-stream' \
  -d '{"threadId":"tz-1","runId":"r1","messages":[{"id":"m1","role":"user","content":"Покажи форму заказа"}],"forwardedProps":{"a2uiRendererCapabilities":{"1.0":{"supportedCatalogIds":["https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"]}}}}'
```

Ожидается: есть событие `"type":"ACTIVITY_SNAPSHOT"` с `"activityType":"a2ui-surface"`,
непустым `messageId` и `content.a2ui_operations` **массивом**; `RUN_ERROR`
отсутствует.

**Т2. Действие в канонической форме принимается.**

```bash
curl -sN -X POST "$A2UI_URL/awp" \
  -H "Authorization: Bearer $A2UI_TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: text/event-stream' \
  -d '{"threadId":"tz-1","runId":"r2","messages":[],"forwardedProps":{"a2uiRendererCapabilities":{"1.0":{"supportedCatalogIds":["https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"]}},"a2uiAction":{"userAction":{"name":"order_submit","surfaceId":"order_form","sourceComponentId":"submit_btn","timestamp":"2026-12-13T14:00:00Z","context":{"client":"Ромашка","crop":"Пшеница","area":"100","comment":""}}}}}'
```

Ожидается: текстовый ответ, подтверждающий приём заказа (сейчас на каноническую
форму приходит «Пустое событие — данных нет. Что нужно сделать с интерфейсом?»); `RUN_ERROR`
отсутствует.

**Т3. Только `a2uiClientCapabilities` без ошибки.**

Тот же запрос, что Т1, но `forwardedProps` содержит только
`"a2uiClientCapabilities":{"v0.9":{"supportedCatalogIds":["..."]}}` **или** только
`"1.0"`-запись внутри него.

Ожидается: `RUN_ERROR` с кодом `bad_capabilities` **нет**; либо текстовый ответ без
A2UI, либо поверхность как в Т1 — на усмотрение реализации, но без отказа.

**Т4. Без capabilities — без отказа.**

Тот же запрос, что Т1, но `forwardedProps` пустой.

Ожидается: `RUN_ERROR` с кодом `no_capabilities` **нет**; текстовый ответ
`TEXT_MESSAGE_*` без вложенного A2UI JSON (сейчас текст содержит обёртку
`<a2ui-json>…</a2ui-json>`, см. R4).

**Т5. Плоская форма действия продолжает приниматься.**

Запрос как Т2, но поля действия — прямо в `a2uiAction` (без `userAction`). Ожидается
подтверждение приёма заказа.

Важно: отсутствие переходного периода касается **формата исходящих поверхностей**
(R1). Приём действия — входящий контракт, и его обратная совместимость сохраняется:
старые клиенты продолжают работать, новые шлют `userAction`.

**Т6. `CUSTOM` больше не отправляется.**

Тот же запрос, что Т1. В потоке не должно быть ни одного события
`"type":"CUSTOM"` с `"name":"a2ui"` (и любого другого `CUSTOM` от A2UI-слоя).
`ACTIVITY_SNAPSHOT` при этом присутствует.

Проверка одной строкой — число `CUSTOM` в ответе должно быть нулём:

```bash
curl -sN -X POST "$A2UI_URL/awp" \
  -H "Authorization: Bearer $A2UI_TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: text/event-stream' \
  -d '{"threadId":"tz-6","runId":"r6","messages":[{"id":"m6","role":"user","content":"Покажи форму заказа"}],"forwardedProps":{"a2uiRendererCapabilities":{"1.0":{"supportedCatalogIds":["https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"]}}}}' \
  | grep -c '"type":"CUSTOM"'
```

Ожидается: `0` (и `grep` вернёт код 1 — это нормально для `grep -c` при отсутствии
совпадений). Если вернулось больше нуля — переключение не выполнено.

**Т7. Текст и поверхность в одном ходе.**

Запрос: форма заказа, затем действие `order_submit` (как в Т2).

Ожидается: в одном run присутствуют и `TEXT_MESSAGE_CONTENT` с осмысленным
подтверждением, и (если агент обновляет UI) `ACTIVITY_SNAPSHOT`. Текст не теряется,
`RUN_ERROR` отсутствует.

## 6. Что НЕ требуется

- Реализовывать привязку A2UI к **A2A** — это отдельный транспорт, здесь не нужен.
- Отдавать `/.well-known/agent-card.json` — карточка принадлежит A2A, для AG-UI не
  стандартизована. Полезно для автодетекта в браузере, но это **опционально** и
  выходит за рамки данного ТЗ.
- Поддерживать кастомные каталоги компонентов (`catalogId` вне официального) —
  рендерер их не отрисует; это ограничение рендерера, не сервера.
- Менять A2UI-полезную нагрузку, `catalogId`, состав компонентов, тексты.
- Сохранять `CUSTOM` ради старых клиентов: переходного периода нет, двойная отправка
  не требуется и не допускается.

## 7. Приложение: текущее наблюдение

| Что | Сейчас | Требуется |
|---|---|---|
| Поверхности | `CUSTOM`, `name: "a2ui"`, по событию на операцию | `ACTIVITY_SNAPSHOT`, `activityType: "a2ui-surface"`, операции массивом; `CUSTOM` прекращается сразу, без переходного периода |
| Действие | плоские поля в `a2uiAction` | `a2uiAction.userAction` (плоские — как legacy) |
| Capabilities | требуется наличие обоих ключей и записи `1.0` | любой из ключей; отсутствие — не ошибка |
| Текст ошибки capabilities | обещает `v0.9`, но требует `1.0` | соответствует проверке |
| Текстовые ответы | штатные `TEXT_MESSAGE_*` (32 дельты на действие) | так и оставить; наш рендерер обязан их показывать |
| A2UI JSON в тексте при отсутствии capabilities | обёртка `<a2ui-json>[…]</a2ui-json>` | убрать, оставить обычный текст |
| События ошибок | `RUN_ERROR` с `code` | так и оставить |
| `RUN_STARTED`/`RUN_FINISHED` | `threadId` + `runId` | так и оставить |
| A2UI-сообщения, компоненты, `catalogId` | валидны по официальным схемам | не менять |
