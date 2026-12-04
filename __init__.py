"""Task List plugin for Hermes: a pane of open work that the agent keeps current.

register() adds the ``task_list`` tool, the subagent hooks, the bundled skills, the ``/task-list``
slash command and the ``hermes task-list`` CLI command. The pane's backend is
``dashboard/plugin_api.py`` and the pane itself is ``desktop/plugin.js``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .recheck import make_handler, setup_parser
from .settings import load_settings
from .sources_subagents import make_hooks
from .store import Store
from .tool import TOOL_NAME, TOOL_SCHEMA, TOOLSET, TaskListTool

# Not resolved: with a symlinked install the recheck launcher keeps pointing at the install path.
PLUGIN_DIR: Path = Path(__file__).absolute().parent
SKILLS: tuple[tuple[str, str], ...] = (
    ("tracking", "Use when work starts, changes state, waits on the user, or finishes. Keep the Task List current."),
    ("recheck", "Procedure for the scheduled Task List recheck job: verify open cards against their links."),
)


def _subagents_enabled() -> bool:
    return bool(load_settings()["subagents_enabled"])


def register(ctx: Any) -> None:
    tool: TaskListTool = TaskListTool(Store)
    ctx.register_tool(TOOL_NAME, TOOLSET, TOOL_SCHEMA, tool, description=TOOL_SCHEMA["description"], emoji="📋")

    on_start, on_stop = make_hooks(Store, _subagents_enabled)
    ctx.register_hook("subagent_start", on_start)
    ctx.register_hook("subagent_stop", on_stop)

    for name, description in SKILLS:
        ctx.register_skill(name, PLUGIN_DIR / "skills" / name / "SKILL.md", description=description)

    def show_list(raw_args: str = "") -> str:
        """``/task-list``: the open cards as a short markdown list, without a model call."""
        reply: dict[str, Any] = json.loads(tool({"action": "list", "format": "chat"}))
        return reply.get("text") or reply.get("error") or "Task List unavailable."

    ctx.register_command("task-list", show_list, description="Show the open Task List cards")
    ctx.register_cli_command(
        "task-list", "Task List plugin commands", setup_parser, make_handler(ctx.set_config, PLUGIN_DIR),
        description="Manage the Task List plugin (scheduled recheck job).",
    )
