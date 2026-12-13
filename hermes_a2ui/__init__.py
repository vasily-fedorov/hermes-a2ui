"""AG-UI + A2UI адаптер для Hermes Agent.

Пакет отдаёт HTTP-сервис: вход — ``RunAgentInput`` (AG-UI), выход — SSE с
``TEXT_MESSAGE_*`` и ``ACTIVITY_SNAPSHOT`` (``a2ui-surface`` с операциями A2UI v1.0).

Точка входа CLI — ``hermes_a2ui.cli`` (команда ``hermes-a2ui``).
"""

from __future__ import annotations

__version__ = "0.4.0"

__all__ = ["__version__"]
