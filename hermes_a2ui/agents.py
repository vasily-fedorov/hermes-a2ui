"""Несколько Hermes-агентов за одним адаптером.

Конфиг (YAML или JSON)::

    agents:
      - id: alisa
        url: http://hermes-alisa:8642
        api_key: <ключ API_SERVER_KEY>      # либо env_file с этим ключом
        token: <токен, которым ходит клиент этого агента>
        state_dir: /data/state/alisa        # необязательно
        model: hermes-default               # необязательно
        catalog_path: /path/to/catalog.json # необязательно

Без конфига поведение прежнее: один агент ``default`` из переменных окружения.
Токен клиента однозначно определяет агента — иначе клиент одного агента мог бы
ходить к другому.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from . import hermes_client


@dataclass(frozen=True)
class AgentConfig:
    id: str
    url: str
    token: str = ""
    api_key: str = ""
    env_file: str = ""
    model: str = ""
    catalog_path: str = ""
    state_dir: str = ""
    extra: dict = field(default_factory=dict)

    def resolved_key(self) -> str:
        """Ключ к Hermes API: из конфига или из env-файла (API_SERVER_KEY)."""
        if self.api_key:
            return self.api_key
        if not self.env_file:
            return ""
        try:
            for line in Path(self.env_file).read_text(encoding="utf-8").splitlines():
                if line.startswith("API_SERVER_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            return ""
        return ""

    @property
    def safe_id(self) -> str:
        return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in self.id)[:64]


def _from_env() -> AgentConfig:
    return AgentConfig(
        id="default",
        url=os.environ.get("HERMES_API_URL", hermes_client.DEFAULT_URL),
        token=os.environ.get("A2UI_TOKEN", ""),
        api_key=os.environ.get("HERMES_API_KEY", ""),
        env_file=os.environ.get("HERMES_ENV_FILE", ""),
        model=os.environ.get("A2UI_MODEL", ""),
        catalog_path=os.environ.get("A2UI_CATALOG_PATH", ""),
        state_dir=os.environ.get("A2UI_STATE_DIR", ""),
    )


def load_agents(path: str | None = None) -> dict[str, AgentConfig]:
    """Читает конфиг агентов; без файла — один агент из окружения."""
    if not path:
        agent = _from_env()
        return {agent.id: agent}

    text = Path(path).read_text(encoding="utf-8")
    data = json.loads(text) if path.endswith(".json") else __import__("yaml").safe_load(text)
    if isinstance(data, dict):
        rows = data.get("agents") or []
    else:
        rows = data or []
    if not rows:
        raise ValueError(f"{path}: нет секции agents")

    agents: dict[str, AgentConfig] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("id") or not row.get("url"):
            raise ValueError(f"{path}: у агента обязательны id и url: {row!r}")
        agent = AgentConfig(
            id=str(row["id"]),
            url=str(row["url"]),
            token=str(row.get("token") or ""),
            api_key=str(row.get("api_key") or ""),
            env_file=str(row.get("env_file") or ""),
            model=str(row.get("model") or ""),
            catalog_path=str(row.get("catalog_path") or ""),
            state_dir=str(row.get("state_dir") or ""),
            extra={k: v for k, v in row.items() if k not in {
                "id", "url", "token", "api_key", "env_file", "model", "catalog_path", "state_dir"
            }},
        )
        if agent.id in agents:
            raise ValueError(f"{path}: повторяется id {agent.id!r}")
        agents[agent.id] = agent
    return agents


def agent_for_token(agents: dict[str, AgentConfig], token: str | None) -> AgentConfig | None:
    """Токен клиента → агент.

    Правила: точное совпадение токена; единственный агент с пустым токеном —
    открытый режим (без авторизации); иначе None (403).
    """
    token = token or ""
    for agent in agents.values():
        if agent.token and agent.token == token:
            return agent
    if len(agents) == 1:
        only = next(iter(agents.values()))
        if not only.token:
            return only
    return None
