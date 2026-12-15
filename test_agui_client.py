"""Тестовый AG-UI клиент: отправляет RunAgentInput и печатает поток событий.

Проверяет порядок событий и валидность A2UI-операций по нашей схеме:

  RUN_STARTED -> [TEXT_MESSAGE_START -> TEXT_MESSAGE_CONTENT* -> TEXT_MESSAGE_END]
              -> ACTIVITY_SNAPSHOT(activityType="a2ui-surface") с a2ui_operations -> RUN_FINISHED

Код возврата 0 — поток корректен, 1 — нет.

Пример:
  python test_agui_client.py --url http://127.0.0.1:8090/awp \
      --token $A2UI_TOKEN --text "Покажи сводку по полю"
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from typing import Any

import httpx

CATALOG_ID = os.environ.get(
    "A2UI_CATALOG_ID", "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
)


def build_input(
    text: str,
    thread_id: str,
    run_id: str,
    action: dict[str, Any] | None = None,
    *,
    action_nested: bool = True,
) -> dict[str, Any]:
    forwarded: dict[str, Any] = {
        "a2uiRendererCapabilities": {
            "1.0": {
                "supportedCatalogIds": [CATALOG_ID],
                "inlineCatalogs": [],
            }
        }
    }
    if action:
        # Канон — a2uiAction.userAction; плоская форма остаётся для проверки legacy.
        forwarded["a2uiAction"] = {"userAction": action} if action_nested else action
    return {
        "threadId": thread_id,
        "runId": run_id,
        "state": {},
        "messages": [
            {
                "id": f"msg_{uuid.uuid4().hex[:8]}",
                "role": "user",
                "content": [{"type": "text", "text": text}],
            }
        ],
        "tools": [],
        "context": [],
        "forwardedProps": forwarded,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=os.environ.get("A2UI_URL", "http://127.0.0.1:8090/awp"))
    parser.add_argument("--token", default=os.environ.get("A2UI_TOKEN", ""))
    parser.add_argument("--text", default="Покажи сводку по полю")
    parser.add_argument("--thread", default="thr_" + uuid.uuid4().hex[:8])
    parser.add_argument("--action", default="", help="JSON действия виджета")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    action = json.loads(args.action) if args.action else None
    payload = build_input(args.text, args.thread, "run_" + uuid.uuid4().hex[:8], action)
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"

    errors: list[str] = []
    seen: list[str] = []
    text = ""
    a2ui_messages: list[dict[str, Any]] = []
    activities: list[str] = []
    run_started = finished = False
    text_open = False

    with httpx.Client(timeout=httpx.Timeout(300.0, connect=10.0)) as client:
        with client.stream("POST", args.url, json=payload, headers=headers) as response:
            if response.status_code != 200:
                print(f"HTTP {response.status_code}: {response.read().decode('utf-8', 'replace')[:500]}")
                return 1
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[5:].strip())
                kind = event.get("type")
                seen.append(kind)
                if args.verbose:
                    print(json.dumps(event, ensure_ascii=False)[:400])
                if kind == "RUN_STARTED":
                    run_started = True
                elif kind == "TEXT_MESSAGE_START":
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
                    if event.get("activityType") != "a2ui-surface":
                        errors.append(f"activityType={event.get('activityType')}, ожидалось a2ui-surface")
                    message_id = event.get("messageId") or ""
                    if not message_id.startswith("a2ui-surface-"):
                        errors.append(f"messageId={message_id!r}, ожидалось a2ui-surface-<surfaceId>")
                    operations = (event.get("content") or {}).get("a2ui_operations")
                    if not isinstance(operations, list) or not operations:
                        errors.append("content.a2ui_operations не непустой массив")
                    else:
                        activities.append(message_id)
                        a2ui_messages.extend(operations)
                elif kind == "CUSTOM":
                    errors.append(f"CUSTOM запрещён, получено name={event.get('name')!r}")
                elif kind == "RUN_ERROR":
                    errors.append(f"RUN_ERROR {event.get('code')}: {event.get('message')}")
                elif kind == "RUN_FINISHED":
                    finished = True

    if not run_started:
        errors.append("нет RUN_STARTED")
    if seen and seen[0] != "RUN_STARTED":
        errors.append(f"первое событие {seen[0]}, ожидалось RUN_STARTED")
    if not finished:
        errors.append("нет RUN_FINISHED")

    print(f"событий: {len(seen)}; текст: {text.strip()[:200]!r}")
    print(f"activities: {activities}")
    print(f"A2UI-сообщений: {len(a2ui_messages)}; типы: {[list(m.keys() - {'version'}) for m in a2ui_messages]}")
    if a2ui_messages:
        kinds = [next((key for key in message if key != "version"), "") for message in a2ui_messages]
        first_kind = kinds[0]
        if first_kind == "createSurface":
            pass
        elif first_kind == "deleteSurface" and len(kinds) > 1 and kinds[1] == "createSurface":
            pass
        else:
            errors.append(
                f"первое A2UI-сообщение {first_kind!r}, ожидалось createSurface "
                "или deleteSurface -> createSurface"
            )
    if errors:
        print("ОШИБКИ:")
        for error in errors:
            print(" -", error)
        return 1
    print("OK: порядок событий и A2UI-сообщения корректны")
    return 0


if __name__ == "__main__":
    sys.exit(main())
