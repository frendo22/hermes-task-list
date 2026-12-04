"""The task_list tool: every action, error codes, change events and the chat format."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

from support import HomeTestCase, load_package, submodule

load_package()
tool_mod = submodule("tool")
store_mod = submodule("store")
settings_mod = submodule("settings")

TODAY = datetime.date(2026, 12, 4)


class ToolTest(HomeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.checklist = self.home / "inbox.md"
        self.checklist.write_text("- [ ] Reply to the newsletter question\n- [ ] Old thing | 2026-10-01\n", encoding="utf-8")
        self.raw_settings = {"checklists": [{"id": "inbox", "label": "Inbox", "path": str(self.checklist)}]}
        self.events: list[str] = []
        self.tool = tool_mod.TaskListTool(
            store_mod.Store,
            settings_loader=lambda: settings_mod.load_settings(self.raw_settings),
            today=lambda: TODAY,
            broadcast=self.events.append,
        )

    def call(self, **args):
        return json.loads(self.tool(args))

    def add(self, **args):
        reply = self.call(action="add", **args)
        self.assertTrue(reply.get("ok"), reply)
        return reply["card"]

    def test_add_update_set_state_set_detail_close(self) -> None:
        card = self.add(id="fix-login", title="Fix the login bug", state="running", area="Work", next="write the test")
        self.assertEqual(card["detail_chars"], 0)
        self.assertNotIn("detail", card)
        reply = self.call(action="update", id="fix-login", next="review the PR", expected_rev=1)
        self.assertEqual((reply["card"]["next"], reply["card"]["rev"]), ("review the PR", 2))
        reply = self.call(action="set_state", id="fix-login", state="waiting-you", next="You: approve the PR")
        self.assertEqual(reply["card"]["state"], "needs-you")
        reply = self.call(action="set_detail", id="fix-login", detail="Draft:\nHello team,\n...")
        self.assertEqual(reply, {"ok": True, "id": "fix-login", "rev": 4, "detail_chars": 22})
        listed = self.call(action="list", id="fix-login")
        self.assertEqual(listed["cards"][0]["detail"], "Draft:\nHello team,\n...")
        reply = self.call(action="close", id="fix-login", outcome="done", note="PR merged")
        self.assertEqual(reply, {"ok": True, "id": "fix-login", "outcome": "done", "note": "PR merged"})
        self.assertEqual(self.events, ["fix-login"] * 5)
        self.assertEqual(self.call(action="list")["cards"], [])
        self.assertEqual(len(self.call(action="list", include_closed=True)["cards"]), 1)

    def test_link_url_account_worker_and_remove(self) -> None:
        self.add(id="pr", title="Ship it", state="running")
        reply = self.call(action="link", id="pr", url="https://github.com/o/r/pull/9", account="octo-work")
        self.assertEqual(reply["card"]["links"], [{"label": "PR #9", "url": "https://github.com/o/r/pull/9", "account": "octo-work"}])
        reply = self.call(action="link", id="pr", worker={"source": "workers", "id": "abc123"})
        self.assertEqual(reply["card"]["worker"], {"source": "workers", "id": "abc123"})
        reply = self.call(action="link", id="pr", url="https://github.com/o/r/pull/9", remove=True)
        self.assertEqual(reply["card"]["links"], [])
        reply = self.call(action="link", id="pr", worker={"id": "abc123"}, remove=True)
        self.assertIsNone(reply["card"]["worker"])
        self.assertEqual(self.call(action="link", id="pr", url="https://x.test/a", remove=True)["code"], "not_found")
        self.assertEqual(self.call(action="link", id="pr")["code"], "invalid_args")

    def test_error_codes(self) -> None:
        self.add(id="a", title="A", state="running")
        cases = [
            ({"action": "explode"}, "invalid_args"),
            ({"action": "add", "title": "No state"}, "invalid_args"),
            ({"action": "add", "id": "a", "title": "A", "state": "running"}, "duplicate_id"),
            ({"action": "update", "id": "missing", "next": "x"}, "not_found"),
            ({"action": "update", "id": "a"}, "invalid_args"),
            ({"action": "update", "id": "a", "next": "x", "expected_rev": 7}, "conflict"),
            ({"action": "set_state", "id": "a", "state": "blocked"}, "invalid_args"),
            ({"action": "update", "id": "a", "next": "two\nlines"}, "invalid_args"),
            ({"action": "close", "id": "a", "outcome": "maybe"}, "invalid_args"),
            ({"action": "update", "id": "inbox-12345678", "next": "x"}, "read_only_source"),
            ({"action": "set_detail", "id": "worker-abc", "detail": "x"}, "read_only_source"),
            ({"action": "close", "id": "subagent-1234abcd", "outcome": "done"}, "read_only_source"),
            ({"action": "list", "id": "nope"}, "not_found"),
            ({"action": "list", "format": "html"}, "invalid_args"),
        ]
        for args, code in cases:
            with self.subTest(args=args):
                reply = json.loads(self.tool(args))
                self.assertEqual(reply.get("code"), code, reply)
                self.assertIn("error", reply)

    def test_close_on_a_checklist_id_ticks_the_line(self) -> None:
        listed = self.call(action="list", include_checklists=True)
        line = next(i for i in listed["checklist_items"] if i["title"] == "Reply to the newsletter question")
        self.assertEqual(self.call(action="list", id=line["id"])["checklist_items"][0]["id"], line["id"])
        reply = self.call(action="close", id=line["id"], outcome="done")
        self.assertEqual(reply, {"ok": True, "id": line["id"], "outcome": "done", "source": "checklist:inbox"})
        self.assertTrue(self.checklist.read_text().startswith(
            "- [x] Reply to the newsletter question | done via Task List 2026-12-04\n"))
        history = store_mod.Store().history(line["id"])
        self.assertEqual(history[0]["changes"]["title"], "Reply to the newsletter question")
        other = next(i for i in listed["checklist_items"] if i["title"] == "Old thing")
        self.call(action="close", id=other["id"], outcome="cancelled", note="no longer needed")
        self.assertEqual(store_mod.Store().history(other["id"])[0]["changes"]["note"], "no longer needed")

    def test_list_filters(self) -> None:
        self.add(id="a", title="Write the report", state="running", area="Work")
        self.add(id="b", title="Book the dentist", state="waiting", area="Home", next="clinic calls back")
        self.assertEqual([c["id"] for c in self.call(action="list", state="waiting-others")["cards"]], ["b"])
        self.assertEqual([c["id"] for c in self.call(action="list", area="work")["cards"]], ["a"])
        self.assertEqual([c["id"] for c in self.call(action="list", query="CLINIC")["cards"]], ["b"])

    def test_chat_format(self) -> None:
        self.add(id="approve", title="Approve the vendor reply", state="needs-you", area="Work", next="You: approve")
        self.add(id="fix", title="Fix the login bug", state="running")
        self.add(id="dentist", title="Book the dentist", state="waiting", area="Home")
        self.add(id="shipped", title="Ship 1.2", state="done")
        text = self.call(action="list", format="chat")["text"]
        self.assertEqual(text, "\n".join([
            "**Needs you (1)**",
            "1. **Approve the vendor reply** (Work): You: approve `#approve`",
            "",
            "**Running (1)**",
            "2. **Fix the login bug** `#fix`",
            "",
            "**Waiting on others (1)**",
            "3. **Book the dentist** (Home) `#dentist`",
            "",
            "Done today: 1",
            "Checklists: Inbox 1 open (+1 older)",
        ]))
        self.assertNotIn("<", text)

    def test_chat_format_when_empty(self) -> None:
        self.raw_settings = {}
        self.assertEqual(self.call(action="list", format="chat")["text"], "No open tasks.")


class RegisterTest(HomeTestCase):
    def test_register_adds_tool_hooks_skills_and_commands(self) -> None:
        calls: dict[str, list] = {"tool": [], "hook": [], "skill": [], "command": [], "cli": []}

        class Ctx:
            def register_tool(self, name, toolset, schema, handler, **kw):
                calls["tool"].append((name, toolset, schema["name"]))

            def register_hook(self, name, callback):
                calls["hook"].append(name)

            def register_skill(self, name, path, description=""):
                calls["skill"].append((name, Path(path).is_file()))

            def register_command(self, name, handler, description=""):
                calls["command"].append((name, handler("")))

            def register_cli_command(self, name, help, setup_fn, handler_fn, description=""):
                calls["cli"].append(name)

            def set_config(self, key, value):
                pass

        load_package().register(Ctx())
        self.assertEqual(calls["tool"], [("task_list", "task_list", "task_list")])
        self.assertEqual(calls["hook"], ["subagent_start", "subagent_stop"])
        self.assertEqual(calls["skill"], [("tracking", True), ("recheck", True)])
        self.assertEqual(calls["command"], [("task-list", "No open tasks.")])
        self.assertEqual(calls["cli"], ["task-list"])
