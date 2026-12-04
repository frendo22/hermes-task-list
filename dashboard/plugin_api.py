"""Task List backend, mounted at /api/plugins/task-list/.

GET /items returns the open cards with live facts from the enabled sources, the source cards and the
checklist lines, in the shape the desktop pane reads. POST /items/{id}/close {"outcome": "done" |
"cancelled"} closes a stored card or ticks a checklist line.

Hermes imports this file on its own, so the plugin package is loaded from the folder above by path.
Handlers run inside the requested profile's scope, so the store and settings follow that profile.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import APIRouter, HTTPException

PACKAGE_NAME: str = "hermes_task_list_plugin"
STATUS_BY_CODE: dict[str, int] = {
    "invalid_args": 400,
    "read_only_source": 400,
    "not_found": 404,
    "conflict": 409,
    "checklist_changed": 409,
    "store_too_new": 409,
}


def _load_package() -> ModuleType:
    if PACKAGE_NAME in sys.modules:
        return sys.modules[PACKAGE_NAME]
    root: Path = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(PACKAGE_NAME, root / "__init__.py", submodule_search_locations=[str(root)])
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load the task-list package from {root}")
    module: ModuleType = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[PACKAGE_NAME]
        raise
    return module


_pkg: ModuleType = _load_package()
board_module: ModuleType = importlib.import_module(f"{PACKAGE_NAME}.board")
store_module: ModuleType = importlib.import_module(f"{PACKAGE_NAME}.store")
settings_module: ModuleType = importlib.import_module(f"{PACKAGE_NAME}.settings")
tool_module: ModuleType = importlib.import_module(f"{PACKAGE_NAME}.tool")

router = APIRouter()
board = board_module.Board()


def _http_error(exc: Any) -> HTTPException:
    return HTTPException(status_code=STATUS_BY_CODE.get(exc.code, 500), detail=exc.message)


@router.get("/items")
def items() -> dict[str, Any]:
    try:
        return board.build()
    except store_module.TaskListError as exc:
        raise _http_error(exc)


@router.post("/items/{item_id}/close")
def close(item_id: str, body: dict[str, Any]) -> dict[str, Any]:
    outcome: Any = None
    if isinstance(body, dict):
        outcome = body.get("outcome")
    try:
        settings: dict[str, Any] = settings_module.load_settings()
        store: Any = store_module.Store(history_days=settings["history_days"])
        result: dict[str, Any] = board_module.close_card(store, settings, item_id, outcome, actor="pane")
    except store_module.TaskListError as exc:
        raise _http_error(exc)
    tool_module.broadcast_change(item_id)
    return {"ok": True, "id": item_id, "outcome": result["outcome"]}
