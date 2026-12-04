"""Store: schema, validation, revisions, concurrency, retention and the midnight close."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

from support import HomeTestCase, submodule

store_mod = submodule("store")
Store = store_mod.Store
TaskListError = store_mod.TaskListError


class Clock:
    def __init__(self, now: float) -> None:
        self.now: float = now

    def __call__(self) -> float:
        return self.now


class StoreTest(HomeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = Clock(store_mod.local_midnight(1_796_400_000.0) + 10 * 3600)
        self.store = Store(clock=self.clock)

    def db_path(self) -> Path:
        return self.home / "plugin-data" / "task-list" / "tasks.db"

    def test_creates_schema_version_1(self) -> None:
        self.store.list()
        conn = sqlite3.connect(self.db_path())
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        self.assertTrue({"cards", "events", "runs", "meta"} <= tables)

    def test_newer_schema_is_read_only(self) -> None:
        self.store.add(title="A", state="running", card_id="a")
        conn = sqlite3.connect(self.db_path())
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()
        fresh = Store(clock=self.clock)
        self.assertEqual([c["id"] for c in fresh.list(sweep=False)], ["a"])
        with self.assertRaises(TaskListError) as caught:
            fresh.add(title="B", state="running")
        self.assertEqual(caught.exception.code, "store_too_new")

    def test_add_validates_and_makes_ids(self) -> None:
        card = self.store.add(title="Fix the login bug", state="waiting-you", area="Work",
                              links=[{"url": "https://github.com/o/r/pull/7", "account": "octo"}])
        self.assertRegex(card["id"], r"^fix-the-login-bug-[0-9a-f]{4}$")
        self.assertEqual(card["state"], "needs-you")
        self.assertEqual(card["links"], [{"label": "PR #7", "url": "https://github.com/o/r/pull/7", "account": "octo"}])
        self.assertEqual(card["rev"], 1)
        bad = [
            dict(title="", state="running"),
            dict(title="x", state="paused"),
            dict(title="x", state="running", next_step="line one\nline two"),
            dict(title="x" * 201, state="running"),
            dict(title="x", state="running", card_id="Bad Id"),
            dict(title="x", state="running", links=[{"url": "javascript:alert(1)"}]),
            dict(title="x", state="running", links=[{"url": "https://x.test", "account": "bad account"}]),
            dict(title="x", state="running", links=[{"url": f"https://x.test/{i}"} for i in range(11)]),
            dict(title="x", state="running", detail="d" * 20_001),
            dict(title="x", state="running", worker={"source": "shell", "id": "1"}),
        ]
        for kwargs in bad:
            with self.subTest(kwargs=str(kwargs)[:60]):
                with self.assertRaises(TaskListError) as caught:
                    self.store.add(**kwargs)
                self.assertEqual(caught.exception.code, "invalid_args")

    def test_duplicate_open_id_and_reuse_of_closed_id(self) -> None:
        self.store.add(title="A", state="running", card_id="a")
        with self.assertRaises(TaskListError) as caught:
            self.store.add(title="A again", state="running", card_id="a")
        self.assertEqual(caught.exception.code, "duplicate_id")
        self.store.close("a", "done")
        card = self.store.add(title="A again", state="running", card_id="a")
        self.assertEqual(card["title"], "A again")
        self.assertEqual([e["action"] for e in self.store.history("a")], ["add", "close", "add"])

    def test_update_bumps_rev_and_checks_expected_rev(self) -> None:
        self.store.add(title="A", state="running", card_id="a")
        card = self.store.update("a", {"next": "step two"}, expected_rev=1)
        self.assertEqual(card["rev"], 2)
        with self.assertRaises(TaskListError) as caught:
            self.store.update("a", {"next": "step three"}, expected_rev=1)
        self.assertEqual(caught.exception.code, "conflict")
        with self.assertRaises(TaskListError) as caught:
            self.store.update("missing", {"next": "x"})
        self.assertEqual(caught.exception.code, "not_found")

    def test_detail_is_not_copied_into_history(self) -> None:
        self.store.add(title="A", state="needs-you", card_id="a", detail="secret draft text")
        self.store.update("a", {"detail": "a longer secret draft"})
        history = self.store.history("a")
        self.assertNotIn("secret", str(history))
        self.assertEqual(history[1]["changes"], {"detail_chars": len("a longer secret draft")})
        self.assertEqual(self.store.get("a")["detail"], "a longer secret draft")

    def test_close_and_default_note(self) -> None:
        self.store.add(title="A", state="running", card_id="a")
        result = self.store.close("a", "cancelled", actor="pane")
        self.assertEqual(result["note"], f"cancelled via Task List {store_mod.local_day(self.clock.now)}")
        self.assertIsNone(self.store.get("a"))
        closed = self.store.get("a", include_closed=True)
        self.assertEqual((closed["outcome"], closed["closed_by"]), ("cancelled", "pane"))
        with self.assertRaises(TaskListError) as caught:
            self.store.close("a", "done")
        self.assertEqual(caught.exception.code, "not_found")
        with self.assertRaises(TaskListError):
            self.store.close("a", "finished")

    def test_done_cards_close_after_local_midnight(self) -> None:
        self.store.add(title="A", state="done", card_id="a")
        self.store.add(title="B", state="running", card_id="b")
        self.assertEqual({c["id"] for c in self.store.list()}, {"a", "b"})
        self.clock.now += 24 * 3600
        self.assertEqual([c["id"] for c in self.store.list(sweep=False)], ["a", "b"])
        self.assertEqual([c["id"] for c in self.store.list()], ["b"])
        self.assertEqual(self.store.get("a", include_closed=True)["closed_by"], "system")

    def test_done_today_counts_from_when_the_card_became_done(self) -> None:
        self.store.add(title="A", state="running", card_id="a")
        self.store.update("a", {"state": "done"})
        self.clock.now += 24 * 3600
        # An edit on the next day does not keep the card in Done today.
        self.store.update("a", {"next": "late note"})
        self.assertEqual(self.store.list(), [])
        self.store.add(title="B", state="done", card_id="b")
        self.store.update("b", {"state": "running"})
        self.clock.now += 24 * 3600
        self.assertEqual([c["id"] for c in self.store.list()], ["b"])

    def test_retention_purges_old_closed_cards_once_a_day(self) -> None:
        self.store.history_days = 10
        self.store.add(title="Old", state="running", card_id="old")
        self.store.close("old", "done")
        self.clock.now += 11 * 86400
        self.store.add(title="New", state="running", card_id="new")
        self.assertIsNone(self.store.get("old", include_closed=True))
        self.assertEqual(self.store.history("old"), [])

    def test_subagent_runs(self) -> None:
        self.store.run_started("child-1", parent_session_id="p", goal="Summarise the logs\nmore", role="leaf", pid=111)
        self.store.run_started("child-2", parent_session_id="p", goal="Dead process", role="", pid=222)
        self.store.run_started("child-3", parent_session_id="p", goal="Stopped", role="", pid=111)
        self.store.run_stopped("child-3", status="completed")
        active = self.store.active_runs(lambda pid: pid == 111)
        self.assertEqual([r["child_id"] for r in active], ["child-1"])
        self.clock.now += 13 * 3600
        self.assertEqual(self.store.active_runs(lambda pid: True), [])

    def test_two_processes_writing_at_once(self) -> None:
        self.store.add(title="Counter", state="running", card_id="counter")
        script = textwrap.dedent(f"""
            import sys
            sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
            from support import submodule
            store = submodule("store").Store()
            for i in range(40):
                store.update("counter", {{"next": "step %d" % i}})
        """)
        env = dict(os.environ)
        procs = [subprocess.Popen([sys.executable, "-c", script], env=env) for _ in range(3)]
        self.assertEqual([p.wait(timeout=120) for p in procs], [0, 0, 0])
        self.assertEqual(self.store.get("counter")["rev"], 1 + 3 * 40)
        self.assertEqual(len(self.store.history("counter")), 1 + 3 * 40)
