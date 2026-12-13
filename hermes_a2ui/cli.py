"""Командная строка адаптера: ``hermes-a2ui serve`` и ``hermes-a2ui check``.

``serve`` поднимает HTTP-сервис (AG-UI на входе, SSE на выходе) и раздаёт
собранный клиент по «/». ``check`` проверяет любой живой endpoint по контракту:
порядок событий, A2UI-операции в ``ACTIVITY_SNAPSHOT``, отсутствие ``CUSTOM``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from typing import Any

DEFAULT_CATALOG = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"


def _serve(args: argparse.Namespace) -> int:
    env = {
        "HERMES_API_URL": args.hermes_url,
        "HERMES_ENV_FILE": args.hermes_env_file,
        "HERMES_API_KEY": args.hermes_api_key,
        "A2UI_TOKEN": args.token,
        "A2UI_AGENTS_FILE": args.agents_file,
        "A2UI_WEB_DIR": args.web_dir,
        "A2UI_STATE_DIR": args.state_dir,
        "A2UI_CATALOG_PATH": args.catalog_path,
        "A2UI_THREAD_KEY": args.thread_key,
        "A2UI_RETRY": args.retry,
        "LOG_LEVEL": args.log_level,
    }
    for key, value in env.items():
        if value:
            os.environ[key] = str(value)

    import uvicorn

    uvicorn.run(
        "hermes_a2ui.server:app",
        host=args.host,
        port=args.port,
        log_level=args.log_level.lower(),
    )
    return 0


def build_input(
    text: str,
    thread_id: str,
    run_id: str,
    catalog_id: str = DEFAULT_CATALOG,
    action: Any = None,
) -> dict[str, Any]:
    forwarded: dict[str, Any] = {
        "a2uiRendererCapabilities": {"1.0": {"supportedCatalogIds": [catalog_id], "inlineCatalogs": []}}
    }
    if action:
        forwarded["a2uiAction"] = {"userAction": action}
    return {
        "threadId": thread_id,
        "runId": run_id,
        "state": {},
        "messages": [{"id": f"msg_{uuid.uuid4().hex[:8]}", "role": "user", "content": [{"type": "text", "text": text}]}],
        "tools": [],
        "context": [],
        "forwardedProps": forwarded,
    }


def _check(args: argparse.Namespace) -> int:
    import httpx

    payload = build_input(args.text, args.thread, "run_" + uuid.uuid4().hex[:8], args.catalog)
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"

    errors: list[str] = []
    seen: list[str] = []
    text = ""
    activities = 0
    operations = 0
    customs = 0
    text_open = False

    with httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
        with client.stream("POST", args.url, json=payload, headers=headers) as response:
            if response.status_code != 200:
                body = response.read().decode("utf-8", "replace")[:300]
                print(f"HTTP {response.status_code}: {body}")
                if response.status_code == 401:
                    print("Подсказка: нужен токен — передай --token или A2UI_TOKEN.")
                return 1
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:].strip())
                kind = event.get("type")
                seen.append(kind)
                if kind == "TEXT_MESSAGE_START":
                    if text_open:
                        errors.append("TEXT_MESSAGE_START дважды без END")
                    text_open = True
                elif kind == "TEXT_MESSAGE_CONTENT":
                    if not text_open:
                        errors.append("TEXT_MESSAGE_CONTENT без START")
                    text += event.get("delta", "")
                elif kind == "TEXT_MESSAGE_END":
                    text_open = False
                elif kind == "ACTIVITY_SNAPSHOT":
                    activities += 1
                    if event.get("activityType") == "a2ui-surface":
                        if not str(event.get("messageId", "")).startswith("a2ui-surface-"):
                            errors.append(f"messageId={event.get('messageId')!r}, ожидалось a2ui-surface-<id>")
                        ops = (event.get("content") or {}).get("a2ui_operations")
                        if not isinstance(ops, list) or not ops:
                            errors.append("content.a2ui_operations не непустой массив")
                        else:
                            operations += len(ops)
                elif kind == "CUSTOM":
                    customs += 1
                    errors.append(f"CUSTOM запрещён, получено name={event.get('name')!r}")
                elif kind == "RUN_ERROR":
                    errors.append(f"RUN_ERROR {event.get('code')}: {event.get('message')}")

    if not seen:
        errors.append("поток пуст")
    elif seen[0] != "RUN_STARTED":
        errors.append(f"первое событие {seen[0]}, ожидалось RUN_STARTED")
    if "RUN_FINISHED" not in seen and not any(s == "RUN_ERROR" for s in seen):
        errors.append("нет RUN_FINISHED")

    print(f"событий: {len(seen)}; текст: {text.strip()[:160]!r}")
    print(f"activity: {activities}; A2UI-операций: {operations}; CUSTOM: {customs}")
    if errors:
        print("ОШИБКИ:")
        for error in errors:
            print(" -", error)
        return 1
    print("OK: контракт AG-UI + A2UI соблюдён")
    return 0


def main(argv: list[str] | None = None) -> int:
    from . import __version__

    parser = argparse.ArgumentParser(prog="hermes-a2ui", description="AG-UI + A2UI адаптер для Hermes Agent")
    parser.add_argument("--version", action="version", version=f"hermes-a2ui {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="запустить сервис")
    serve.add_argument("--host", default=os.environ.get("A2UI_HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8090")))
    serve.add_argument("--token", default=os.environ.get("A2UI_TOKEN", ""), help="Bearer-токен на входе; пусто — без авторизации")
    serve.add_argument(
        "--agents-file",
        default=os.environ.get("A2UI_AGENTS_FILE", ""),
        help="YAML/JSON с несколькими агентами (id, url, api_key|env_file, token)",
    )
    serve.add_argument("--hermes-url", default=os.environ.get("HERMES_API_URL", "http://127.0.0.1:8642"))
    serve.add_argument("--hermes-api-key", default=os.environ.get("HERMES_API_KEY", ""))
    serve.add_argument("--hermes-env-file", default=os.environ.get("HERMES_ENV_FILE", ""), help="файл .env с API_SERVER_KEY")
    serve.add_argument("--web-dir", default=os.environ.get("A2UI_WEB_DIR", ""), help="каталог собранного клиента")
    serve.add_argument("--state-dir", default=os.environ.get("A2UI_STATE_DIR", ""), help="каталог состояния потоков")
    serve.add_argument("--catalog-path", default=os.environ.get("A2UI_CATALOG_PATH", ""))
    serve.add_argument("--thread-key", default=os.environ.get("A2UI_THREAD_KEY", "token"), choices=["token", "client"])
    serve.add_argument("--retry", default=os.environ.get("A2UI_RETRY", "1"), help="1 — автоповтор после отклонённого блока")
    serve.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    serve.set_defaults(func=_serve)

    check = sub.add_parser("check", help="проверить живой endpoint по контракту")
    check.add_argument("--url", default=os.environ.get("A2UI_URL", "http://127.0.0.1:8090/awp"))
    check.add_argument("--token", default=os.environ.get("A2UI_TOKEN", ""))
    check.add_argument("--text", default="Покажи форму заказа")
    check.add_argument("--thread", default="thr_" + uuid.uuid4().hex[:8])
    check.add_argument("--catalog", default=os.environ.get("A2UI_CATALOG_ID", DEFAULT_CATALOG))
    check.set_defaults(func=_check)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
