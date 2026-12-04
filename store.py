"""SQLite store for Task List cards, their history and seen subagent runs.

One database per profile at ``<HERMES_HOME>/plugin-data/task-list/tasks.db``, opened through the
public ``plugins.plugin_storage.plugin_db``. Every write runs in a ``BEGIN IMMEDIATE`` transaction,
so the agent tool, the pane backend, hooks and cron can write at the same time from different
processes. The schema version is kept in ``PRAGMA user_version``.
"""

from __future__ import annotations

import datetime
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

PLUGIN_ID: str = "task-list"
DB_FILENAME: str = "tasks.db"
SCHEMA_VERSION: int = 1

STATES: tuple[str, ...] = ("needs-you", "running", "waiting", "done")
# Old state names, accepted for one release.
STATE_ALIASES: dict[str, str] = {"waiting-you": "needs-you", "waiting-others": "waiting"}
OUTCOMES: tuple[str, ...] = ("done", "cancelled")
ACTORS: tuple[str, ...] = ("agent", "pane", "recheck", "migration", "system")

ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
ACCOUNT_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")

MAX_TITLE: int = 200
MAX_AREA: int = 40
MAX_NEXT: int = 300
MAX_DETAIL: int = 20_000
MAX_LINKS: int = 10
MAX_LABEL: int = 60
MAX_URL: int = 2000
MAX_WORKER_ID: int = 100
MAX_NOTE: int = 500
RUN_MAX_AGE_SECONDS: float = 12 * 3600

_SCHEMA_V1: str = """
CREATE TABLE cards (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    state TEXT NOT NULL,
    area TEXT NOT NULL DEFAULT '',
    next TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    links TEXT NOT NULL DEFAULT '[]',
    worker TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    done_at REAL,
    closed_at REAL,
    outcome TEXT,
    close_note TEXT,
    closed_by TEXT,
    rev INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX cards_open ON cards(closed_at);
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT NOT NULL,
    at REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    changes TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX events_card ON events(card_id);
CREATE TABLE runs (
    child_id TEXT PRIMARY KEY,
    parent_session_id TEXT,
    goal TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    stopped_at REAL,
    status TEXT,
    pid INTEGER
);
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Migration steps: index i upgrades schema version i to i + 1.
_MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1,)


class TaskListError(Exception):
    """An error with a stable ``code`` that the tool and the backend report as is."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code: str = code
        self.message: str = message


def normalize_state(value: Any) -> str:
    """Return the stored state name for ``value`` (old names mapped), or raise ``invalid_args``."""
    state: str = STATE_ALIASES.get(str(value), str(value))
    if state not in STATES:
        raise TaskListError("invalid_args", f"state must be one of {', '.join(STATES)}; got {value!r}")
    return state


def _one_line(field: str, value: Any, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise TaskListError("invalid_args", f"{field} must be a string")
    text: str = value.strip()
    if required and not text:
        raise TaskListError("invalid_args", f"{field} is required")
    if "\n" in text or "\r" in text or " " in text:
        raise TaskListError("invalid_args", f"{field} must be one line (no newlines)")
    if len(text) > limit:
        raise TaskListError("invalid_args", f"{field} is longer than {limit} characters")
    return text


def validate_title(value: Any) -> str:
    return _one_line("title", value, MAX_TITLE, required=True)


def validate_area(value: Any) -> str:
    return _one_line("area", value, MAX_AREA)


def validate_next(value: Any) -> str:
    return _one_line("next", value, MAX_NEXT)


def validate_detail(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TaskListError("invalid_args", "detail must be a string")
    if len(value) > MAX_DETAIL:
        raise TaskListError("invalid_args", f"detail is longer than {MAX_DETAIL} characters")
    return value


def validate_id(value: Any) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise TaskListError(
            "invalid_args",
            "id must be 1-40 characters of lowercase letters, digits and '-', starting with a letter or digit",
        )
    return value


def validate_link(value: Any) -> dict[str, str]:
    """A link ``{label, url, account?}``; the url must be http(s) and the account a GitHub login."""
    if not isinstance(value, dict):
        raise TaskListError("invalid_args", "each link must be an object with label and url")
    url: Any = value.get("url")
    if not isinstance(url, str) or not URL_RE.fullmatch(url.strip()) or len(url) > MAX_URL:
        raise TaskListError("invalid_args", f"link url must be an http(s) URL without spaces; got {url!r}")
    label: str = _one_line("link label", value.get("label") or "", MAX_LABEL) or _default_label(url.strip())
    link: dict[str, str] = {"label": label, "url": url.strip()}
    account: Any = value.get("account")
    if account:
        if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
            raise TaskListError("invalid_args", f"account must be a GitHub login; got {account!r}")
        link["account"] = account
    return link


def validate_links(value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TaskListError("invalid_args", "links must be a list")
    if len(value) > MAX_LINKS:
        raise TaskListError("invalid_args", f"at most {MAX_LINKS} links per card")
    return [validate_link(item) for item in value]


def validate_worker(value: Any) -> Optional[dict[str, str]]:
    """A worker reference ``{source, id}``; ``id`` may be a prefix of the worker's id."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise TaskListError("invalid_args", "worker must be an object {source, id}")
    source: Any = value.get("source") or "workers"
    worker_id: Any = value.get("id")
    if source not in ("workers", "subagents"):
        raise TaskListError("invalid_args", "worker.source must be 'workers' or 'subagents'")
    if not isinstance(worker_id, str) or not worker_id.strip() or len(worker_id) > MAX_WORKER_ID:
        raise TaskListError("invalid_args", "worker.id must be a non-empty string")
    if any(ch.isspace() for ch in worker_id.strip()):
        raise TaskListError("invalid_args", "worker.id must not contain spaces")
    return {"source": source, "id": worker_id.strip()}


def _default_label(url: str) -> str:
    pull = re.match(r"https://github\.com/[^/]+/[^/]+/pull/(\d+)", url)
    if pull:
        return f"PR #{pull.group(1)}"
    host: str = re.sub(r"^https?://([^/?#]+).*$", r"\1", url, flags=re.IGNORECASE).lower()
    if host.startswith("www."):
        return host[4:]
    return host


def make_id(title: str) -> str:
    """An id made from the title: a slug plus 4 random hex digits."""
    slug: str = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:35].strip("-")
    return f"{slug or 'task'}-{secrets.token_hex(2)}"


def local_midnight(now: float) -> float:
    """Epoch seconds of the last local midnight (the gateway machine's time zone)."""
    local: datetime.datetime = datetime.datetime.fromtimestamp(now).astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def local_day(now: float) -> str:
    return datetime.datetime.fromtimestamp(now).astimezone().date().isoformat()


def _row_to_card(row: sqlite3.Row, *, include_detail: bool) -> dict[str, Any]:
    worker: Optional[dict[str, Any]] = None
    if row["worker"]:
        worker = json.loads(row["worker"])
    card: dict[str, Any] = {
        "id": row["id"],
        "title": row["title"],
        "state": row["state"],
        "area": row["area"],
        "next": row["next"],
        "links": json.loads(row["links"] or "[]"),
        "worker": worker,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "rev": row["rev"],
    }
    if include_detail:
        card["detail"] = row["detail"]
    else:
        card["detail_chars"] = len(row["detail"] or "")
    if row["closed_at"] is not None:
        card.update(closed_at=row["closed_at"], outcome=row["outcome"],
                    close_note=row["close_note"], closed_by=row["closed_by"])
    return card


def _default_connect() -> sqlite3.Connection:
    from plugins.plugin_storage import plugin_db

    return plugin_db(PLUGIN_ID, DB_FILENAME)


class Store:
    """Card storage. Opens a fresh connection per operation, so it is safe to share across threads."""

    def __init__(
        self,
        connect: Callable[[], sqlite3.Connection] = _default_connect,
        clock: Callable[[], float] = time.time,
        history_days: int = 90,
    ) -> None:
        self._connect: Callable[[], sqlite3.Connection] = connect
        self._clock: Callable[[], float] = clock
        self.history_days: int = history_days
        self._read_only: bool = False
        self._migrated: bool = False

    # -- connection and schema -------------------------------------------------------------------

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        try:
            conn: sqlite3.Connection = self._connect()
        except sqlite3.Error as exc:
            raise TaskListError("store_error", f"could not open the task database ({type(exc).__name__})") from exc
        try:
            conn.row_factory = sqlite3.Row
            conn.isolation_level = None
            conn.execute("PRAGMA busy_timeout = 10000")
            if not self._migrated:
                self._migrate(conn)
            yield conn
        except sqlite3.Error as exc:
            raise TaskListError("store_error", f"task database error ({type(exc).__name__}: {exc})") from exc
        finally:
            conn.close()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        version: int = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self._read_only = True
            self._migrated = True
            return
        if version < SCHEMA_VERSION:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Re-read inside the lock: another process may have migrated meanwhile.
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                # Statement by statement: executescript() would commit the open transaction.
                for step in range(version, SCHEMA_VERSION):
                    for statement in [s for s in _MIGRATIONS[step].split(";") if s.strip()]:
                        conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        self._migrated = True

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._conn() as conn:
            if self._read_only:
                raise TaskListError(
                    "store_too_new",
                    "the task database was written by a newer Task List version; update the plugin",
                )
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _event(conn: sqlite3.Connection, card_id: str, at: float, actor: str, action: str,
               changes: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO events (card_id, at, actor, action, changes) VALUES (?, ?, ?, ?, ?)",
            (card_id, at, actor, action, json.dumps(changes, ensure_ascii=False)),
        )

    def _purge(self, conn: sqlite3.Connection, now: float) -> None:
        """Delete closed cards and events older than ``history_days``, once per local day."""
        today: str = local_day(now)
        row = conn.execute("SELECT value FROM meta WHERE key = 'last_purge_day'").fetchone()
        if row is not None and row["value"] == today:
            return
        cutoff: float = now - max(1, self.history_days) * 86400
        conn.execute("DELETE FROM cards WHERE closed_at IS NOT NULL AND closed_at < ?", (cutoff,))
        conn.execute("DELETE FROM events WHERE at < ? AND card_id NOT IN (SELECT id FROM cards)", (cutoff,))
        conn.execute("DELETE FROM runs WHERE started_at < ?", (cutoff,))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_purge_day', ?)", (today,))

    # -- cards -----------------------------------------------------------------------------------

    def add(
        self,
        *,
        title: Any,
        state: Any,
        card_id: Any = None,
        area: Any = "",
        next_step: Any = "",
        detail: Any = "",
        links: Any = None,
        worker: Any = None,
        actor: str = "agent",
        created_at: Optional[float] = None,
    ) -> dict[str, Any]:
        clean_title: str = validate_title(title)
        values: dict[str, Any] = {
            "title": clean_title,
            "state": normalize_state(state),
            "area": validate_area(area),
            "next": validate_next(next_step),
            "detail": validate_detail(detail),
            "links": validate_links(links),
            "worker": validate_worker(worker),
        }
        new_id: str
        if card_id:
            new_id = validate_id(card_id)
        else:
            new_id = make_id(clean_title)
        now: float = self._clock()
        with self._write() as conn:
            self._purge(conn, now)
            existing = conn.execute("SELECT closed_at FROM cards WHERE id = ?", (new_id,)).fetchone()
            if existing is not None and existing["closed_at"] is None:
                raise TaskListError("duplicate_id", f"an open card already has id {new_id}; pick another id or update it")
            if existing is not None:
                # Re-using the id of a closed card: the old card stays in the event history only.
                conn.execute("DELETE FROM cards WHERE id = ?", (new_id,))
            worker_json: Optional[str] = None
            if values["worker"]:
                worker_json = json.dumps(values["worker"])
            created: float = now
            if created_at is not None:
                created = created_at
            done_at: Optional[float] = None
            if values["state"] == "done":
                done_at = now
            conn.execute(
                "INSERT INTO cards (id, title, state, area, next, detail, links, worker, created_at, updated_at,"
                " done_at, rev) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (new_id, values["title"], values["state"], values["area"], values["next"], values["detail"],
                 json.dumps(values["links"], ensure_ascii=False),
                 worker_json,
                 created, now,
                 done_at),
            )
            changes: dict[str, Any] = {k: v for k, v in values.items() if k != "detail"}
            changes["detail_chars"] = len(values["detail"])
            self._event(conn, new_id, now, actor, "add", changes)
            row = conn.execute("SELECT * FROM cards WHERE id = ?", (new_id,)).fetchone()
            return _row_to_card(row, include_detail=False)

    def update(
        self,
        card_id: Any,
        changes: dict[str, Any],
        *,
        expected_rev: Any = None,
        actor: str = "agent",
        action: str = "update",
    ) -> dict[str, Any]:
        """Change fields of an open card. ``changes`` keys: title, state, area, next, detail, links, worker."""
        validate_id(card_id)
        clean: dict[str, Any] = {}
        for key, value in changes.items():
            if key == "title":
                clean["title"] = validate_title(value)
            elif key == "state":
                clean["state"] = normalize_state(value)
            elif key == "area":
                clean["area"] = validate_area(value)
            elif key == "next":
                clean["next"] = validate_next(value)
            elif key == "detail":
                clean["detail"] = validate_detail(value)
            elif key == "links":
                clean["links"] = validate_links(value)
            elif key == "worker":
                clean["worker"] = validate_worker(value)
            else:
                raise TaskListError("invalid_args", f"unknown field {key}")
        if expected_rev is not None and (isinstance(expected_rev, bool) or not isinstance(expected_rev, int)):
            raise TaskListError("invalid_args", "expected_rev must be an integer")
        now: float = self._clock()
        with self._write() as conn:
            self._purge(conn, now)
            row = conn.execute("SELECT * FROM cards WHERE id = ? AND closed_at IS NULL", (card_id,)).fetchone()
            if row is None:
                raise TaskListError("not_found", f"no open card with id {card_id}; call list to see open cards")
            if expected_rev is not None and row["rev"] != expected_rev:
                raise TaskListError(
                    "conflict",
                    f"card {card_id} is at rev {row['rev']}, not {expected_rev}; someone else changed it. "
                    "Read it again with list and retry",
                )
            stored: dict[str, Any] = dict(clean)
            if "links" in stored:
                stored["links"] = json.dumps(stored["links"], ensure_ascii=False)
            if "worker" in stored:
                if stored["worker"]:
                    stored["worker"] = json.dumps(stored["worker"])
                else:
                    stored["worker"] = None
            # "Done today" counts from when the card became done, not from its last edit.
            if "state" in clean and clean["state"] != row["state"]:
                if clean["state"] == "done":
                    stored["done_at"] = now
                else:
                    stored["done_at"] = None
            if stored:
                assignments: str = ", ".join(f"{key} = ?" for key in stored)
                conn.execute(
                    f"UPDATE cards SET {assignments}, updated_at = ?, rev = rev + 1 WHERE id = ?",
                    (*stored.values(), now, card_id),
                )
            event: dict[str, Any] = {k: v for k, v in clean.items() if k != "detail"}
            if "detail" in clean:
                event["detail_chars"] = len(clean["detail"])
            self._event(conn, card_id, now, actor, action, event)
            row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            return _row_to_card(row, include_detail=False)

    def close(self, card_id: Any, outcome: Any, *, note: Any = "", actor: str = "agent",
              closed_at: Optional[float] = None) -> dict[str, Any]:
        validate_id(card_id)
        if outcome not in OUTCOMES:
            raise TaskListError("invalid_args", f"outcome must be one of {', '.join(OUTCOMES)}")
        clean_note: str = _one_line("note", note, MAX_NOTE)
        now: float = self._clock()
        when: float = now
        if closed_at is not None:
            when = closed_at
        if not clean_note:
            clean_note = f"{outcome} via Task List {local_day(when)}"
        with self._write() as conn:
            self._purge(conn, now)
            row = conn.execute("SELECT rev FROM cards WHERE id = ? AND closed_at IS NULL", (card_id,)).fetchone()
            if row is None:
                raise TaskListError("not_found", f"no open card with id {card_id}; it may be closed already")
            conn.execute(
                "UPDATE cards SET closed_at = ?, outcome = ?, close_note = ?, closed_by = ?, updated_at = ?,"
                " rev = rev + 1 WHERE id = ?",
                (when, outcome, clean_note, actor, now, card_id),
            )
            self._event(conn, card_id, now, actor, "close", {"outcome": outcome, "note": clean_note})
        return {"id": card_id, "outcome": outcome, "note": clean_note}

    def record_event(self, card_id: str, actor: str, action: str, changes: dict[str, Any]) -> None:
        """Add a history entry for something that is not a stored card (a checklist line close)."""
        now: float = self._clock()
        with self._write() as conn:
            self._event(conn, card_id, now, actor, action, changes)

    def get(self, card_id: str, *, include_closed: bool = False, include_detail: bool = True) -> Optional[dict[str, Any]]:
        with self._conn() as conn:
            query: str = "SELECT * FROM cards WHERE id = ?"
            if not include_closed:
                query += " AND closed_at IS NULL"
            row = conn.execute(query, (card_id,)).fetchone()
            if row:
                return _row_to_card(row, include_detail=include_detail)
            return None

    def list(self, *, include_closed: bool = False, include_detail: bool = False,
             sweep: bool = True) -> list[dict[str, Any]]:
        """All open cards (and closed ones when asked), oldest first. ``sweep`` first closes cards that
        were done before today; read-only callers pass False."""
        if sweep:
            self.close_done_before_today()
        with self._conn() as conn:
            query: str = "SELECT * FROM cards"
            if not include_closed:
                query += " WHERE closed_at IS NULL"
            rows = conn.execute(query + " ORDER BY created_at, id").fetchall()
            return [_row_to_card(row, include_detail=include_detail) for row in rows]

    def close_done_before_today(self) -> int:
        """Close open cards that reached state done before the last local midnight ("Done today" ends)."""
        now: float = self._clock()
        midnight: float = local_midnight(now)
        with self._conn() as conn:
            stale = conn.execute(
                "SELECT COUNT(*) FROM cards WHERE closed_at IS NULL AND state = 'done' AND done_at < ?",
                (midnight,),
            ).fetchone()[0]
        if not stale or self._read_only:
            return 0
        with self._write() as conn:
            rows = conn.execute(
                "SELECT id, done_at FROM cards WHERE closed_at IS NULL AND state = 'done' AND done_at < ?",
                (midnight,),
            ).fetchall()
            for row in rows:
                note: str = f"done via Task List {local_day(row['done_at'])}"
                conn.execute(
                    "UPDATE cards SET closed_at = ?, outcome = 'done', close_note = ?, closed_by = 'system',"
                    " rev = rev + 1 WHERE id = ?",
                    (now, note, row["id"]),
                )
                self._event(conn, row["id"], now, "system", "close", {"outcome": "done", "note": note})
            return len(rows)

    def history(self, card_id: str) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT at, actor, action, changes FROM events WHERE card_id = ? ORDER BY seq", (card_id,)
            ).fetchall()
            return [{"at": r["at"], "actor": r["actor"], "action": r["action"],
                     "changes": json.loads(r["changes"])} for r in rows]

    # -- subagent runs ---------------------------------------------------------------------------

    def run_started(self, child_id: str, *, parent_session_id: Optional[str], goal: str, role: str,
                    pid: int) -> None:
        now: float = self._clock()
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO runs (child_id, parent_session_id, goal, role, started_at, stopped_at,"
                " status, pid) VALUES (?, ?, ?, ?, ?, NULL, 'running', ?)",
                (child_id, parent_session_id, goal[:2000], role[:100], now, pid),
            )

    def run_stopped(self, child_id: str, *, status: Optional[str]) -> None:
        now: float = self._clock()
        with self._write() as conn:
            conn.execute(
                "UPDATE runs SET stopped_at = ?, status = ? WHERE child_id = ? AND stopped_at IS NULL",
                (now, (status or "finished")[:40], child_id),
            )

    def active_runs(self, pid_alive: Callable[[int], bool]) -> list[dict[str, Any]]:
        """Runs with no stop event whose process is alive and that started less than 12 hours ago."""
        cutoff: float = self._clock() - RUN_MAX_AGE_SECONDS
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE stopped_at IS NULL AND started_at >= ? ORDER BY started_at", (cutoff,)
            ).fetchall()
        return [dict(row) for row in rows if row["pid"] is None or pid_alive(row["pid"])]

    # -- meta ------------------------------------------------------------------------------------

    def get_meta(self, key: str) -> Optional[str]:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            if row:
                return row["value"]
            return None

    def set_meta(self, key: str, value: str) -> None:
        with self._write() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
