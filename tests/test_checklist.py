"""Checklist source: line parsing in both formats, stable ids, and byte-exact closes."""

from __future__ import annotations

import datetime
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import submodule

checklist_mod = submodule("sources_checklist")
settings_mod = submodule("settings")
TaskListError = submodule("store").TaskListError

TODAY = datetime.date(2026, 12, 4)


def entry(**overrides):
    raw = {"id": "inbox", "label": "Inbox", "path": "/tmp/unused.md"}
    raw.update(overrides)
    return settings_mod.load_settings({"checklists": [raw]})["checklists"][0]


def sha8(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:8]


class ParseTest(unittest.TestCase):
    def test_columns_format(self) -> None:
        cl = entry(columns="date,area,text")
        card = checklist_mod.parse_line(
            cl, "2026-11-20 09:15 | Work | Answer the pricing question. More context here | https://x.slack.com/archives/C1/p123 | asked twice",
            TODAY, 14)
        self.assertEqual(card["id"], "inbox-" + sha8("2026-11-20 09:15|Work|Answer the pricing question. More context here"))
        self.assertEqual(card["title"], "Answer the pricing question.")
        self.assertEqual((card["area"], card["date"], card["age_days"], card["older"]), ("Work", "2026-11-20", 14, False))
        self.assertEqual(card["next"], "asked twice")
        self.assertEqual(card["links"], [{"label": "Slack", "url": "https://x.slack.com/archives/C1/p123"}])

    def test_columns_line_without_date_falls_back_to_free_form(self) -> None:
        cl = entry(columns="date,area,text")
        card = checklist_mod.parse_line(cl, "Call the bank | before Friday", TODAY, 14)
        self.assertEqual(card["id"], "inbox-" + sha8("Call the bank"))
        self.assertEqual(card["area"], "")

    def test_free_form_with_leading_date_and_ignored_fields(self) -> None:
        cl = entry(area="Home", ignore_fields=[r"(?i)waiting|\(no date\)", r"(?i)(nudged|reminder).*"])
        card = checklist_mod.parse_line(cl, "nudge 2026-12-10 | reminder sent | Renew the permit | https://city.example/permit", TODAY, 14)
        self.assertEqual(card["id"], "inbox-" + sha8("Renew the permit"))
        self.assertEqual((card["date"], card["age_days"], card["nudge"], card["area"]), ("2026-12-10", None, "2026-12-10", "Home"))
        self.assertEqual(card["next"], "reminder sent")
        waiting = checklist_mod.parse_line(cl, "waiting | Pick up the parcel | 2026-11-01", TODAY, 14)
        self.assertEqual(waiting["id"], "inbox-" + sha8("Pick up the parcel"))
        self.assertTrue(waiting["older"])
        self.assertIsNone(checklist_mod.parse_line(cl, "waiting | https://only.example/url", TODAY, 14))

    def test_repeated_lines_get_suffixes_and_bad_lines_are_skipped(self) -> None:
        cl = entry()
        text = "# Inbox\n- [ ] Same task\n- [x] Done task\n- [ ] Same task\n- [ ]  \n  - [ ] Nested task\n* [ ] Star bullet\n"
        lines = checklist_mod.open_lines(cl, text, TODAY, 14)
        self.assertEqual([(i, c["id"]) for i, c in lines], [
            (1, "inbox-" + sha8("Same task")), (3, "inbox-" + sha8("Same task") + "-2"), (5, "inbox-" + sha8("Nested task"))])

    def test_url_keys(self) -> None:
        key = checklist_mod.url_key
        self.assertEqual(key("https://linear.app/acme/issue/ABC-12/some-slug#comment-1"), key("https://linear.app/acme/issue/abc-12"))
        self.assertEqual(key("https://x.slack.com/archives/C1/p123?thread_ts=1"), "slack:C1/p123")
        self.assertEqual(key("https://example.com/a/"), "https://example.com/a")


class CloseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "list.md"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def source(self):
        return checklist_mod.ChecklistSource(entry(path=str(self.path)), 14)

    def close_one(self, data: bytes, title: str, outcome: str = "done") -> bytes:
        self.path.write_bytes(data)
        source = self.source()
        card_id = next(c["id"] for c in source.cards(TODAY) if c["title"] == title)
        source.close(card_id, outcome, TODAY)
        return self.path.read_bytes()

    def test_close_changes_only_that_line(self) -> None:
        data = "- [ ] First\r\n- [ ] Second | note more\r\n- [ ] Third".encode()
        after = self.close_one(data, "Second | note more".split(" | ")[0])
        self.assertEqual(after, "- [ ] First\r\n- [x] Second | note more | done via Task List 2026-12-04\r\n- [ ] Third".encode())
        after = self.close_one(after, "Third", "cancelled")
        self.assertTrue(after.endswith(b"- [x] Third | cancelled via Task List 2026-12-04"))

    def test_duplicate_lines_close_the_right_one(self) -> None:
        self.path.write_bytes(b"- [ ] Same\n- [ ] Same\n")
        source = self.source()
        second = source.cards(TODAY)[1]["id"]
        self.assertTrue(second.endswith("-2"))
        source.close(second, "done", TODAY)
        self.assertEqual(self.path.read_bytes(), b"- [ ] Same\n- [x] Same | done via Task List 2026-12-04\n")

    def test_invalid_utf8_is_never_written(self) -> None:
        self.path.write_bytes(b"- [ ] Task\n\xff\n")
        source = self.source()
        card_id = source.cards(TODAY)[0]["id"]
        with self.assertRaises(TaskListError) as caught:
            source.close(card_id, "done", TODAY)
        self.assertEqual(caught.exception.code, "checklist_changed")
        self.assertEqual(self.path.read_bytes(), b"- [ ] Task\n\xff\n")

    def test_concurrent_edit_is_retried(self) -> None:
        self.path.write_bytes(b"- [ ] Task\n")
        source = self.source()
        card_id = source.cards(TODAY)[0]["id"]
        real = checklist_mod._replace_file
        calls = []

        def flaky(path, original, new):
            calls.append(1)
            if len(calls) == 1:
                path.write_bytes(b"- [ ] Task\n- [ ] Added meanwhile\n")
            return real(path, original, new)

        with mock.patch.object(checklist_mod, "_replace_file", flaky):
            source.close(card_id, "done", TODAY)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.path.read_bytes(), b"- [x] Task | done via Task List 2026-12-04\n- [ ] Added meanwhile\n")

    def test_close_through_a_symlink_writes_the_real_file(self) -> None:
        real = Path(self._tmp.name) / "real.md"
        real.write_bytes(b"- [ ] Task\n")
        self.path.symlink_to(real)
        source = self.source()
        source.close(source.cards(TODAY)[0]["id"], "done", TODAY)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(real.read_bytes(), b"- [x] Task | done via Task List 2026-12-04\n")

    def test_only_md_files_are_read(self) -> None:
        text_file = Path(self._tmp.name) / "list.txt"
        text_file.write_bytes(b"- [ ] Task\n")
        source = checklist_mod.ChecklistSource(entry(path=str(text_file)), 14)
        with self.assertRaises(TaskListError) as caught:
            source.cards(TODAY)
        self.assertEqual(caught.exception.code, "invalid_args")

    def test_missing_line_and_large_file(self) -> None:
        self.path.write_bytes(b"- [ ] Task\n")
        with self.assertRaises(TaskListError) as caught:
            self.source().close("inbox-00000000", "done", TODAY)
        self.assertEqual(caught.exception.code, "not_found")
        self.path.write_bytes(b"- [ ] x\n" * 200_000)
        with self.assertRaises(TaskListError):
            self.source().cards(TODAY)
