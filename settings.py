"""Task List settings: ``plugins.entries.task-list.settings`` in the profile's config.yaml, with defaults.

The keys and defaults match ``config_schema`` in plugin.yaml. Values of the wrong type fall back to
the default, so a bad edit in config.yaml never stops the pane or the tool.
"""

from __future__ import annotations

import copy
import logging
import re
from typing import Any, Mapping

logger = logging.getLogger(__name__)

PLUGIN_ID: str = "task-list"
AREA_COLORS: tuple[str, ...] = ("blue", "cyan", "green", "orange", "purple", "red", "yellow")
GITHUB_TOKEN_ENV: str = "TASK_LIST_GITHUB_TOKEN"
CHECKLIST_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,19}")
COLUMN_NAMES: tuple[str, ...] = ("date", "area", "text")

DEFAULTS: dict[str, Any] = {
    "areas": [],
    "older_days": 14,
    "refresh_seconds": 60,
    "history_days": 90,
    "github_enabled": True,
    "github_accounts": [],
    "subagents_enabled": True,
    "checklists": [],
    "workers": {"enabled": False},
    "recheck_enabled": False,
    "recheck_schedule": "every 6h",
    "recheck_model": "",
    "recheck_provider": "",
    "recheck_deliver": "local",
    "recheck_sources": ["cards"],
    "recheck_areas": [],
    "recheck_max_cards": 10,
}

WORKER_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "command": [],
    "id_field": "id",
    "status_field": "status",
    "name_field": "name",
    "running_values": ["running"],
    "area_separator": "",
    "show_unlinked": False,
}


def _raw_settings() -> Mapping[str, Any]:
    from hermes_cli.config import load_config_readonly

    config: Any = load_config_readonly() or {}
    entry: Any = ((config.get("plugins") or {}).get("entries") or {}).get(PLUGIN_ID) or {}
    settings: Any = None
    if isinstance(entry, Mapping):
        settings = entry.get("settings")
    if isinstance(settings, Mapping):
        return settings
    return {}


def _typed(value: Any, default: Any) -> Any:
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        return default
    if isinstance(default, int):
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return default
    if isinstance(default, str):
        if isinstance(value, str):
            return value.strip()
        return default
    if isinstance(default, list):
        if isinstance(value, list):
            return list(value)
        return copy.deepcopy(default)
    if isinstance(default, dict):
        if isinstance(value, Mapping):
            return dict(value)
        return copy.deepcopy(default)
    return default


def _areas(value: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in value:
        if isinstance(item, Mapping) and isinstance(item.get("name"), str) and item["name"].strip():
            color: Any = item.get("color")
            if color not in AREA_COLORS:
                color = ""
            out.append({"name": item["name"].strip(), "color": color})
    return out


def _checklists(value: list[Any]) -> list[dict[str, Any]]:
    """Valid checklist entries ``{id, label, path, area?, columns?, ignore_fields?}``; others are dropped."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping):
            continue
        checklist_id: Any = item.get("id")
        path: Any = item.get("path")
        if not isinstance(checklist_id, str) or not CHECKLIST_ID_RE.fullmatch(checklist_id) or checklist_id in seen:
            continue
        if not isinstance(path, str) or not path.strip():
            continue
        columns: Any = item.get("columns") or ""
        column_list: list[str] = []
        if isinstance(columns, str) and columns:
            column_list = [c.strip() for c in columns.split(",")]
        if column_list and (set(column_list) - set(COLUMN_NAMES) or "text" not in column_list):
            column_list = []
        ignore: list[re.Pattern[str]] = []
        for pattern in item.get("ignore_fields") or []:
            if isinstance(pattern, str):
                try:
                    ignore.append(re.compile(pattern))
                except re.error as exc:
                    logger.warning("task-list: checklist %s: ignoring invalid ignore_fields pattern %r (%s)",
                                   checklist_id, pattern, exc)
        label: Any = item.get("label")
        area: Any = item.get("area")
        seen.add(checklist_id)
        clean_label: str = checklist_id
        if isinstance(label, str) and label.strip():
            clean_label = label.strip()
        clean_area: str = ""
        if isinstance(area, str):
            clean_area = area.strip()
        out.append({
            "id": checklist_id,
            "label": clean_label,
            "path": path.strip(),
            "area": clean_area,
            "columns": column_list,
            "ignore_fields": ignore,
        })
    return out


def _workers(value: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = copy.deepcopy(WORKER_DEFAULTS)
    for key, default in WORKER_DEFAULTS.items():
        if key in value:
            out[key] = _typed(value[key], default)
    command: list[Any] = out["command"]
    if not command or not all(isinstance(part, str) and part for part in command):
        out["command"] = []
        out["enabled"] = False
    out["running_values"] = [str(v) for v in out["running_values"]]
    return out


def load_settings(raw: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Settings with defaults applied and entries checked. ``raw`` is for tests; normally read from config."""
    source: Mapping[str, Any]
    if raw is None:
        source = _raw_settings()
    else:
        source = raw
    out: dict[str, Any] = {}
    for key, default in DEFAULTS.items():
        if key in source:
            out[key] = _typed(source.get(key), default)
        else:
            out[key] = copy.deepcopy(default)
    out["areas"] = _areas(out["areas"])
    out["github_accounts"] = [a for a in out["github_accounts"] if isinstance(a, str) and a.strip()]
    out["checklists"] = _checklists(out["checklists"])
    out["workers"] = _workers(out["workers"])
    out["recheck_sources"] = [s for s in out["recheck_sources"] if isinstance(s, str)]
    out["recheck_areas"] = [a for a in out["recheck_areas"] if isinstance(a, str)]
    out["refresh_seconds"] = max(10, out["refresh_seconds"])
    out["history_days"] = max(1, out["history_days"])
    return out


def area_color(settings: Mapping[str, Any], area: str) -> str:
    for item in settings["areas"]:
        if item["name"].lower() == area.lower():
            return item["color"]
    return ""
