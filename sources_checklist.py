"""Checklist source: every unticked ``- [ ]`` line of a markdown file the user lists is a read-only card.

Line format: fields split on `` | ``. With ``columns`` (for example ``date,area,text``) the first fields
are read by position. Without it, a leading date or ``nudge <date>`` field sets the date, fields that
fully match an ``ignore_fields`` regex are never the title, the first remaining non-URL field is the
title, and the other fields go to ``next``. URLs become links (at most 3).

Card id: ``<checklist id>-`` plus the first 8 hex digits of the sha1 of the task text (with columns:
the column fields joined by ``|``), with ``-2``, ``-3`` for repeats in one file. Editing the notes of
a line keeps its id.

Closing ticks the line (``[ ]`` -> ``[x]``) and appends `` | <outcome> via Task List <date>``. Every
other byte of the file stays the same. The write only happens if the file still holds the bytes that
were read (up to 3 tries), and never if the file is not valid UTF-8.
"""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any, Mapping, Optional

from .store import TaskListError

MAX_FILE_BYTES: int = 1_000_000
MAX_LINE_LINKS: int = 3
OPEN_LINE_RE = re.compile(r"^(\s*-\s)\[ \]\s?(.*)$")
URL_RE = re.compile(r"https?://[^\s|)\]>\"'`]+")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
LEADING_DATE_RE = re.compile(r"(?:nudge\s+)?(\d{4}-\d{2}-\d{2})", re.IGNORECASE)
MD_LINK_RE = re.compile(r"\[[^\]]*\]\(https?://[^)]+\)")
LINK_LABELS: dict[str, str] = {
    "slack.com": "Slack", "mail.google.com": "Gmail", "linear.app": "Linear", "github.com": "GitHub",
    "docs.google.com": "Doc", "trello.com": "Trello", "notion.so": "Notion", "atlassian.net": "Jira",
}


def short_title(text: str, limit: int = 140) -> str:
    """First sentence of the task text, cut at a word boundary to ``limit`` characters."""
    text = re.sub(r"\s+", " ", text).strip()
    sentence: str = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    if len(sentence) <= limit:
        return sentence
    return sentence[:limit].rsplit(" ", 1)[0] + "…"


def link_for(url: str) -> dict[str, str]:
    host: str = re.sub(r"^https?://([^/]+).*", r"\1", url).lower()
    label: str = next((v for k, v in LINK_LABELS.items() if host == k or host.endswith("." + k)), host)
    return {"label": label, "url": url}


def links_for(urls: list[str]) -> list[dict[str, str]]:
    """Link dicts for the URLs, numbering repeated labels ("Gmail", "Gmail 2")."""
    out: list[dict[str, str]] = []
    seen: dict[str, int] = {}
    for url in urls:
        link: dict[str, str] = link_for(url)
        seen[link["label"]] = seen.get(link["label"], 0) + 1
        if seen[link["label"]] > 1:
            link["label"] += f" {seen[link['label']]}"
        out.append(link)
    return out


def url_key(url: str) -> str:
    """What a URL points at, for dedupe: a Linear issue key, a Slack channel + message, else the URL
    without a trailing slash."""
    linear = re.match(r"https?://linear\.app/([^/]+)/issue/([A-Za-z]+-\d+)", url)
    if linear:
        return "linear:" + "/".join(linear.groups()).lower()
    slack = re.match(r"https?://[^/]+\.slack\.com/archives/(\w+)/(p\d+)", url)
    if slack:
        return "slack:" + "/".join(slack.groups())
    return url.rstrip("/")


def _ignored(field: str, patterns: list[re.Pattern[str]]) -> bool:
    return any(p.fullmatch(field) for p in patterns)


def parse_line(checklist: Mapping[str, Any], body: str, today: datetime.date, older_days: int) -> Optional[dict[str, Any]]:
    """Card for one unticked line (the text after ``- [ ] ``), or None when the line has no task text."""
    fields: list[str] = [f.strip() for f in body.split(" | ") if f.strip()]
    if not fields:
        return None
    urls: list[str] = list(dict.fromkeys(u.rstrip(".,;:!?") for u in URL_RE.findall(body)))
    columns: list[str] = checklist["columns"]
    area: str = checklist["area"]
    date: str = ""
    text: str
    rest: list[str]
    if columns and len(fields) >= len(columns) and ("date" not in columns or DATE_RE.match(fields[columns.index("date")])):
        named: dict[str, str] = dict(zip(columns, fields))
        text = named["text"]
        date = named.get("date", "")[:10]
        area = named.get("area", area)
        rest = fields[len(columns):]
        key: str = "|".join(fields[: len(columns)])
    else:
        leading = LEADING_DATE_RE.fullmatch(fields[0])
        if leading:
            date = leading.group(1)
            fields = fields[1:]
        candidates: list[str] = [f for f in fields if not _ignored(f, checklist["ignore_fields"]) and not URL_RE.fullmatch(f)]
        if not candidates:
            return None
        text = candidates[0]
        rest = [f for f in fields if f is not text]
        key = text
        if not date:
            found = DATE_RE.search(body)
            date = ""
            if found:
                date = found.group(0)
    notes: list[str] = [f for f in rest if not URL_RE.fullmatch(f) and not MD_LINK_RE.fullmatch(f)]
    days: Optional[int] = None
    if date:
        try:
            days = (today - datetime.date.fromisoformat(date)).days
        except ValueError:
            date = ""
    # Age counts only for past dates; a future date is a planned nudge.
    age: Optional[int] = None
    if days is not None and days >= 0:
        age = days
    nudge: str = ""
    if date and age is None:
        nudge = date
    return {
        "id": f"{checklist['id']}-{hashlib.sha1(key.encode()).hexdigest()[:8]}",
        "title": short_title(text),
        "area": area,
        "next": " · ".join(notes)[:300],
        "detail": body,
        "links": links_for(urls[:MAX_LINE_LINKS]),
        "date": date,
        "age_days": age,
        "nudge": nudge,
        "older": age is not None and age > older_days,
    }


def open_lines(checklist: Mapping[str, Any], text: str, today: datetime.date, older_days: int) -> list[tuple[int, dict[str, Any]]]:
    """(line index, card) for every unticked line, in file order. Lines are split on "\\n" only, so the
    index matches ``close``. A line that fails to parse is skipped."""
    out: list[tuple[int, dict[str, Any]]] = []
    seen: dict[str, int] = {}
    for index, line in enumerate(text.split("\n")):
        match = OPEN_LINE_RE.match(line.rstrip("\r"))
        if not match:
            continue
        try:
            card: Optional[dict[str, Any]] = parse_line(checklist, match.group(2), today, older_days)
        except Exception:
            card = None
        if card is None:
            continue
        count: int = seen.get(card["id"], 0) + 1
        seen[card["id"]] = count
        if count > 1:
            card["id"] += f"-{count}"
        out.append((index, card))
    return out


def resolve_path(path: str) -> Path:
    """The configured path with ``~`` and variables expanded and symlinks resolved, so a close
    rewrites the real file instead of replacing a symlink."""
    return Path(os.path.expandvars(os.path.expanduser(path))).resolve()


def read_checklist(path: Path) -> bytes:
    """The file's bytes; only regular ``.md`` files up to 1 MB are read."""
    if path.suffix.lower() != ".md":
        raise TaskListError("invalid_args", f"{path.name} is not a .md file")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise TaskListError("invalid_args", f"{path.name} is not a regular file")
    if info.st_size > MAX_FILE_BYTES:
        raise TaskListError("invalid_args", f"{path.name} is larger than 1 MB")
    return path.read_bytes()


class ChecklistSource:
    """One configured checklist file."""

    def __init__(self, checklist: Mapping[str, Any], older_days: int) -> None:
        self.checklist: Mapping[str, Any] = checklist
        self.id: str = f"checklist:{checklist['id']}"
        self.label: str = checklist["label"]
        self.older_days: int = older_days
        self.path: Path = resolve_path(checklist["path"])

    def owns(self, card_id: str) -> bool:
        return card_id.startswith(self.checklist["id"] + "-")

    def cards(self, today: datetime.date) -> list[dict[str, Any]]:
        if not self.path.is_file():
            raise TaskListError("not_found", f"{self.label}: file not found")
        text: str = read_checklist(self.path).decode("utf-8", errors="replace")
        rows: list[dict[str, Any]] = [card for _, card in open_lines(self.checklist, text, today, self.older_days)]
        for row in rows:
            row["group"] = self.checklist["id"]
        return sorted(rows, key=lambda r: r["date"], reverse=True)  # newest first, undated last

    def close(self, card_id: str, outcome: str, today: datetime.date) -> dict[str, Any]:
        """Tick the line; returns a snapshot ``{title, checklist}`` for the history."""
        note: str = f"{outcome} via Task List {today.isoformat()}"
        for _attempt in range(3):
            if not self.path.is_file():
                raise TaskListError("not_found", f"{self.label}: file not found")
            original: bytes = read_checklist(self.path)
            try:
                text: str = original.decode("utf-8")
            except UnicodeDecodeError:
                raise TaskListError("checklist_changed", f"{self.path.name} is not valid UTF-8; nothing was changed")
            match: Optional[tuple[int, dict[str, Any]]] = next(
                ((i, c) for i, c in open_lines(self.checklist, text, today, self.older_days) if c["id"] == card_id), None)
            if match is None:
                raise TaskListError("not_found", f"no open line with id {card_id} in {self.label}; it may have been edited or closed")
            index, card = match
            lines: list[str] = text.split("\n")
            body: str = lines[index].rstrip("\r")
            ending: str = lines[index][len(body):]
            lines[index] = body.replace("[ ]", "[x]", 1) + f" | {note}" + ending
            if _replace_file(self.path, original, "\n".join(lines).encode("utf-8")):
                return {"title": card["title"], "checklist": self.checklist["id"]}
        raise TaskListError("checklist_changed", f"{self.label} kept changing while closing {card_id}; try again")


def _replace_file(path: Path, original: bytes, new: bytes) -> bool:
    """Write ``new`` over ``path`` atomically, only if the file still holds ``original``."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".task-list.tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, path.stat().st_mode & 0o7777)
        if path.read_bytes() != original:
            return False
        os.replace(tmp, path)
        return True
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
