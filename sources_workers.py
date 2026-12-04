"""External worker source: a command the user configures prints its workers as JSON.

The command is an argv list from settings (never a shell string) and gets no card data. It must
print a JSON list of objects (or an object with a list under ``workers``/``items``/``data``). A card
whose ``worker`` is ``{source: "workers", id: <id or id prefix>}`` shows the worker's status, and a
running worker moves it to Running. Running workers that no card links can be shown as read-only
cards (``show_unlinked``).
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Mapping, Optional

from .sources_github import run_child
from .store import TaskListError

MAX_WORKERS: int = 500


def _worker_list(data: Any) -> list[Mapping[str, Any]]:
    if isinstance(data, Mapping):
        for key in ("workers", "items", "data", "agents"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        raise TaskListError("source_error", "the worker command did not print a JSON list")
    return [item for item in data[:MAX_WORKERS] if isinstance(item, Mapping)]


class WorkersSource:
    id: str = "workers"
    label: str = "Workers"

    def __init__(
        self,
        settings: Mapping[str, Any],
        *,
        runner: Callable[..., str] = run_child,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._run = runner
        self._clock = clock
        self._cache: Optional[tuple[float, tuple[str, ...], list[dict[str, str]]]] = None
        self.last_error: str = ""
        self.update_settings(settings)

    def update_settings(self, settings: Mapping[str, Any]) -> None:
        self.config: dict[str, Any] = dict(settings["workers"])
        self.ttl: int = settings["refresh_seconds"]

    def workers(self) -> list[dict[str, str]]:
        """``[{id, status, name}]`` from the command, cached for ``refresh_seconds``."""
        command: tuple[str, ...] = tuple(self.config["command"])
        now: float = self._clock()
        if self._cache and self._cache[1] == command and now - self._cache[0] < self.ttl:
            return self._cache[2]
        try:
            data: Any = json.loads(self._run(list(command)) or "[]")
        except ValueError as exc:
            raise TaskListError("source_error", "the worker command did not print JSON") from exc
        out: list[dict[str, str]] = []
        for item in _worker_list(data):
            worker_id: Any = item.get(self.config["id_field"])
            if not isinstance(worker_id, (str, int)) or not str(worker_id):
                continue
            out.append({
                "id": str(worker_id),
                "status": str(item.get(self.config["status_field"]) or ""),
                "name": str(item.get(self.config["name_field"]) or ""),
            })
        self._cache = (now, command, out)
        return out

    def _running(self, worker: Mapping[str, str]) -> bool:
        return worker["status"] in self.config["running_values"]

    def snapshot(self) -> list[dict[str, str]]:
        """The worker list, or ``[]`` with ``last_error`` set when the command fails."""
        try:
            workers: list[dict[str, str]] = self.workers()
        except TaskListError as exc:
            self.last_error = exc.message
            return []
        self.last_error = ""
        return workers

    def enrich(self, cards: list[dict[str, Any]], workers: list[dict[str, str]]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for card in cards:
            ref: Optional[Mapping[str, str]] = card.get("worker")
            if not ref or ref.get("source") != "workers":
                continue
            match: Optional[dict[str, str]] = next((w for w in workers if w["id"].startswith(ref["id"])), None)
            if match is None:
                out[card["id"]] = [{"text": "worker not found", "hint": None}]
                continue
            hint: Optional[str] = None
            if self._running(match):
                hint = "running"
            out[card["id"]] = [{
                "text": f"worker {match['status'] or 'unknown'}",
                "hint": hint,
                "worker_id": match["id"],
            }]
        return out

    def cards(self, workers: list[dict[str, str]], linked_ids: set[str]) -> list[dict[str, Any]]:
        """Read-only cards for running workers that no card links (only with ``show_unlinked``)."""
        if not self.config["show_unlinked"]:
            return []
        separator: str = self.config["area_separator"]
        out: list[dict[str, Any]] = []
        for worker in workers:
            if not self._running(worker) or worker["id"] in linked_ids:
                continue
            name: str = worker["name"] or worker["id"]
            area: str = ""
            if separator and separator in name:
                area, name = (part.strip() for part in name.split(separator, 1))
            out.append({
                "id": "worker-" + re.sub(r"[^a-z0-9-]", "", worker["id"].lower())[:24],
                "title": name[:200],
                "area": area[:40],
                "state": "running",
                "next": "",
                "detail": "",
                "links": [],
                "live": f"worker running · {worker['id'][:8]}",
            })
        return out
