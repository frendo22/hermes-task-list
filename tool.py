"""The ``task_list`` agent tool: one tool with an ``action`` field."""

from __future__ import annotations

import datetime
import json
import logging
from typing import Any, Callable, Mapping, Optional

from .board import STATE_ORDER, checklist_for, checklist_rows, close_card
from .settings import load_settings
from .store import STATE_ALIASES, STATES, Store, TaskListError, normalize_state, validate_id, validate_link

logger = logging.getLogger(__name__)

TOOL_NAME: str = "task_list"
TOOLSET: str = "task_list"
ACTIONS: tuple[str, ...] = ("add", "update", "set_state", "set_detail", "link", "close", "list")
CHAT_SECTIONS: tuple[tuple[str, str], ...] = (
    ("needs-you", "Needs you"), ("running", "Running"), ("waiting", "Waiting on others"),
)

TOOL_SCHEMA: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Keep the user's Task List current (a pane of open work; also readable in chat with "
        "action='list', format='chat'). Add a card when work starts that outlasts this turn, a worker or "
        "subagent is dispatched, you wait on someone, or the user must decide. Change the card in the same "
        "turn as the change. Put any draft waiting for approval in 'detail' word for word. Keep 'next' to "
        "one line: the next concrete step and who owns it. Close with outcome done or cancelled. "
        "States: needs-you (the user must act), running, waiting (on someone else), done."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS), "description": "What to do."},
            "id": {"type": "string", "description": "Card id (lowercase letters, digits, '-'). Optional for add (made from the title)."},
            "title": {"type": "string", "description": "One line, max 200 characters (add, update)."},
            "state": {"type": "string", "enum": list(STATES), "description": "Card state (add, set_state; list filter)."},
            "area": {"type": "string", "description": "Area label, for example a project or a part of life (add, update; list filter)."},
            "next": {"type": "string", "description": "One line: the next concrete step and who owns it (add, update, set_state)."},
            "detail": {"type": "string", "description": "Free text kept verbatim: full drafts, open questions, findings (add, set_detail)."},
            "links": {
                "type": "array", "description": "Links for add: [{label, url, account?}]; url must be http(s).",
                "items": {"type": "object", "properties": {
                    "label": {"type": "string"}, "url": {"type": "string"},
                    "account": {"type": "string", "description": "GitHub login that reads this PR; must be in the github_accounts setting."}},
                    "required": ["url"]},
            },
            "url": {"type": "string", "description": "link: URL to add (or remove). A GitHub PR URL turns on PR/CI tracking."},
            "label": {"type": "string", "description": "link: label for the URL."},
            "account": {"type": "string", "description": "link: GitHub login that reads the PR, when several are configured; must be in the github_accounts setting."},
            "worker": {
                "type": "object", "description": "External worker or subagent doing the work: {source: workers|subagents, id: id or id prefix}.",
                "properties": {"source": {"type": "string", "enum": ["workers", "subagents"]}, "id": {"type": "string"}},
                "required": ["id"],
            },
            "remove": {"type": "boolean", "description": "link: remove the given url (or the worker) instead of adding it."},
            "outcome": {"type": "string", "enum": ["done", "cancelled"], "description": "close: done or cancelled."},
            "note": {"type": "string", "description": "close: one line saying what was found or why it was dropped."},
            "expected_rev": {"type": "integer", "description": "Optional: fail with 'conflict' if the card changed since this rev."},
            "query": {"type": "string", "description": "list: text to find in title, next or area."},
            "include_closed": {"type": "boolean", "description": "list: include closed cards."},
            "include_detail": {"type": "boolean", "description": "list: include detail text."},
            "include_checklists": {"type": "boolean", "description": "list: also return open checklist lines."},
            "format": {"type": "string", "enum": ["json", "chat"], "description": "list: 'chat' returns a short markdown list to paste into the reply as is."},
        },
        "required": ["action"],
    },
}


def broadcast_change(card_id: str) -> None:
    """Tell a connected pane to refresh. A no-op where no gateway transport exists (cron, CLI)."""
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event

        broadcast_plugin_event("task-list", "changed", {"id": card_id})
    except Exception:
        logger.debug("task-list change event not sent", exc_info=True)


def _error(exc: TaskListError) -> str:
    try:
        from tools.registry import tool_error

        return tool_error(exc.message, code=exc.code)
    except ImportError:
        return json.dumps({"error": exc.message, "code": exc.code}, ensure_ascii=False)


def _str(args: Mapping[str, Any], key: str) -> Optional[str]:
    value: Any = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise TaskListError("invalid_args", f"{key} must be a string")
    return value


def _require(args: Mapping[str, Any], key: str) -> Any:
    if args.get(key) in (None, ""):
        raise TaskListError("invalid_args", f"{key} is required for action {args.get('action')}")
    return args[key]


def chat_list(cards: list[dict[str, Any]], checklist_counts: list[tuple[str, int, int]]) -> str:
    """A short markdown list grouped Needs you / Running / Waiting on others, numbered across groups."""
    lines: list[str] = []
    number: int = 0
    for state, label in CHAT_SECTIONS:
        group: list[dict[str, Any]] = [c for c in cards if c["state"] == state]
        if not group:
            continue
        lines.append(f"**{label} ({len(group)})**")
        for card in group:
            number += 1
            area: str = ""
            if card["area"]:
                area = f" ({card['area']})"
            step: str = ""
            if card["next"]:
                step = f": {card['next']}"
            lines.append(f"{number}. **{card['title']}**{area}{step} `#{card['id']}`")
        lines.append("")
    done: int = sum(1 for c in cards if c["state"] == "done")
    if done:
        lines.append(f"Done today: {done}")
    counts: list[str] = []
    for label, recent, older in checklist_counts:
        if not (recent or older):
            continue
        count: str = f"{label} {recent} open"
        if older:
            count += f" (+{older} older)"
        counts.append(count)
    if counts:
        lines.append("Checklists: " + ", ".join(counts))
    if not lines:
        return "No open tasks."
    return "\n".join(lines).strip()


class TaskListTool:
    """Handler for the ``task_list`` tool."""

    def __init__(
        self,
        store_factory: Callable[[], Store],
        *,
        settings_loader: Callable[[], dict[str, Any]] = load_settings,
        today: Callable[[], datetime.date] = datetime.date.today,
        broadcast: Callable[[str], None] = broadcast_change,
    ) -> None:
        self._store_factory = store_factory
        self._settings_loader = settings_loader
        self._today = today
        self._broadcast = broadcast

    def __call__(self, args: dict[str, Any]) -> str:
        try:
            if not isinstance(args, dict):
                raise TaskListError("invalid_args", "arguments must be an object")
            action: Any = args.get("action")
            if action not in ACTIONS:
                raise TaskListError("invalid_args", f"action must be one of {', '.join(ACTIONS)}")
            settings: dict[str, Any] = self._settings_loader()
            store: Store = self._store_factory()
            store.history_days = settings["history_days"]
            result: dict[str, Any] = getattr(self, f"_{action}")(store, settings, args)
            if action != "list":
                self._broadcast(str(result.get("id") or (result.get("card") or {}).get("id") or ""))
            return json.dumps({"ok": True, **result}, ensure_ascii=False)
        except TaskListError as exc:
            return _error(exc)

    @staticmethod
    def _readonly_check(settings: Mapping[str, Any], store: Store, card_id: str) -> None:
        if card_id.startswith(("worker-", "subagent-")) and store.get(card_id) is None:
            raise TaskListError("read_only_source", f"{card_id} comes from a source and cannot be edited")
        if checklist_for(settings, card_id) is not None and store.get(card_id) is None:
            raise TaskListError("read_only_source", f"{card_id} is a checklist line; only close works on it")

    def _add(self, store: Store, settings: Mapping[str, Any], args: Mapping[str, Any]) -> dict[str, Any]:
        card: dict[str, Any] = store.add(
            title=_require(args, "title"), state=_require(args, "state"), card_id=args.get("id"),
            area=args.get("area") or "", next_step=args.get("next") or "", detail=args.get("detail") or "",
            links=args.get("links"), worker=args.get("worker"), actor="agent",
        )
        return {"card": card}

    def _update(self, store: Store, settings: Mapping[str, Any], args: Mapping[str, Any]) -> dict[str, Any]:
        card_id: str = validate_id(_require(args, "id"))
        self._readonly_check(settings, store, card_id)
        changes: dict[str, Any] = {key: args[key] for key in ("title", "area", "next") if key in args and args[key] is not None}
        if not changes:
            raise TaskListError("invalid_args", "update needs at least one of title, area, next")
        return {"card": store.update(card_id, changes, expected_rev=args.get("expected_rev"))}

    def _set_state(self, store: Store, settings: Mapping[str, Any], args: Mapping[str, Any]) -> dict[str, Any]:
        card_id: str = validate_id(_require(args, "id"))
        self._readonly_check(settings, store, card_id)
        changes: dict[str, Any] = {"state": normalize_state(_require(args, "state"))}
        if args.get("next") is not None:
            changes["next"] = args["next"]
        return {"card": store.update(card_id, changes, expected_rev=args.get("expected_rev"), action="set_state")}

    def _set_detail(self, store: Store, settings: Mapping[str, Any], args: Mapping[str, Any]) -> dict[str, Any]:
        card_id: str = validate_id(_require(args, "id"))
        self._readonly_check(settings, store, card_id)
        if "detail" not in args or args["detail"] is None:
            raise TaskListError("invalid_args", "detail is required for action set_detail (use \"\" to clear it)")
        card: dict[str, Any] = store.update(card_id, {"detail": args["detail"]}, expected_rev=args.get("expected_rev"),
                                            action="set_detail")
        return {"id": card_id, "rev": card["rev"], "detail_chars": card["detail_chars"]}

    def _link(self, store: Store, settings: Mapping[str, Any], args: Mapping[str, Any]) -> dict[str, Any]:
        card_id: str = validate_id(_require(args, "id"))
        self._readonly_check(settings, store, card_id)
        current: Optional[dict[str, Any]] = store.get(card_id)
        if current is None:
            raise TaskListError("not_found", f"no open card with id {card_id}; call list to see open cards")
        url: Optional[str] = _str(args, "url")
        worker: Any = args.get("worker")
        if bool(url) == bool(worker):
            raise TaskListError("invalid_args", "link needs exactly one of url or worker")
        remove: bool = args.get("remove") is True
        if worker:
            changes: dict[str, Any]
            if remove:
                changes = {"worker": None}
            else:
                changes = {"worker": worker}
        else:
            links: list[dict[str, str]] = list(current["links"])
            if remove:
                kept: list[dict[str, str]] = [l for l in links if l["url"] != url.strip()]
                if len(kept) == len(links):
                    raise TaskListError("not_found", f"card {card_id} has no link {url}")
                links = kept
            else:
                new: dict[str, str] = validate_link({"url": url, "label": args.get("label"), "account": args.get("account")})
                links = [l for l in links if l["url"] != new["url"]] + [new]
            changes = {"links": links}
        # The new link list is built from the card as read above, so the write must not overwrite a
        # change made meanwhile: without an expected_rev from the caller, use the rev that was read.
        expected_rev: Any = args.get("expected_rev")
        if expected_rev is None:
            expected_rev = current["rev"]
        return {"card": store.update(card_id, changes, expected_rev=expected_rev, action="link")}

    def _close(self, store: Store, settings: Mapping[str, Any], args: Mapping[str, Any]) -> dict[str, Any]:
        card_id: str = validate_id(_require(args, "id"))
        if card_id.startswith(("worker-", "subagent-")) and store.get(card_id) is None:
            raise TaskListError("read_only_source", f"{card_id} comes from a source; it closes when the work stops")
        return close_card(store, settings, card_id, _require(args, "outcome"), note=args.get("note") or "",
                          actor="agent", today=self._today())

    def _list(self, store: Store, settings: Mapping[str, Any], args: Mapping[str, Any]) -> dict[str, Any]:
        card_id: Optional[str] = _str(args, "id")
        if card_id:
            validate_id(card_id)
            card: Optional[dict[str, Any]] = store.get(card_id, include_closed=True)
            if card is not None:
                return {"cards": [card]}
            source = checklist_for(settings, card_id)
            if source is not None:
                rows, _ = checklist_rows({**settings, "checklists": [source.checklist]}, self._today())
                found: list[dict[str, Any]] = [r for r in rows if r["id"] == card_id]
                if found:
                    return {"cards": [], "checklist_items": found}
            raise TaskListError("not_found", f"no card with id {card_id}")

        include_detail: bool = args.get("include_detail") is True
        cards: list[dict[str, Any]] = store.list(include_closed=args.get("include_closed") is True,
                                                 include_detail=include_detail)
        state: Optional[str] = _str(args, "state")
        if state:
            state = STATE_ALIASES.get(state, state)
            cards = [c for c in cards if c["state"] == state]
        area: Optional[str] = _str(args, "area")
        if area:
            cards = [c for c in cards if c["area"].lower() == area.strip().lower()]
        query: Optional[str] = _str(args, "query")
        if query:
            needle: str = query.strip().lower()
            cards = [c for c in cards if needle in f"{c['title']}\n{c['next']}\n{c['area']}\n{c['id']}".lower()]
        cards.sort(key=lambda c: (STATE_ORDER.get(c["state"], 9), c["area"].lower(), c["created_at"]))

        fmt: Optional[str] = _str(args, "format") or "json"
        if fmt not in ("json", "chat"):
            raise TaskListError("invalid_args", "format must be json or chat")
        if fmt == "chat":
            rows, _ = checklist_rows(settings, self._today())
            counts: list[tuple[str, int, int]] = []
            for entry in settings["checklists"]:
                mine: list[dict[str, Any]] = [r for r in rows if r["group"] == entry["id"]]
                counts.append((entry["label"], sum(1 for r in mine if not r["older"]), sum(1 for r in mine if r["older"])))
            open_cards: list[dict[str, Any]] = [c for c in cards if "closed_at" not in c]
            return {"text": chat_list(open_cards, counts)}

        result: dict[str, Any] = {"cards": cards}
        if args.get("include_checklists") is True:
            rows, statuses = checklist_rows(settings, self._today())
            result["checklist_items"] = [
                {k: r[k] for k in ("id", "title", "area", "next", "date", "older", "group")} for r in rows
            ]
            problems: list[dict[str, Any]] = [s for s in statuses if not s["ok"]]
            if problems:
                result["checklist_errors"] = problems
        return result
