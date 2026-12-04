"""Subagent source: the ``subagent_start`` / ``subagent_stop`` hooks record runs in the database.

Hooks run in the process that runs the agent turn, which may not be the process that serves the pane,
so runs are written to the shared database. A run without a stop event counts as finished when its
process is gone or it started more than 12 hours ago, so a restart leaves no stale Running cards.
"""

from __future__ import annotations

import hashlib
import logging
import os
from typing import Any, Callable, Mapping, Optional

from .store import Store

logger = logging.getLogger(__name__)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _child_key(child_session_id: Any, child_subagent_id: Any = None) -> Optional[str]:
    for value in (child_session_id, child_subagent_id):
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    return None


def make_hooks(store_factory: Callable[[], Store], enabled: Callable[[], bool]) -> tuple[Callable[..., None], Callable[..., None]]:
    """``(on_start, on_stop)`` hook callbacks. They never raise: a failure is logged at debug level."""

    def on_start(child_session_id: Any = None, child_subagent_id: Any = None, child_goal: Any = "",
                 child_role: Any = "", parent_session_id: Any = None, **_: Any) -> None:
        try:
            if not enabled():
                return
            key: Optional[str] = _child_key(child_session_id, child_subagent_id)
            if key is None:
                return
            parent: Optional[str] = None
            if isinstance(parent_session_id, str):
                parent = parent_session_id
            goal: str = ""
            if isinstance(child_goal, str):
                goal = child_goal
            role: str = ""
            if isinstance(child_role, str):
                role = child_role
            store_factory().run_started(
                key,
                parent_session_id=parent,
                goal=goal,
                role=role,
                pid=os.getpid(),
            )
        except Exception:
            logger.debug("task-list subagent_start hook failed", exc_info=True)

    def on_stop(child_session_id: Any = None, child_status: Any = None, **_: Any) -> None:
        try:
            if not enabled():
                return
            key: Optional[str] = _child_key(child_session_id)
            if key is None:
                return
            status: Optional[str] = None
            if isinstance(child_status, str):
                status = child_status
            store_factory().run_stopped(key, status=status)
        except Exception:
            logger.debug("task-list subagent_stop hook failed", exc_info=True)

    return on_start, on_stop


class SubagentsSource:
    id: str = "subagents"
    label: str = "Subagents"

    def __init__(self, *, alive: Callable[[int], bool] = pid_alive) -> None:
        self._alive = alive
        self.last_error: str = ""

    def runs(self, store: Store) -> list[dict[str, Any]]:
        return store.active_runs(self._alive)

    def enrich(self, cards: list[dict[str, Any]], runs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for card in cards:
            ref: Optional[Mapping[str, str]] = card.get("worker")
            if not ref or ref.get("source") != "subagents":
                continue
            if any(run["child_id"].startswith(ref["id"]) for run in runs):
                out[card["id"]] = [{"text": "subagent running", "hint": "running"}]
        return out

    def cards(self, runs: list[dict[str, Any]], linked_prefixes: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for run in runs:
            if any(run["child_id"].startswith(prefix) for prefix in linked_prefixes):
                continue
            goal: str = "(no goal)"
            if (run["goal"] or "").strip():
                goal = (run["goal"] or "").strip().splitlines()[0]
            live: str = "subagent running"
            if run["role"]:
                live += f" · {run['role']}"
            out.append({
                "id": "subagent-" + hashlib.sha1(run["child_id"].encode()).hexdigest()[:8],
                "title": f"Subagent: {goal[:180]}",
                "area": "",
                "state": "running",
                "next": "",
                "detail": run["goal"] or "",
                "links": [],
                "live": live,
            })
        return out
