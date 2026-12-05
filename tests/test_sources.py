"""GitHub, worker and subagent sources, the effective-state rules and the board."""

from __future__ import annotations

import datetime
import http.server
import io
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from support import HomeTestCase, submodule

github_mod = submodule("sources_github")
workers_mod = submodule("sources_workers")
subagents_mod = submodule("sources_subagents")
board_mod = submodule("board")
store_mod = submodule("store")
settings_mod = submodule("settings")
TaskListError = store_mod.TaskListError

TODAY = datetime.date(2026, 12, 4)


def gh_pr(state="OPEN", draft=False, checks=(), sha="3f2a1b0c9d"):
    return json.dumps({"state": state, "isDraft": draft, "headRefOid": sha,
                       "statusCheckRollup": [{"conclusion": c} if c in ("SUCCESS", "FAILURE", "SKIPPED") else {"status": c} for c in checks]})


class FakeRunner:
    def __init__(self, outputs):
        self.outputs = outputs
        self.calls = []

    def __call__(self, args, env=None):
        self.calls.append((args, (env or {}).get("GH_TOKEN")))
        key = " ".join(args[:3])
        value = self.outputs.get(key)
        if isinstance(value, Exception):
            raise value
        return value


class EffectiveStateTest(unittest.TestCase):
    def test_precedence(self) -> None:
        eff = board_mod.effective_state
        self.assertEqual(eff("waiting", [{"hint": "done"}, {"hint": "running"}]), "done")
        self.assertEqual(eff("needs-you", [{"hint": "running"}]), "running")
        self.assertEqual(eff("waiting", [{"hint": "running"}]), "running")
        self.assertEqual(eff("done", [{"hint": "running"}]), "done")
        self.assertEqual(eff("waiting", [{"hint": None}]), "waiting")


class GitHubTest(unittest.TestCase):
    def settings(self, **raw):
        return settings_mod.load_settings(raw)

    def test_parse_pr_url(self) -> None:
        self.assertEqual(github_mod.parse_pr_url("https://github.com/o/r/pull/12"), ("o", "r", 12))
        self.assertEqual(github_mod.parse_pr_url("https://github.com/o/r/pull/12/files"), ("o", "r", 12))
        for bad in ("https://github.com/o/r/issues/1", "https://github.com/../r/pull/1", "https://github.com/o/r/pull/1;rm",
                    "http://github.com/o/r/pull/1", "https://github.com/o/r/pull/-1"):
            self.assertIsNone(github_mod.parse_pr_url(bad), bad)

    def test_ci_summary(self) -> None:
        self.assertEqual(github_mod.ci_summary([]), "no CI")
        self.assertEqual(github_mod.ci_summary(["SUCCESS", "FAILURE"]), "CI failed")
        self.assertEqual(github_mod.ci_summary(["SUCCESS", "SKIPPED"]), "CI green")
        self.assertEqual(github_mod.ci_summary(["SUCCESS", "IN_PROGRESS"]), "CI running")

    def test_gh_mode_with_accounts_and_cache(self) -> None:
        runner = FakeRunner({"gh auth token": "tok-work\n", "gh pr view": gh_pr(checks=["SUCCESS", "FAILURE"])})
        source = github_mod.GitHubSource(self.settings(github_accounts=["octo-default", "octo-work"]), which=lambda n: "/usr/bin/gh",
                                         runner=runner, clock=lambda: 100.0)
        cards = [{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3", "account": "octo-work"}]},
                 {"id": "b", "links": [{"url": "https://github.com/o/r/pull/3", "account": "octo-work"}, {"url": "https://example.com"}]}]
        live = source.enrich(cards)
        self.assertEqual(live["a"][0]["text"], "PR open · CI failed · 3f2a1b0")
        self.assertIsNone(live["a"][0]["hint"])
        self.assertEqual(runner.calls[0][0], ["gh", "auth", "token", "--user", "octo-work"])
        self.assertEqual(runner.calls[1], (["gh", "pr", "view", "3", "-R", "o/r", "--json",
                                            "state,isDraft,headRefOid,statusCheckRollup"], "tok-work"))
        self.assertEqual(len(runner.calls), 2)  # the second card used the cache

    def test_states_and_default_account(self) -> None:
        for data, text, hint in [
            (gh_pr("MERGED", checks=["SUCCESS"]), "PR merged · 3f2a1b0", "done"),
            (gh_pr("OPEN", draft=True), "PR draft · no CI · 3f2a1b0", None),
            (gh_pr("CLOSED"), "PR closed · 3f2a1b0", None),
            (gh_pr("OPEN", checks=["IN_PROGRESS"]), "PR open · CI running · 3f2a1b0", None),
        ]:
            runner = FakeRunner({"gh auth token": "t", "gh pr view": data})
            source = github_mod.GitHubSource(self.settings(github_accounts=["octo"]), which=lambda n: "gh", runner=runner)
            live = source.enrich([{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3"}]}])
            self.assertEqual((live["a"][0]["text"], live["a"][0]["hint"]), (text, hint))
            self.assertEqual(runner.calls[0][0][-1], "octo")

    def test_failures_are_reported_not_raised(self) -> None:
        runner = FakeRunner({"gh auth token": TaskListError("source_error", "gh failed: no account")})
        source = github_mod.GitHubSource(self.settings(github_accounts=["ghost"]), which=lambda n: "gh", runner=runner)
        live = source.enrich([{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3", "account": "ghost"}]}])
        self.assertEqual(live["a"][0]["text"], "PR status unavailable")
        self.assertEqual(source.last_error, "gh is not signed in for account ghost")
        none = github_mod.GitHubSource(self.settings(), which=lambda n: None, runner=runner, token=lambda: "")
        none.enrich([{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3"}]}])
        self.assertEqual(none.last_error, "gh is not installed and no GitHub token is set")

    def test_link_account_must_be_in_github_accounts(self) -> None:
        for accounts in ([], ["octo"]):
            runner = FakeRunner({"gh auth token": "t", "gh pr view": gh_pr()})
            source = github_mod.GitHubSource(self.settings(github_accounts=accounts), which=lambda n: "gh", runner=runner)
            live = source.enrich([{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3", "account": "stranger"}]}])
            self.assertEqual(live["a"][0]["text"], "PR status unavailable")
            self.assertIn("GitHub account stranger is not in the GitHub accounts setting", source.last_error)
            self.assertEqual(runner.calls, [])  # no gh auth token for a login the user did not list
        runner = FakeRunner({"gh auth token": "t", "gh pr view": gh_pr()})
        source = github_mod.GitHubSource(self.settings(github_accounts=["octo"]), which=lambda n: "gh", runner=runner)
        live = source.enrich([{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3", "account": "octo"}]}])
        self.assertEqual(live["a"][0]["text"], "PR open · no CI · 3f2a1b0")
        with self.assertRaises(TaskListError):
            source.pr_facts("o", "r", 3, "stranger")

    def test_gh_children_get_a_minimal_environment(self) -> None:
        envs = []

        def runner(args, env=None):
            envs.append(env)
            if args[1] == "auth":
                return "tok-octo\n"
            return gh_pr()

        outside = {"PATH": "/usr/bin", "HOME": "/home/u", "GH_CONFIG_DIR": "/home/u/.gh", "LC_ALL": "sl_SI.UTF-8",
                   "HTTPS_PROXY": "http://proxy.example:3128", "OPENAI_API_KEY": "sk-not-for-gh",
                   "TASK_LIST_GITHUB_TOKEN": "not-for-gh"}
        with mock.patch.dict(os.environ, outside, clear=True):
            source = github_mod.GitHubSource(self.settings(github_accounts=["octo"]), which=lambda n: "gh", runner=runner)
            source.enrich([{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3"}]}])
            source.update_settings(self.settings())
            source.enrich([{"id": "b", "links": [{"url": "https://github.com/o/r/pull/4"}]}])
        kept = {"PATH": "/usr/bin", "HOME": "/home/u", "GH_CONFIG_DIR": "/home/u/.gh", "LC_ALL": "sl_SI.UTF-8",
                "HTTPS_PROXY": "http://proxy.example:3128"}
        # gh auth token --user octo, gh pr view with octo's token, gh pr view with no account
        self.assertEqual(envs, [kept, {**kept, "GH_TOKEN": "tok-octo"}, kept])

    def test_failures_are_cached_and_the_source_has_a_time_budget(self) -> None:
        now = [0.0]
        runner = FakeRunner({"gh pr view": TaskListError("source_error", "gh timed out after 20 s")})

        def slow(args, env=None):
            now[0] += 15.0
            return runner(args, env)

        source = github_mod.GitHubSource(self.settings(), which=lambda n: "gh", runner=slow, clock=lambda: now[0])
        cards = [{"id": f"c{n}", "links": [{"url": f"https://github.com/o/r/pull/{n}"}]} for n in range(1, 5)]
        live = source.enrich(cards)
        # Two lookups use up the 20 s budget; the other two wait for the next refresh.
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual({entries[0]["text"] for entries in live.values()}, {"PR status unavailable"})
        source.enrich(cards[:2])
        self.assertEqual(len(runner.calls), 2)  # cached failures are not retried within refresh_seconds
        with self.assertRaises(TaskListError):
            source.pr_facts("o", "r", 1, "bad login!")

    def test_token_mode(self) -> None:
        responses = {
            "/repos/o/r/pulls/3": {"state": "open", "draft": False, "merged_at": None, "head": {"sha": "abcdef123"}},
            "/repos/o/r/commits/abcdef123/check-runs?per_page=100": {"check_runs": [{"conclusion": "success"}]},
            "/repos/o/r/commits/abcdef123/status": {"statuses": [{"state": "pending"}]},
        }
        seen = []

        def get(url, token):
            seen.append((url, token))
            return responses[url.removeprefix(github_mod.API_ROOT)]

        source = github_mod.GitHubSource(self.settings(), which=lambda n: None, http_get_json=get, token=lambda: "secret")
        live = source.enrich([{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3"}]}])
        self.assertEqual(live["a"][0]["text"], "PR open · CI running · abcdef1")
        self.assertEqual({t for _, t in seen}, {"secret"})

    def test_token_is_not_sent_across_redirects(self) -> None:
        seen = []

        class Redirecting(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Redirecting)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"}):
                with self.assertRaises(TaskListError) as caught:
                    github_mod._http_get_json(f"http://127.0.0.1:{server.server_port}/repos/o/r/pulls/3", "secret")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertIn("not followed", caught.exception.message)
        self.assertEqual(seen, [("/repos/o/r/pulls/3", "Bearer secret")])

        handler = github_mod._GitHubOnlyRedirects()
        request = urllib.request.Request(f"{github_mod.API_ROOT}/repos/o/r/pulls/3", headers={"Authorization": "Bearer secret"})
        followed = handler.redirect_request(request, io.BytesIO(), 301, "Moved", {}, f"{github_mod.API_ROOT}/repositories/1/pulls/3")
        self.assertEqual(followed.get_header("Authorization"), "Bearer secret")
        for target in ("https://evil.example/x", "http://api.github.com/x", "https://api.github.com.evil.example/x",
                       "https://user@api.github.com/x", "https://api.github.com:8443/x"):
            with self.assertRaises(TaskListError, msg=target):
                handler.redirect_request(request, io.BytesIO(), 302, "Found", {}, target)

    def test_real_child_process_with_a_fake_gh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "gh"
            fake.write_text("#!/bin/sh\nif [ \"$1\" = auth ]; then echo tok; exit 0; fi\n"
                            f"env > '{tmp}/env.txt'\n"
                            f"echo '{gh_pr('OPEN', checks=['SUCCESS'])}'\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            with mock.patch.dict(os.environ, {"PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
                                              "TASK_LIST_TEST_SECRET": "not-for-gh"}):
                source = github_mod.GitHubSource(self.settings(github_accounts=["octo"]))
                live = source.enrich([{"id": "a", "links": [{"url": "https://github.com/o/r/pull/3"}]}])
            child_env = (Path(tmp) / "env.txt").read_text()
        self.assertEqual(live["a"][0]["text"], "PR open · CI green · 3f2a1b0")
        self.assertIn("GH_TOKEN=tok\n", child_env)
        self.assertNotIn("TASK_LIST_TEST_SECRET", child_env)


class WorkersTest(unittest.TestCase):
    def source(self, output, **config):
        raw = {"workers": {"enabled": True, "command": ["workers", "ls", "--json"], "area_separator": "|",
                           "show_unlinked": True, **config}}
        runner = FakeRunner({"workers ls --json": output})
        return workers_mod.WorkersSource(settings_mod.load_settings(raw), runner=runner), runner

    def test_link_by_prefix_and_unlinked_cards(self) -> None:
        output = json.dumps([
            {"id": "abc123def", "status": "running", "name": "Work | Fix the login bug"},
            {"id": "zzz999", "status": "running", "name": "Home | Sort photos"},
            {"id": "idle00", "status": "idle", "name": "Idle"},
        ])
        source, runner = self.source(output)
        workers = source.snapshot()
        live = source.enrich([{"id": "a", "worker": {"source": "workers", "id": "abc1"}},
                              {"id": "b", "worker": {"source": "workers", "id": "nope"}}], workers)
        self.assertEqual(live["a"][0], {"text": "worker running", "hint": "running", "worker_id": "abc123def"})
        self.assertEqual(live["b"][0]["text"], "worker not found")
        cards = source.cards(workers, {"abc123def"})
        self.assertEqual([(c["id"], c["area"], c["title"]) for c in cards], [("worker-zzz999", "Home", "Sort photos")])
        self.assertEqual(runner.calls[0][0], ["workers", "ls", "--json"])

    def test_bad_output_sets_error(self) -> None:
        source, _ = self.source("not json")
        self.assertEqual(source.snapshot(), [])
        self.assertEqual(source.last_error, "the worker command did not print JSON")
        source, _ = self.source(json.dumps({"workers": [{"id": "a", "status": "running", "name": "n"}]}), show_unlinked=False)
        self.assertEqual(len(source.snapshot()), 1)
        self.assertEqual(source.cards(source.snapshot(), set()), [])

    def test_disabled_without_command(self) -> None:
        settings = settings_mod.load_settings({"workers": {"enabled": True, "command": "my-worker-tool ls"}})
        self.assertFalse(settings["workers"]["enabled"])


class SubagentHooksTest(HomeTestCase):
    def test_hooks_record_runs_and_never_raise(self) -> None:
        on_start, on_stop = subagents_mod.make_hooks(store_mod.Store, lambda: True)
        on_start(parent_session_id="p1", child_session_id="child-a", child_subagent_id="sa-1", child_role="leaf",
                 child_goal="Summarise the logs\nwith detail", parent_turn_id="t", unknown_future_arg=1)
        on_start(child_session_id=None, child_subagent_id="sa-2", child_goal="Second")
        runs = subagents_mod.SubagentsSource().runs(store_mod.Store())
        self.assertEqual([r["child_id"] for r in runs], ["child-a", "sa-2"])
        on_stop(child_session_id="child-a", child_status="completed", duration_ms=5)
        source = subagents_mod.SubagentsSource()
        runs = source.runs(store_mod.Store())
        self.assertEqual([r["child_id"] for r in runs], ["sa-2"])
        cards = source.cards(runs, [])
        self.assertEqual(cards[0]["title"], "Subagent: Second")
        self.assertRegex(cards[0]["id"], r"^subagent-[0-9a-f]{8}$")
        broken = subagents_mod.make_hooks(lambda: (_ for _ in ()).throw(RuntimeError("db gone")), lambda: True)
        broken[0](child_session_id="x")
        broken[1](child_session_id="x")
        off = subagents_mod.make_hooks(store_mod.Store, lambda: False)
        off[0](child_session_id="ignored")
        self.assertNotIn("ignored", [r["child_id"] for r in subagents_mod.SubagentsSource().runs(store_mod.Store())])


class BoardTest(HomeTestCase):
    def test_build_merges_sources_dedupes_and_isolates_failures(self) -> None:
        checklist = self.home / "inbox.md"
        checklist.write_text(
            "- [ ] 2026-12-01 | Work | Answer the pricing question | https://linear.app/acme/issue/ABC-12/slug\n"
            "- [ ] 2026-12-02 | Work | Call the supplier\n"
            "- [ ] 2026-10-01 | Home | Very old line\n", encoding="utf-8")
        raw = {
            "areas": [{"name": "Work", "color": "blue"}, {"name": "Home", "color": "pink"}],
            "checklists": [{"id": "inbox", "label": "Inbox", "path": str(checklist), "columns": "date,area,text"},
                           {"id": "gone", "label": "Gone", "path": str(self.home / "missing.md")}],
            "github_accounts": ["octo"],
            "workers": {"enabled": True, "command": ["w"], "show_unlinked": True},
        }
        store = store_mod.Store()
        store.add(title="Pricing reply", state="needs-you", card_id="pricing", area="Work",
                  links=[{"url": "https://linear.app/acme/issue/ABC-12"}])
        store.add(title="Ship the fix", state="waiting", card_id="ship", area="Work",
                  links=[{"url": "https://github.com/o/r/pull/3"}], worker={"source": "workers", "id": "abc"})
        github = github_mod.GitHubSource(settings_mod.load_settings(raw), which=lambda n: "gh",
                                         runner=FakeRunner({"gh auth token": "t", "gh pr view": gh_pr("MERGED")}))
        workers = workers_mod.WorkersSource(settings_mod.load_settings(raw),
                                            runner=FakeRunner({"w": TaskListError("source_error", "w timed out after 20 s")}))
        board = board_mod.Board(settings_loader=lambda: settings_mod.load_settings(raw), github=github, workers=workers,
                                today=lambda: TODAY, clock=lambda: 1.0)
        body = board.build()
        by_id = {i["id"]: i for i in body["items"]}
        self.assertEqual(by_id["ship"]["state"], "done")
        self.assertEqual(by_id["ship"]["stored_state"], "waiting")
        self.assertEqual(by_id["ship"]["live"], "PR merged · 3f2a1b0 · worker not found")
        self.assertEqual(by_id["pricing"]["area_color"], "blue")
        open_titles = [i["title"] for i in body["items"] if i["state"] == "open"]
        self.assertEqual(open_titles, ["Call the supplier", "Very old line"])
        old = next(i for i in body["items"] if i["title"] == "Very old line")
        self.assertEqual((old["older"], old["area_color"], old["live"]), (True, "", "Inbox · since 2026-10-01 (64d)"))
        self.assertEqual(body["sections"], [{"id": "inbox", "label": "Inbox"}, {"id": "gone", "label": "Gone"}])
        statuses = {s["id"]: s for s in body["sources"]}
        self.assertTrue(statuses["github"]["ok"])
        self.assertEqual(statuses["workers"]["error"], "w timed out after 20 s")
        self.assertEqual(statuses["checklist:gone"]["error"], "Gone: file not found")
        self.assertTrue(statuses["checklist:inbox"]["ok"])

    def test_close_card_routes_checklist_ids(self) -> None:
        checklist = self.home / "inbox.md"
        checklist.write_text("- [ ] Task one\n", encoding="utf-8")
        settings = settings_mod.load_settings({"checklists": [{"id": "inbox", "label": "Inbox", "path": str(checklist)}]})
        store = store_mod.Store()
        line_id = board_mod.checklist_rows(settings, TODAY)[0][0]["id"]
        board_mod.close_card(store, settings, line_id, "cancelled", actor="pane", today=TODAY)
        self.assertEqual(checklist.read_text(), "- [x] Task one | cancelled via Task List 2026-12-04\n")
        store.add(title="Agent card", state="running", card_id="inbox-agent")
        self.assertEqual(board_mod.close_card(store, settings, "inbox-agent", "done", actor="pane")["outcome"], "done")
