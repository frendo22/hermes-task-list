#!/usr/bin/env python3
"""Import cards from a legacy status-panel ``items.json`` into the Task List store.

Dry run by default: it prints what it would create and changes nothing. Pass ``--apply`` to write.
Cards whose id already exists in the store (open or closed) are skipped, so a second run is safe.

Legacy format: ``{"items": [{"id", "title", "area", "state", "next", "detail", "links",
"paseo": "<worker id prefix>", "pr": "owner/repo#N", "gh_user": "<login>",
"closed": "<outcome> via Task List <YYYY-MM-DD>"}]}`` with states ``running``, ``waiting-you``,
``waiting-others``, ``done``, ``cancelled``.

Run it with the Python that runs Hermes, against the profile whose store should get the cards:

    HERMES_HOME=<profile home> <hermes python> migration/import_items_json.py --items <items.json> [--apply]

``HERMES_HOME`` may be left unset for the default profile. ``HERMES_SOURCE_ROOT`` points at the
Hermes checkout (default ``~/.hermes/hermes-agent``).
"""

from __future__ import annotations

import argparse
import datetime
import importlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

PLUGIN_ROOT: Path = Path(__file__).resolve().parent.parent
PACKAGE_NAME: str = "hermes_task_list_plugin"
STATE_MAP: dict[str, str] = {"waiting-you": "needs-you", "waiting-others": "waiting", "running": "running", "done": "done"}
PR_RE = re.compile(r"([\w.-]+)/([\w.-]+)#(\d+)")
CLOSED_RE = re.compile(r"(done|cancelled) via Task List (\d{4}-\d{2}-\d{2})")
KNOWN_KEYS: set[str] = {"id", "title", "area", "state", "next", "detail", "links", "paseo", "pr", "gh_user", "closed"}


def _bootstrap() -> tuple[ModuleType, ModuleType]:
    """Put Hermes on sys.path and load the plugin package from the folder above."""
    root: Path = Path(os.environ.get("HERMES_SOURCE_ROOT", Path.home() / ".hermes" / "hermes-agent"))
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location(PACKAGE_NAME, PLUGIN_ROOT / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN_ROOT)])
    module: ModuleType = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE_NAME] = module
    spec.loader.exec_module(module)
    return importlib.import_module(f"{PACKAGE_NAME}.store"), importlib.import_module(f"{PACKAGE_NAME}.settings")


def convert(item: dict[str, Any]) -> tuple[dict[str, Any], Optional[tuple[str, str, float]], list[str]]:
    """(card fields for Store.add, (outcome, note, closed_at) or None, notes about the conversion)."""
    notes: list[str] = []
    unknown: list[str] = sorted(set(item) - KNOWN_KEYS)
    if unknown:
        notes.append(f"ignored fields: {', '.join(unknown)}")
    state_in: str = str(item.get("state") or "running")
    closed: Optional[tuple[str, str, float]] = None
    match = CLOSED_RE.search(str(item.get("closed") or ""))
    if match:
        when: float = datetime.datetime.fromisoformat(match.group(2)).astimezone().timestamp()
        closed = (match.group(1), str(item["closed"]).strip()[:500], when)
    elif state_in == "cancelled":
        closed = ("cancelled", "cancelled (imported)", datetime.datetime.now().timestamp())
    links: list[dict[str, str]] = []
    for link in item.get("links") or []:
        if isinstance(link, dict) and isinstance(link.get("url"), str) and re.match(r"https?://\S+$", link["url"]):
            links.append({"label": str(link.get("label") or "")[:60], "url": link["url"]})
        else:
            notes.append(f"dropped link {link!r}")
    pr = PR_RE.fullmatch(str(item.get("pr") or ""))
    if item.get("pr") and not pr:
        notes.append(f"dropped invalid pr {item['pr']!r}")
    if pr:
        url: str = f"https://github.com/{pr.group(1)}/{pr.group(2)}/pull/{pr.group(3)}"
        links = [l for l in links if l["url"].rstrip("/") != url]
        pr_link: dict[str, str] = {"label": f"PR #{pr.group(3)}", "url": url}
        if item.get("gh_user"):
            pr_link["account"] = str(item["gh_user"])
        links.append(pr_link)
    title: str = ""
    if str(item.get("title") or "").strip():
        title = str(item.get("title") or "").strip().splitlines()[0][:200]
    default_state: str = state_in
    if state_in == "cancelled":
        default_state = "done"
    worker: Optional[dict[str, str]] = None
    if item.get("paseo"):
        worker = {"source": "workers", "id": str(item["paseo"])}
    fields: dict[str, Any] = {
        "card_id": item.get("id") or None,
        "title": title,
        "state": STATE_MAP.get(state_in, default_state),
        "area": str(item.get("area") or "")[:40],
        "next_step": " ".join(str(item.get("next") or "").split())[:300],
        "detail": str(item.get("detail") or "")[:20_000],
        "links": links[:10],
        "worker": worker,
    }
    return fields, closed, notes


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--items", required=True, help="Path to the legacy items.json (only read)")
    parser.add_argument("--apply", action="store_true", help="Write the cards (default: dry run)")
    args = parser.parse_args(argv)

    store_mod, _settings_mod = _bootstrap()
    data: Any = json.loads(Path(args.items).expanduser().read_text(encoding="utf-8"))
    items: Optional[list[Any]] = None
    if isinstance(data, dict):
        items = data.get("items")
    if not isinstance(items, list):
        print("items.json has no 'items' list")
        return 1
    from hermes_constants import get_hermes_home

    store = store_mod.Store()
    # A dry run must not create the database: with no database yet, no id exists.
    has_db: bool = (get_hermes_home() / "plugin-data" / "task-list" / "tasks.db").is_file()
    if args.apply or has_db:
        exists = lambda card_id: store.get(card_id, include_closed=True) is not None
    else:
        exists = lambda card_id: False
    created = skipped = failed = 0
    mode: str = "DRY RUN"
    create_word: str = "would create"
    if args.apply:
        mode = "APPLY"
        create_word = "create"
    print(mode + f": {len(items)} legacy cards from {args.items}")
    for item in items:
        if not isinstance(item, dict):
            print(f"  skip: not an object: {item!r}")
            failed += 1
            continue
        fields, closed, notes = convert(item)
        label: str = f"#{fields['card_id'] or '(new id)'} {fields['title']!r}"
        if fields["card_id"] and exists(fields["card_id"]):
            print(f"  exists: {label}")
            skipped += 1
            continue
        try:
            store_mod.validate_title(fields["title"])
            store_mod.normalize_state(fields["state"])
            if fields["card_id"]:
                store_mod.validate_id(fields["card_id"])
            store_mod.validate_links(fields["links"])
            store_mod.validate_worker(fields["worker"])
        except store_mod.TaskListError as exc:
            print(f"  error: {label}: {exc.message}")
            failed += 1
            continue
        target: str = fields["state"]
        if closed:
            target = f"closed {closed[0]}"
        extra: str = ""
        if notes:
            extra = f" ({'; '.join(notes)})"
        worker_text: str = ""
        if fields["worker"]:
            worker_text = ", worker " + fields["worker"]["id"]
        links_text: str = ""
        if fields["links"]:
            links_text = ", " + str(len(fields["links"])) + " link(s)"
        print(f"  {create_word}: {label} -> {target}"
              f"{worker_text}"
              f"{links_text}{extra}")
        if args.apply:
            card = store.add(actor="migration", **fields)
            if closed:
                store.close(card["id"], closed[0], note=closed[1], actor="migration", closed_at=closed[2])
        created += 1
    created_word: str = "would create"
    if args.apply:
        created_word = "created"
    print(f"{created_word} {created}, skipped {skipped} existing, {failed} with errors")
    if failed:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
