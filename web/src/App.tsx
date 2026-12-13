/**
 * Референс-клиент: AG-UI поверх /awp -> A2UI-рендерер Google.
 *
 * Что делает:
 *  1. шлёт RunAgentInput с каталогом basic v1.0 в forwardedProps;
 *  2. читает SSE и раскладывает события AG-UI:
 *       TEXT_MESSAGE_CONTENT -> текст в лог,
 *       CUSTOM(name="a2ui")  -> processor.processMessages([message]),
 *       RUN_ERROR            -> в лог ошибок;
 *  3. рисует surface через <A2uiSurface>.
 *
 * Это не продуктовый UI, а проверка сервера: минимум кода, видно, что
 * интерфейс реально построился.
 */

import {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {A2uiSurface} from '@a2ui/react';
import {MessageProcessor, type SurfaceModel} from '@a2ui/web_core';
import {basicCatalog, injectBasicCatalogStyles} from '@a2ui/web_core/catalogs/basic/v1';

const CATALOG_ID = 'https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json';
const TOKEN_KEY = 'a2ui_token';

// Модель иногда отвечает чатовой разметкой (её требует системный промпт основного
// агента). Показываем такие блоки нативными сворачиваемыми элементами, а не тегами.
type Segment = {kind: 'text'; text: string} | {kind: 'details'; title: string; body: string};

function parseChatMarkup(text: string): Segment[] {
  const segments: Segment[] = [];
  const re = /<details[^>]*>\s*<summary[^>]*>([\s\S]*?)<\/summary>([\s\S]*?)<\/details>/gi;
  let last = 0;
  let match: RegExpExecArray | null;
  while ((match = re.exec(text)) !== null) {
    const before = text.slice(last, match.index).trim();
    if (before) segments.push({kind: 'text', text: before});
    segments.push({
      kind: 'details',
      title: match[1].replace(/<[^>]+>/g, '').trim(),
      body: match[2].replace(/<\/?(details|summary)[^>]*>/gi, '').trim(),
    });
    last = match.index + match[0].length;
  }
  const rest = text.slice(last).replace(/<\/?(details|summary)[^>]*>/gi, '').trim();
  if (rest) segments.push({kind: 'text', text: rest});
  return segments;
}

injectBasicCatalogStyles();

function newInput(
  threadId: string,
  runId: string,
  text: string,
  action?: unknown,
  replay = false,
  newSurface = false,
) {
  const forwardedProps: Record<string, unknown> = {
    a2uiRendererCapabilities: {
      '1.0': {supportedCatalogIds: [CATALOG_ID], inlineCatalogs: []},
    },
  };
  if (action) forwardedProps.a2uiAction = action;
  if (replay) forwardedProps.a2uiReplay = true;
  if (newSurface) forwardedProps.a2uiNewSurface = true;
  return {
    threadId,
    runId,
    messages: [{id: `msg_${runId}`, role: 'user', content: [{type: 'text', text}]}],
    tools: [],
    context: [],
    state: {},
    forwardedProps,
  };
}

type Screen = {
  id: string;
  question: string;
  text: string;
  messages: unknown[];
  error: string | null;
  status: string;
  done: boolean;
};

const MAX_SCREENS = 50;

/** Поверхности одного экрана: свой обработчик, свой набор surfaces. */
function SurfaceList({processor}: {processor: MessageProcessor<any>}) {
  const [surfaces, setSurfaces] = useState<SurfaceModel<any>[]>(() =>
    Array.from(processor.model.surfacesMap.values()),
  );
  useEffect(() => {
    setSurfaces(Array.from(processor.model.surfacesMap.values()));
    const created = processor.onSurfaceCreated(surface => {
      setSurfaces(prev => [...prev.filter(s => s.id !== surface.id), surface]);
    });
    const deleted = processor.onSurfaceDeleted(id => {
      setSurfaces(prev => prev.filter(s => s.id !== id));
    });
    return () => {
      created.unsubscribe();
      deleted.unsubscribe();
    };
  }, [processor]);
  return (
    <div style={{display: 'grid', gap: 16}}>
      {surfaces.map(surface => (
        <A2uiSurface key={surface.id} surface={surface} />
      ))}
    </div>
  );
}

export function App() {
  const threadId = useRef(`thr_${crypto.randomUUID().slice(0, 8)}`);
  const [token, setToken] = useState(() => localStorage.getItem(TOKEN_KEY) || '');
  const [tokenInput, setTokenInput] = useState('');
  const [loginError, setLoginError] = useState('');
  const [prompt, setPrompt] = useState('');
  const [screens, setScreens] = useState<Screen[]>([]);
  const [viewIndex, setViewIndex] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [thread, setThread] = useState(threadId.current);
  const processors = useRef(new Map<string, MessageProcessor<any>>());
  const sendRef = useRef<((text: string, action?: unknown) => Promise<void>) | null>(null);

  const processorFor = useCallback((id: string) => {
    let processor = processors.current.get(id);
    if (!processor) {
      processor = new MessageProcessor([basicCatalog as any], action => {
        // Клик в виджете: отправляем действие новым run-ом.
        void sendRef.current?.('', action);
      });
      processors.current.set(id, processor);
    }
    return processor;
  }, []);

  // Модель может обновлять поверхность, созданную в прошлом ответе: на новом экране
  // её ещё нет. Тогда обновление превращаем в создание — иначе рендерер ругается
  // «Surface not found».
  const applyA2ui = useCallback((processor: MessageProcessor<any>, message: any) => {
    const update = message?.updateComponents;
    const data = message?.updateDataModel;
    const target = update?.surfaceId || data?.surfaceId;
    const exists = target ? processor.model.surfacesMap.has(target) : true;
    try {
      if (update && !exists) {
        processor.processMessages([
          {
            version: message.version,
            createSurface: {
              surfaceId: update.surfaceId,
              catalogId: CATALOG_ID,
              components: update.components,
            },
          },
        ]);
        return;
      }
      if (data && !exists) return; // данным некуда лечь — поверхность не создана
      processor.processMessages([message]);
    } catch (err) {
      console.warn('A2UI-сообщение отклонено рендерером', message, err);
    }
  }, []);

  const patchScreen = useCallback((id: string, patch: (screen: Screen) => Screen) => {
    setScreens(prev => prev.map(screen => (screen.id === id ? patch(screen) : screen)));
  }, []);

  const send = useCallback(
    async (message: string, action?: unknown) => {
      if (!token) return;
      if (!action) setPrompt('');
      const screenId = crypto.randomUUID().slice(0, 8);
      const liveProcessor = processorFor(screenId);
      // Каждый экран начинается с текущего состояния интерфейса: сервер присылает
      // сохранённые сообщения (createSurface) заново, и модель обновляет уже
      // существующие поверхности. Прошлые экраны не меняются — у них свой обработчик.
      const replay = true;
      const newSurface = false;
      setScreens(prev => [
        ...prev.slice(-(MAX_SCREENS - 1)),
        {
          id: screenId,
          question: message || (action ? 'действие в интерфейсе' : ''),
          text: '',
          messages: [],
          error: null,
          status: 'думаю…',
          done: false,
        },
      ]);
      setViewIndex(null);
      setBusy(true);
      const runId = crypto.randomUUID().slice(0, 8);
      const body = newInput(threadId.current, runId, message, action, replay, newSurface);
      try {
        const response = await fetch('/awp', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Accept: 'text/event-stream',
            ...(token ? {Authorization: `Bearer ${token}`} : {}),
          },
          body: JSON.stringify(body),
        });
        if (response.status === 401) {
          localStorage.removeItem(TOKEN_KEY);
          setToken('');
          setLoginError('токен не принят — введите заново');
          throw new Error('токен не принят — введите заново');
        }
        if (!response.ok || !response.body) {
          throw new Error(`${response.status} ${await response.text()}`);
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let collected = '';
        while (true) {
          const {value, done} = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, {stream: true});
          let index: number;
          while ((index = buffer.indexOf('\n\n')) !== -1) {
            const frame = buffer.slice(0, index);
            buffer = buffer.slice(index + 2);
            const line = frame.split('\n').find(l => l.startsWith('data:'));
            if (!line) continue;
            const event = JSON.parse(line.slice(5).trim());
            switch (event.type) {
              case 'RUN_STARTED':
                if (event.threadId) setThread(event.threadId);
                break;
              case 'TEXT_MESSAGE_CONTENT':
                collected += event.delta || '';
                patchScreen(screenId, s => ({...s, text: collected}));
                break;
              case 'ACTIVITY_SNAPSHOT': {
                // Поверхности A2UI: activityType="a2ui-surface",
                // content.a2ui_operations — массив операций в порядке применения.
                if (event.activityType !== 'a2ui-surface') break;
                const operations = event.content?.a2ui_operations;
                if (!Array.isArray(operations)) break;
                for (const operation of operations) {
                  applyA2ui(liveProcessor, operation);
                  patchScreen(screenId, s => ({...s, messages: [...s.messages, operation]}));
                }
                break;
              }
              case 'CUSTOM':
                if (event.name === 'tool_progress') {
                  const progress = event.value || {};
                  patchScreen(screenId, s => ({
                    ...s,
                    status:
                      progress.status === 'completed'
                        ? 'думаю…'
                        : `${progress.emoji || ''} ${progress.tool}: ${progress.label || ''}`.trim(),
                  }));
                } else if (event.name === 'status') {
                  const payload = event.value || {};
                  patchScreen(screenId, s => ({
                    ...s,
                    status: payload.text || payload.message || 'работаю…',
                  }));
                } else if (event.name === 'retry') {
                  patchScreen(screenId, s => ({...s, status: 'пересобираю интерфейс…'}));
                } else if (event.name === 'a2ui_reset') {
                  for (const surface of Array.from(liveProcessor.model.surfacesMap.keys())) {
                    liveProcessor.model.deleteSurface(surface);
                  }
                  patchScreen(screenId, s => ({...s, messages: []}));
                } else if (event.name === 'a2ui_error') {
                  patchScreen(screenId, s => ({
                    ...s,
                    error: `Блок интерфейса не прошёл валидацию: ${
                      event.value?.message || 'ошибка схемы'
                    }. Данные — текстом ниже.`,
                  }));
                }
                break;
              case 'RUN_ERROR':
                patchScreen(screenId, s => ({...s, error: `${event.code}: ${event.message}`}));
                break;
              default:
                break;
            }
          }
        }
      } catch (err) {
        patchScreen(screenId, s => ({
          ...s,
          error: err instanceof Error ? err.message : String(err),
        }));
      } finally {
        patchScreen(screenId, s => ({...s, done: true, status: ''}));
        setBusy(false);
      }
    },
    [applyA2ui, patchScreen, processorFor, screens.length, token],
  );

  useEffect(() => {
    sendRef.current = send;
  }, [send]);

  if (!token) {
    return (
      <div style={{fontFamily: 'system-ui, sans-serif', maxWidth: 420, margin: '12vh auto', padding: 24}}>
        <h1 style={{fontSize: 20, marginBottom: 4}}>A2UI reference client</h1>
        <p style={{color: '#666', marginTop: 0, fontSize: 13}}>
          Введите токен доступа — его выдаёт владелец демо. Токен хранится в браузере и уходит
          только на этот сервер.
        </p>
        <form
          onSubmit={event => {
            event.preventDefault();
            const value = tokenInput.trim();
            if (!value) return;
            if (!/^[\x21-\x7E]+$/.test(value)) {
              setLoginError('токен — латинские буквы, цифры и символы без пробелов');
              return;
            }
            localStorage.setItem(TOKEN_KEY, value);
            setToken(value);
            setTokenInput('');
            setLoginError('');
          }}
          style={{display: 'flex', gap: 8}}
        >
          <input
            type="password"
            value={tokenInput}
            onChange={event => setTokenInput(event.target.value)}
            placeholder="токен"
            autoFocus
            style={{flex: 1, padding: 10, fontSize: 14, border: '1px solid #ccc', borderRadius: 8}}
          />
          <button type="submit" style={{padding: '10px 18px', borderRadius: 8}}>
            Войти
          </button>
        </form>
        {loginError && (
          <pre style={{background: '#fee', color: '#900', padding: 10, borderRadius: 8, whiteSpace: 'pre-wrap'}}>
            {loginError}
          </pre>
        )}
      </div>
    );
  }

  const liveIndex = screens.length - 1;
  const currentIndex = viewIndex === null ? liveIndex : Math.min(viewIndex, liveIndex);
  const current = screens[currentIndex];
  const isLive = currentIndex === liveIndex;

  const goBack = () => {
    if (currentIndex > 0) setViewIndex(currentIndex - 1);
  };
  const goForward = () => {
    if (currentIndex < liveIndex) {
      const next = currentIndex + 1;
      setViewIndex(next === liveIndex ? null : next);
    }
  };

  return (
    <div style={{fontFamily: 'system-ui, sans-serif', maxWidth: 860, margin: '0 auto', padding: 24}}>
      <h1 style={{fontSize: 20, marginBottom: 4}}>A2UI reference client</h1>
      <p style={{color: '#666', marginTop: 0, fontSize: 13}}>
        thread {thread} · каталог basic v1.0 · экран {screens.length ? currentIndex + 1 : 0} из{' '}
        {screens.length} ·{' '}
        <a
          href="#"
          onClick={event => {
            event.preventDefault();
            localStorage.removeItem(TOKEN_KEY);
            setToken('');
          }}
          style={{color: '#666'}}
        >
          сменить токен
        </a>
      </p>

      <div style={{display: 'flex', gap: 8, marginBottom: 12}}>
        <button
          onClick={goBack}
          disabled={currentIndex <= 0 || !screens.length}
          style={{padding: '6px 12px'}}
        >
          ← назад
        </button>
        <button
          onClick={goForward}
          disabled={!screens.length || currentIndex >= liveIndex}
          style={{padding: '6px 12px'}}
        >
          вперёд →
        </button>
        {!isLive && (
          <button onClick={() => setViewIndex(null)} style={{padding: '6px 12px'}}>
            к текущему
          </button>
        )}
      </div>

      <form
        onSubmit={event => {
          event.preventDefault();
          if (prompt.trim()) void send(prompt.trim());
        }}
        style={{display: 'flex', gap: 8}}
      >
        <input
          value={prompt}
          onChange={event => setPrompt(event.target.value)}
          placeholder="Например: карточка поля — пшеница, 120 га, всхожесть 87%"
          style={{flex: 1, padding: 10, fontSize: 14, border: '1px solid #ccc', borderRadius: 8}}
        />
        <button type="submit" disabled={busy} style={{padding: '10px 18px', borderRadius: 8}}>
          {busy ? '…' : 'Отправить'}
        </button>
      </form>
      {current && (
        <section style={{marginTop: 16}}>
          {current.question && (
            <div
              style={{
                background: '#f1f5f9',
                borderRadius: 8,
                padding: '8px 12px',
                marginBottom: 12,
                fontSize: 14,
              }}
            >
              <b>Вопрос:</b> {current.question}
            </div>
          )}
          {current.error && (
            <pre
              style={{
                background: '#fee',
                color: '#900',
                padding: 10,
                borderRadius: 8,
                whiteSpace: 'pre-wrap',
              }}
            >
              {current.error}
            </pre>
          )}
          {current.status && <div style={{color: '#666', fontSize: 13}}>{current.status}</div>}
          {current.text &&
            parseChatMarkup(current.text).map((segment, index) =>
              segment.kind === 'details' ? (
                <details
                  key={index}
                  style={{
                    margin: '8px 0',
                    border: '1px solid #e3e3e3',
                    borderRadius: 8,
                    padding: '6px 10px',
                  }}
                >
                  <summary style={{cursor: 'pointer', fontWeight: 600}}>{segment.title}</summary>
                  <div style={{whiteSpace: 'pre-wrap', marginTop: 6}}>{segment.body}</div>
                </details>
              ) : (
                <p key={index} style={{whiteSpace: 'pre-wrap'}}>
                  {segment.text}
                </p>
              ),
            )}
          <SurfaceList processor={processorFor(current.id)} />
        </section>
      )}
    </div>
  );
}
