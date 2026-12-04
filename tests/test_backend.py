"""Backend routes through FastAPI's TestClient, and settings read from a real config.yaml."""

from __future__ import annotations

import datetime
import importlib.util
import sys
from pathlib import Path
from unittest import mock

from support import PLUGIN_ROOT, HomeTestCase, submodule

from fastapi import FastAPI
from fastapi.testclient import TestClient

store_mod = submodule("store")
settings_mod = submodule("settings")
board_mod = submodule("board")


def load_api():
    name = "task_list_plugin_api_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PLUGIN_ROOT / "dashboard" / "plugin_api.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class BackendTest(HomeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.api = load_api()
        self.checklist = self.home / "inbox.md"
        self.checklist.write_text("- [ ] Task one\n", encoding="utf-8")
        self.raw = {"checklists": [{"id": "inbox", "label": "Inbox", "path": str(self.checklist)},
                                   {"id": "gone", "label": "Gone", "path": str(self.home / "nope.md")}],
                    "github_enabled": False}
        real_load = settings_mod.load_settings
        loader = lambda: real_load(self.raw)
        self.events: list[str] = []
        patches = [
            mock.patch.object(self.api, "board", board_mod.Board(settings_loader=loader, today=lambda: datetime.date(2026, 12, 4))),
            mock.patch.object(self.api.settings_module, "load_settings", loader),
            mock.patch.object(self.api.tool_module, "broadcast_change", self.events.append),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/task-list")
        self.client = TestClient(app)

    def test_get_items_shape_and_source_failure_isolation(self) -> None:
        store_mod.Store().add(title="Write the report", state="needs-you", card_id="report", area="Work")
        response = self.client.get("/api/plugins/task-list/items")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"generated_at", "items", "sections", "sources", "refresh_seconds"})
        self.assertEqual([i["id"] for i in body["items"]][0], "report")
        item = body["items"][0]
        for key in ("id", "area", "area_color", "title", "state", "stored_state", "next", "detail", "links", "live",
                    "group", "date", "age_days", "older", "source", "readonly"):
            self.assertIn(key, item)
        self.assertEqual(body["items"][1]["title"], "Task one")
        self.assertEqual([s["ok"] for s in body["sources"]], [True, False])

    def test_close_routes(self) -> None:
        store_mod.Store().add(title="Write the report", state="running", card_id="report")
        post = lambda item_id, body: self.client.post(f"/api/plugins/task-list/items/{item_id}/close", json=body)
        self.assertEqual(post("report", {"outcome": "maybe"}).status_code, 400)
        self.assertEqual(post("Bad Id", {"outcome": "done"}).status_code, 400)
        self.assertEqual(post("missing", {"outcome": "done"}).status_code, 404)
        response = post("report", {"outcome": "done"})
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True, "id": "report", "outcome": "done"}))
        self.assertEqual(store_mod.Store().get("report", include_closed=True)["closed_by"], "pane")
        line_id = self.client.get("/api/plugins/task-list/items").json()["items"][0]["id"]
        self.assertEqual(post(line_id, {"outcome": "cancelled"}).status_code, 200)
        self.assertTrue(self.checklist.read_text().startswith("- [x] Task one | cancelled via Task List"))
        self.assertEqual(post(line_id, {"outcome": "done"}).status_code, 404)
        self.assertEqual(self.events, ["report", line_id])

    def test_conflict_maps_to_409(self) -> None:
        self.checklist.write_bytes(b"- [ ] Task one\n\xff\n")
        line_id = self.client.get("/api/plugins/task-list/items").json()["items"][0]["id"]
        response = self.client.post(f"/api/plugins/task-list/items/{line_id}/close", json={"outcome": "done"})
        self.assertEqual(response.status_code, 409)


class ConfigTest(HomeTestCase):
    def test_settings_come_from_the_profile_config(self) -> None:
        (self.home / "config.yaml").write_text(
            "plugins:\n  entries:\n    task-list:\n      settings:\n        older_days: 3\n"
            "        areas: [{name: Work, color: blue}, {name: Bad, color: pink}]\n"
            "        refresh_seconds: 1\n        workers: {enabled: true, command: [w, ls]}\n", encoding="utf-8")
        settings = settings_mod.load_settings()
        self.assertEqual(settings["older_days"], 3)
        self.assertEqual(settings["areas"], [{"name": "Work", "color": "blue"}, {"name": "Bad", "color": ""}])
        self.assertEqual(settings["refresh_seconds"], 10)
        self.assertEqual(settings["workers"]["command"], ["w", "ls"])
        self.assertEqual(settings["history_days"], 90)
