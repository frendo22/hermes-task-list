"""GitHub PR/CI source: live PR state and CI rollup for cards that link a pull request.

With the ``gh`` CLI on PATH it runs ``gh pr view`` (an argv list, no shell, a minimal environment). A
card link's ``account`` (or the first configured account) picks the login; a link account must be in
``github_accounts``. Its token from ``gh auth token --user <account>`` is passed only in that one
child's environment. Without ``gh`` it calls the GitHub REST API with the
``TASK_LIST_GITHUB_TOKEN`` secret. Results are cached per PR for ``refresh_seconds``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping, Optional

from .store import ACCOUNT_RE, TaskListError

logger = logging.getLogger(__name__)

PR_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})/pull/(\d{1,10})(?:[/?#].*)?")
CHILD_TIMEOUT: float = 20.0
# All PR lookups of one pane refresh together; the rest wait for the next refresh.
SOURCE_BUDGET: float = 20.0
MAX_OUTPUT: int = 2_000_000
API_HOST: str = "api.github.com"
API_ROOT: str = f"https://{API_HOST}"
# Environment variables a gh child gets: what gh needs to find its config and stored logins (the
# system keyring included; DISPLAY for D-Bus autolaunch without a session bus), reach GitHub through
# a proxy and use the user's locale. Hermes's other variables, its secrets among them, stay out of
# the child.
GH_ENV_NAMES: frozenset[str] = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TEMP", "TMP",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "DISPLAY",
    "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "LANG", "LANGUAGE",
    "SYSTEMROOT", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "PATHEXT",
})
FAILED: tuple[str, ...] = ("FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR")
PASSED: tuple[str, ...] = ("SUCCESS", "SKIPPED", "NEUTRAL")


def parse_pr_url(url: str) -> Optional[tuple[str, str, int]]:
    match = PR_URL_RE.fullmatch(url)
    if not match:
        return None
    owner, repo, number = match.groups()
    if owner in (".", "..") or repo in (".", ".."):
        return None
    return owner, repo, int(number)


def ci_summary(conclusions: list[str]) -> str:
    """``failed`` / ``green`` / ``running`` / ``no CI`` from check conclusions or states (upper case)."""
    if not conclusions:
        return "no CI"
    if any(c in FAILED for c in conclusions):
        return "CI failed"
    if all(c in PASSED for c in conclusions):
        return "CI green"
    return "CI running"


def run_child(args: list[str], env: Optional[dict[str, str]] = None) -> str:
    """Run one child process with a timeout and an output cap; return stdout or raise."""
    try:
        done = subprocess.run(args, capture_output=True, timeout=CHILD_TIMEOUT, env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise TaskListError("source_error", f"{args[0]} timed out after {int(CHILD_TIMEOUT)} s") from exc
    except OSError as exc:
        raise TaskListError("source_error", f"could not run {args[0]}: {exc.strerror or exc}") from exc
    if len(done.stdout) > MAX_OUTPUT:
        raise TaskListError("source_error", f"{args[0]} printed more than 2 MB")
    if done.returncode != 0:
        lines: list[str] = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        first_line: str = f"exit {done.returncode}"
        if lines:
            first_line = lines[0][:200]
        raise TaskListError("source_error", f"{args[0]} failed: {first_line}")
    return done.stdout.decode("utf-8", "replace")


def gh_child_env(token: str = "") -> dict[str, str]:
    """The environment for a gh child: only the ``GH_ENV_NAMES`` and ``LC_*`` variables of this process,
    with ``GH_TOKEN`` set to ``token`` when one is given."""
    env: dict[str, str] = {name: value for name, value in os.environ.items()
                           if name in GH_ENV_NAMES or name.startswith("LC_")}
    if token:
        env["GH_TOKEN"] = token
    return env


class _GitHubOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to https://api.github.com. urllib copies every header, the token too,
    to the redirect target, so a redirect anywhere else is refused."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any,
                         newurl: str) -> Optional[urllib.request.Request]:
        target: urllib.parse.SplitResult = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or target.netloc != API_HOST:
            fp.close()
            raise TaskListError("source_error", f"GitHub API redirected ({code}) away from {API_ROOT}; not followed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_get_json(url: str, token: str) -> Any:
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "hermes-task-list",
    })
    opener: urllib.request.OpenerDirector = urllib.request.build_opener(_GitHubOnlyRedirects)
    try:
        with opener.open(request, timeout=CHILD_TIMEOUT) as response:
            return json.loads(response.read(MAX_OUTPUT))
    except urllib.error.HTTPError as exc:
        raise TaskListError("source_error", f"GitHub API returned {exc.code} for {url.removeprefix(API_ROOT)}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise TaskListError("source_error", f"GitHub API request failed: {type(exc).__name__}") from exc


class GitHubSource:
    id: str = "github"
    label: str = "GitHub"

    def __init__(
        self,
        settings: Mapping[str, Any],
        *,
        which: Callable[[str], Optional[str]] = shutil.which,
        runner: Callable[..., str] = run_child,
        http_get_json: Callable[[str, str], Any] = _http_get_json,
        token: Optional[Callable[[], str]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.accounts: list[str] = list(settings["github_accounts"])
        self.ttl: int = settings["refresh_seconds"]
        self._which = which
        self._run = runner
        self._get = http_get_json
        self._token = token or _secret_token
        self._clock = clock
        # Failures are cached too, so a slow or broken GitHub is asked once per refresh_seconds.
        self._cache: dict[tuple[str, str, int, str], tuple[float, dict[str, Any] | TaskListError]] = {}
        self._account_tokens: dict[str, tuple[float, str]] = {}
        self.last_error: str = ""

    def mode(self) -> str:
        if self._which("gh"):
            return "gh"
        if self._token():
            return "token"
        return ""

    def update_settings(self, settings: Mapping[str, Any]) -> None:
        self.accounts = list(settings["github_accounts"])
        self.ttl = settings["refresh_seconds"]

    def pr_facts(self, owner: str, repo: str, number: int, account: str,
                 deadline: Optional[float] = None) -> dict[str, Any]:
        """``{state, ci, sha}`` with state open / draft / merged / closed; results and failures are cached
        for ``refresh_seconds``. Past ``deadline`` (a ``clock`` value) only cached results are returned."""
        if account and not ACCOUNT_RE.fullmatch(account):
            raise TaskListError("invalid_args", f"GitHub account {account!r} is not a valid login")
        if account and account not in self.accounts:
            raise TaskListError("invalid_args", f"GitHub account {account} is not in the GitHub accounts setting; "
                                                "add it in Settings → Plugins → Task List to read PRs with it")
        key: tuple[str, str, int, str] = (owner, repo, number, account)
        hit = self._cache.get(key)
        now: float = self._clock()
        if hit and now - hit[0] < self.ttl:
            if isinstance(hit[1], TaskListError):
                raise hit[1]
            return hit[1]
        if deadline is not None and now >= deadline:
            raise TaskListError("source_error", f"GitHub lookups took longer than {int(SOURCE_BUDGET)} s; the rest follow on the next refresh")
        try:
            mode: str = self.mode()
            if mode == "gh":
                facts: dict[str, Any] = self._via_gh(owner, repo, number, account)
            elif mode == "token":
                facts = self._via_api(owner, repo, number)
            else:
                raise TaskListError("source_error", "gh is not installed and no GitHub token is set")
        except TaskListError as exc:
            self._cache[key] = (now, exc)
            raise
        self._cache[key] = (now, facts)
        return facts

    def _gh_env(self, account: str) -> dict[str, str]:
        if not account:
            return gh_child_env()
        cached = self._account_tokens.get(account)
        now: float = self._clock()
        if cached and now - cached[0] < self.ttl:
            token: str = cached[1]
        else:
            try:
                token = self._run(["gh", "auth", "token", "--user", account], env=gh_child_env()).strip()
            except TaskListError as exc:
                raise TaskListError("source_error", f"gh is not signed in for account {account}") from exc
            self._account_tokens[account] = (now, token)
        return gh_child_env(token)

    def _via_gh(self, owner: str, repo: str, number: int, account: str) -> dict[str, Any]:
        out: str = self._run(
            ["gh", "pr", "view", str(number), "-R", f"{owner}/{repo}", "--json", "state,isDraft,headRefOid,statusCheckRollup"],
            env=self._gh_env(account),
        )
        try:
            data: Any = json.loads(out)
        except ValueError as exc:
            raise TaskListError("source_error", "gh printed something that is not JSON") from exc
        checks: list[str] = [str(c.get("conclusion") or c.get("state") or c.get("status") or "").upper()
                             for c in data.get("statusCheckRollup") or [] if isinstance(c, dict)]
        state: str
        if data.get("isDraft") and data.get("state") == "OPEN":
            state = "draft"
        else:
            state = str(data.get("state", "")).lower()
        return {"state": state, "ci": ci_summary(checks), "sha": str(data.get("headRefOid") or "")[:7]}

    def _via_api(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        token: str = self._token()
        pull: Any = self._get(f"{API_ROOT}/repos/{owner}/{repo}/pulls/{number}", token)
        sha: str = str((pull.get("head") or {}).get("sha") or "")
        if pull.get("merged_at"):
            state = "merged"
        elif pull.get("state") == "closed":
            state = "closed"
        elif pull.get("draft"):
            state = "draft"
        else:
            state = "open"
        checks: list[str] = []
        if sha:
            runs: Any = self._get(f"{API_ROOT}/repos/{owner}/{repo}/commits/{sha}/check-runs?per_page=100", token)
            for run in runs.get("check_runs") or []:
                checks.append(str(run.get("conclusion") or run.get("status") or "").upper())
            status: Any = self._get(f"{API_ROOT}/repos/{owner}/{repo}/commits/{sha}/status", token)
            for item in status.get("statuses") or []:
                checks.append(str(item.get("state") or "").upper())
        return {"state": state, "ci": ci_summary(checks), "sha": sha[:7]}

    def enrich(self, cards: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """Live facts for cards with PR links. A PR whose lookup fails gets "PR status unavailable", and
        the first error is kept in ``last_error`` so the pane can list the source problem."""
        out: dict[str, list[dict[str, Any]]] = {}
        first_error: Optional[TaskListError] = None
        deadline: float = self._clock() + SOURCE_BUDGET
        for card in cards:
            for link in card.get("links") or []:
                parsed = parse_pr_url(link.get("url", ""))
                if not parsed:
                    continue
                account: str = ""
                if link.get("account"):
                    account = link["account"]
                elif self.accounts:
                    account = self.accounts[0]
                if account and not ACCOUNT_RE.fullmatch(account):
                    out.setdefault(card["id"], []).append({"text": "PR account invalid", "hint": None})
                    continue
                try:
                    facts: dict[str, Any] = self.pr_facts(*parsed, account, deadline=deadline)
                except TaskListError as exc:
                    first_error = first_error or exc
                    out.setdefault(card["id"], []).append({"text": "PR status unavailable", "hint": None})
                    continue
                parts: list[str] = [f"PR {facts['state']}"]
                if facts["state"] in ("open", "draft"):
                    parts.append(facts["ci"])
                if facts["sha"]:
                    parts.append(facts["sha"])
                hint: Optional[str] = None
                if facts["state"] == "merged":
                    hint = "done"
                out.setdefault(card["id"], []).append({
                    "text": " · ".join(parts),
                    "hint": hint,
                    "pr": {"repo": f"{parsed[0]}/{parsed[1]}", "number": parsed[2], **facts},
                })
        if first_error is not None:
            self.last_error = first_error.message
        else:
            self.last_error = ""
        return out


def _secret_token() -> str:
    """The ``TASK_LIST_GITHUB_TOKEN`` secret, or "" when it is not set or Hermes has no secret scope."""
    from .settings import GITHUB_TOKEN_ENV

    try:
        from agent.secret_scope import get_secret
    except ImportError:
        return ""
    try:
        return (get_secret(GITHUB_TOKEN_ENV) or "").strip()
    except Exception as exc:
        logger.warning("task-list: could not read %s: %s", GITHUB_TOKEN_ENV, type(exc).__name__)
        raise TaskListError("source_error", f"could not read the GitHub token ({type(exc).__name__})") from exc
