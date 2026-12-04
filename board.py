"""Builds what the pane shows: stored cards with live facts from the sources, plus source cards.

Sources never change the stored state. The shown (effective) state is worked out here:

1. a closed card is not shown;
2. a card with a merged PR shows under Done today;
3. a card whose linked worker or subagent is running shows under Running;
4. otherwise the stored state.
"""

from __future__ import annotations

import datetime
import threading
import time
from typing import Any, Callable, Mapping, Optional

from .settings import area_color, load_settings
from .sources_checklist import ChecklistSource, url_key
from .sources_github import GitHubSource
from .sources_subagents import SubagentsSource
from .sources_workers import WorkersSource
from .store import Store, TaskListError, validate_id

STATE_ORDER: dict[str, int] = {"needs-you": 0, "running": 1, "waiting": 2, "done": 3}


def effective_state(stored_state: str, live: list[Mapping[str, Any]]) -> str:
    hints: set[Any] = {entry.get("hint") for entry in live}
    if "done" in hints:
        return "done"
    if "running" in hints and stored_state != "done":
        return "running"
    return stored_state


def checklist_sources(settings: Mapping[str, Any]) -> list[ChecklistSource]:
    return [ChecklistSource(entry, settings["older_days"]) for entry in settings["checklists"]]


def checklist_for(settings: Mapping[str, Any], card_id: str) -> Optional[ChecklistSource]:
    return next((source for source in checklist_sources(settings) if source.owns(card_id)), None)


def close_card(store: Store, settings: Mapping[str, Any], card_id: Any, outcome: Any, *, note: Any = "",
               actor: str, today: Optional[datetime.date] = None) -> dict[str, Any]:
    """Close a stored card, or tick a checklist line when the id belongs to a checklist."""
    validate_id(card_id)
    if outcome not in ("done", "cancelled"):
        raise TaskListError("invalid_args", "outcome must be done or cancelled")
    source: Optional[ChecklistSource] = checklist_for(settings, card_id)
    if source is not None and store.get(card_id) is None:
        snapshot: dict[str, Any] = source.close(card_id, outcome, today or datetime.date.today())
        changes: dict[str, Any] = {"outcome": outcome, **snapshot}
        if note:
            changes["note"] = str(note)[:500]
        store.record_event(card_id, actor, "close", changes)
        return {"id": card_id, "outcome": outcome, "source": source.id}
    return store.close(card_id, outcome, note=note, actor=actor)


def checklist_rows(settings: Mapping[str, Any], today: datetime.date) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(cards, source statuses) for every configured checklist."""
    rows: list[dict[str, Any]] = []
    statuses: list[dict[str, Any]] = []
    for source in checklist_sources(settings):
        try:
            cards: list[dict[str, Any]] = source.cards(today)
        except (TaskListError, OSError) as exc:
            message: str
            if isinstance(exc, TaskListError):
                message = exc.message
            else:
                message = f"{source.label}: cannot read the file"
            statuses.append({"id": source.id, "label": source.label, "ok": False, "error": message})
            continue
        statuses.append({"id": source.id, "label": source.label, "ok": True})
        for card in cards:
            card["source"] = source.id
            card["label"] = source.label
        rows += cards
    return rows, statuses


class Board:
    """Long-lived builder; keeps the GitHub and worker caches between requests."""

    def __init__(
        self,
        store_factory: Callable[[], Store] = Store,
        *,
        settings_loader: Callable[[], dict[str, Any]] = load_settings,
        github: Optional[GitHubSource] = None,
        workers: Optional[WorkersSource] = None,
        subagents: Optional[SubagentsSource] = None,
        today: Callable[[], datetime.date] = datetime.date.today,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._store_factory: Callable[[], Store] = store_factory
        self._settings_loader = settings_loader
        self._github: Optional[GitHubSource] = github
        self._workers: Optional[WorkersSource] = workers
        self._subagents: SubagentsSource = subagents or SubagentsSource()
        self._today = today
        self._clock = clock
        self._lock = threading.Lock()

    def _github_source(self, settings: Mapping[str, Any]) -> GitHubSource:
        if self._github is None:
            self._github = GitHubSource(settings)
        else:
            self._github.update_settings(settings)
        return self._github

    def _workers_source(self, settings: Mapping[str, Any]) -> WorkersSource:
        if self._workers is None:
            self._workers = WorkersSource(settings)
        else:
            self._workers.update_settings(settings)
        return self._workers

    def build(self) -> dict[str, Any]:
        # One build at a time: concurrent windows wait for one result instead of re-running gh.
        with self._lock:
            return self._build()

    def _build(self) -> dict[str, Any]:
        settings: dict[str, Any] = self._settings_loader()
        store: Store = self._store_factory()
        store.history_days = settings["history_days"]
        today: datetime.date = self._today()
        cards: list[dict[str, Any]] = store.list(include_detail=True)
        live: dict[str, list[dict[str, Any]]] = {card["id"]: [] for card in cards}
        statuses: list[dict[str, Any]] = []
        extra: list[dict[str, Any]] = []

        if settings["github_enabled"] and any("github.com/" in (l.get("url") or "") for c in cards for l in c["links"]):
            github: GitHubSource = self._github_source(settings)
            for card_id, entries in github.enrich(cards).items():
                live[card_id] += entries
            github_status: dict[str, Any] = {"id": github.id, "label": github.label, "ok": not github.last_error}
            if github.last_error:
                github_status["error"] = github.last_error
            statuses.append(github_status)

        if settings["workers"]["enabled"]:
            workers_source: WorkersSource = self._workers_source(settings)
            workers: list[dict[str, str]] = workers_source.snapshot()
            for card_id, entries in workers_source.enrich(cards, workers).items():
                live[card_id] += entries
            linked: set[str] = {entry["worker_id"] for entries in live.values() for entry in entries if "worker_id" in entry}
            extra += [dict(card, source="workers", readonly=True) for card in workers_source.cards(workers, linked)]
            workers_status: dict[str, Any] = {"id": workers_source.id, "label": workers_source.label,
                                              "ok": not workers_source.last_error}
            if workers_source.last_error:
                workers_status["error"] = workers_source.last_error
            statuses.append(workers_status)

        if settings["subagents_enabled"]:
            try:
                runs: list[dict[str, Any]] = self._subagents.runs(store)
            except TaskListError as exc:
                runs = []
                statuses.append({"id": self._subagents.id, "label": self._subagents.label, "ok": False, "error": exc.message})
            for card_id, entries in self._subagents.enrich(cards, runs).items():
                live[card_id] += entries
            prefixes: list[str] = [c["worker"]["id"] for c in cards if c.get("worker") and c["worker"]["source"] == "subagents"]
            extra += [dict(card, source="subagents", readonly=True) for card in self._subagents.cards(runs, prefixes)]

        items: list[dict[str, Any]] = []
        for card in cards:
            entries: list[dict[str, Any]] = live[card["id"]]
            card_color: str = ""
            if card["area"]:
                card_color = area_color(settings, card["area"])
            items.append({
                "id": card["id"],
                "title": card["title"],
                "area": card["area"],
                "area_color": card_color,
                "state": effective_state(card["state"], entries),
                "stored_state": card["state"],
                "next": card["next"],
                "detail": card["detail"],
                "links": [{"label": l["label"], "url": l["url"]} for l in card["links"]],
                "live": " · ".join(entry["text"] for entry in entries),
                "source": "agent",
                "readonly": False,
                "rev": card["rev"],
                "group": "", "date": "", "age_days": None, "older": False,
            })
        items.sort(key=lambda item: (STATE_ORDER.get(item["state"], 9), item["area"].lower()))
        for card in extra:
            extra_color: str = ""
            if card["area"]:
                extra_color = area_color(settings, card["area"])
            card.setdefault("area_color", extra_color)
            card.update(stored_state=card["state"], group="", date="", age_days=None, older=False, rev=0)
            items.append(card)

        rows, checklist_statuses = checklist_rows(settings, today)
        statuses += checklist_statuses
        linked_keys: set[str] = {url_key(link["url"]) for card in cards for link in card["links"]}
        for row in rows:
            if any(url_key(link["url"]) in linked_keys for link in row["links"]):
                continue
            when: str = ""
            if row["age_days"] is not None:
                when = f"since {row['date']} ({row['age_days']}d)"
            elif row["nudge"]:
                when = f"nudge {row['nudge']}"
            row_color: str = ""
            if row["area"]:
                row_color = area_color(settings, row["area"])
            items.append({
                "id": row["id"], "title": row["title"], "area": row["area"],
                "area_color": row_color,
                "state": "open", "stored_state": "open", "next": row["next"], "detail": row["detail"],
                "links": row["links"], "live": " · ".join(x for x in (row["label"], when) if x),
                "source": row["source"], "readonly": False, "rev": 0,
                "group": row["group"], "date": row["date"], "age_days": row["age_days"], "older": row["older"],
            })

        generated_at: float
        if self._clock:
            generated_at = self._clock()
        else:
            generated_at = time.time()
        return {
            "generated_at": generated_at,
            "items": items,
            "sections": [{"id": entry["id"], "label": entry["label"]} for entry in settings["checklists"]],
            "sources": statuses,
            "refresh_seconds": settings["refresh_seconds"],
        }
