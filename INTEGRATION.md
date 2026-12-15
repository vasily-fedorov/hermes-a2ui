# Как подключить свой клиент

Сервер не знает, кто его клиент: любой HTTP-клиент, который умеет POST + читать SSE,
получает тот же протокол. Контракт — AG-UI (`RunAgentInput` на вход, события на выход)
плюс A2UI v1.0 в событии `ACTIVITY_SNAPSHOT` (`activityType: "a2ui-surface"`).
Рендерер может быть любой: React, Lit, Angular, Flutter или своя отрисовка —
ему нужны только операции A2UI из `content.a2ui_operations`.

## 1. Транспорт

```
POST https://<host>/awp
Authorization: Bearer <A2UI_TOKEN>
Content-Type: application/json
Accept: text/event-stream
```

Ответ — `text/event-stream`. Строки `:` (например `: ping`) — keepalive, их можно
игнорировать. Тело запроса — `RunAgentInput`:

```json
{
  "threadId": "thr_1",
  "runId": "run_1",
  "messages": [
    {"id": "m1", "role": "user", "content": [{"type": "text", "text": "покажи карточку поля"}]}
  ],
  "state": {},
  "context": [],
  "tools": [],
  "forwardedProps": {
    "a2uiRendererCapabilities": {
      "1.0": {
        "supportedCatalogIds": ["https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"],
        "inlineCatalogs": []
      }
    }
  }
}
```

`threadId` — идентификатор диалога: состояние поверхностей и история привязаны к нему.
`runId` — идентификатор одного запуска, любой уникальный.

### Свой каталог компонентов

Если рисуете не basic-набор, пришлите каталог в `inlineCatalogs` (документ каталога
целиком, тот же формат, что в `catalogs/basic_v1.json`) и его `catalogId` в
`supportedCatalogIds`. Сервер стартует с `accepts_inline_catalogs=True`, модель получит
схему именно вашего каталога, валидация пойдёт по ней же.

## 2. События

| Событие | Что делать клиенту |
|---|---|
| `RUN_STARTED` | создать сообщение ассистента, запомнить `threadId`/`runId` |
| `TEXT_MESSAGE_START` / `TEXT_MESSAGE_CONTENT{delta}` / `TEXT_MESSAGE_END` | копить и показывать текст |
| `ACTIVITY_SNAPSHOT{messageId, activityType:"a2ui-surface", content:{a2ui_operations:[…]}, replace:true}` | применить операции A2UI по порядку; `replace: true` — новое содержимое этой activity заменяет прежнее |
| `ACTIVITY_SNAPSHOT{activityType:"hermes-progress", content:{tool,label,status}}` | показать, чем занят агент |
| `ACTIVITY_SNAPSHOT{activityType:"hermes-status", content:{text}}` | служебный статус Hermes |
| `TOOL_CALL_START/ARGS/END` | обычные вызовы инструментов |
| `RUN_FINISHED` | закрыть сообщение |
| `RUN_ERROR{code,message}` | показать ошибку после открытия SSE: `a2ui_invalid_block`, `approval_required`, `hermes_401` |

Невалидный JSON или `RunAgentInput` — HTTP 400 JSON `{"error": ...}` до открытия SSE;
неверный `Content-Type` — 415 JSON, недопустимый `Accept` — 406 JSON (тоже до SSE).

`CUSTOM` не отправляется. Восстановление поверхностей после перезагрузки — `deleteSurface`
→ `createSurface` (и далее обновления) в `ACTIVITY_SNAPSHOT` (`replace: true`), отдельного
сигнала «очисти всё» нет; `deleteSurface` по неизвестному `surfaceId` допустим для
свежего клиента.

`messageId` activity стабилен для поверхности (`a2ui-surface-<surfaceId>`), поэтому
обновления одной поверхности приходят под одним и тем же `messageId`.

Отсутствие capabilities — не ошибка: сервер ответит обычным текстом без A2UI.

## 3. Действие пользователя (клик в виджете)

Виджет возвращает действие. Каноническая форма (как в `@ag-ui/a2ui-middleware`):

```json
"forwardedProps": {
  "a2uiRendererCapabilities": { "1.0": { "supportedCatalogIds": ["..."] } },
  "a2uiAction": {
    "userAction": {
      "name": "open_field",
      "surfaceId": "main",
      "sourceComponentId": "btn_1",
      "timestamp": "2026-12-13T14:00:00Z",
      "context": {"fieldId": "..."}
    }
  }
}
```

Плоская форма (`"a2uiAction": {"name": ..., "surfaceId": ...}`) тоже работает —
это legacy, сервер пишет в лог предупреждение. `timestamp` необязателен.

`messages` можно оставить прежними — сервер добавит действие отдельной репликой.

## 4. Минимальный клиент (TypeScript, без фреймворка)

```ts
const CATALOG = 'https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json';

async function run(threadId: string, text: string, action?: unknown) {
  const res = await fetch('/awp', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({
      threadId, runId: crypto.randomUUID(),
      messages: [{id: crypto.randomUUID(), role: 'user', content: [{type: 'text', text}]}],
      forwardedProps: {
        a2uiRendererCapabilities: {'1.0': {supportedCatalogIds: [CATALOG], inlineCatalogs: []}},
        ...(action ? {a2uiAction: action} : {}),
      },
    }),
  });
  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const {value, done} = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, {stream: true});
    let i;
    while ((i = buffer.indexOf('\n\n')) !== -1) {
      const frame = buffer.slice(0, i);
      buffer = buffer.slice(i + 2);
      const line = frame.split('\n').find(l => l.startsWith('data:'));
      if (!line) continue;
      const event = JSON.parse(line.slice(5));
      if (event.type === 'TEXT_MESSAGE_CONTENT') appendText(event.delta);
      else if (event.type === 'ACTIVITY_SNAPSHOT' && event.activityType === 'a2ui-surface')
        a2ui.processMessages(event.content.a2ui_operations);
      else if (event.type === 'RUN_ERROR') showError(event.code, event.message);
    }
  }
}
```

`a2ui` здесь — `MessageProcessor` из `@a2ui/web_core` с каталогом
`@a2ui/web_core/catalogs/basic/v1`. Полный рабочий пример — `web/src/App.tsx`.

## 5. Python-клиент для проверки

```python
import json, httpx

body = {"threadId": "t1", "runId": "r1",
        "messages": [{"id": "m1", "role": "user", "content": "покажи карточку"}],
        "forwardedProps": {"a2uiRendererCapabilities": {"1.0": {"supportedCatalogIds": [CATALOG]}}}}
with httpx.stream("POST", "http://127.0.0.1:8090/awp", json=body,
                  headers={"Authorization": f"Bearer {token}"}) as r:
    for line in r.iter_lines():
        if line.startswith("data:"):
            print(json.loads(line[5:]))
```

Готовый скрипт с проверкой порядка событий — `test_agui_client.py`.

## 6. Что важно знать

1. **Один запуск на поток.** Запросы к Hermes сериализуются: второй `POST` с тем же
   `threadId` ждёт завершения первого.
2. **Состояние поверхностей** живёт в памяти сервера и в `A2UI_STATE_DIR` (до 200 операций
   на поток, до 300 потоков, 14 дней); после рестарта клиент получает в
   `ACTIVITY_SNAPSHOT` массив `deleteSurface → createSurface → updates`. На повторный
   запрос того же `threadId` — то же самое: одна activity на поверхность, `replace: true`.
3. **История** — в сессии Hermes. По умолчанию ключ считается по токену: все клиенты
   с одним токеном попадают в один диалог, перезагрузка страницы его не сбрасывает.
   Реальный ключ приходит в `RUN_STARTED.threadId`. Из тела берётся только последнее
   сообщение; `A2UI_THREAD_KEY=client` — если нужна сессия на каждый `threadId`.
   Чтобы вернуть поверхности после перезагрузки страницы, клиент шлёт
   `forwardedProps.a2uiReplay: true` — сервер заново отдаст сохранённые поверхности
   в `ACTIVITY_SNAPSHOT` (`deleteSurface → createSurface → updates`, без отдельных
   сообщений очистки).
4. **Несколько агентов.** Один процесс обслуживает N Hermes-агентов по `agents.yaml`
   (у каждого `id`, `url`, `api_key`/`env_file` и `token`). Токен клиента определяет
   агента: неизвестный/чужой токен — 401, чужой путь `/a/<id>/…` — 403. Без
   `--agents-file` — прежний одиночный режим с одним `A2UI_TOKEN`.
5. **Таймауты.** Тишина до 8 секунд закрывается `: ping`; долгие инструменты дают
   `tool_progress`, а не разрыв.
