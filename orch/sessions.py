"""Resumable Claude session discovery for the orch TUI `v` (Resume) picker.

A *session* is one ``.jsonl`` conversation log that Claude Code writes under::

    ~/.claude/projects/<cwd-with-slashes-as-dashes>/<session-uuid>.jsonl

Claude keys ``--resume`` on the working directory, so to resume a session we
relaunch ``claude --resume <session_id>`` from that session's original cwd —
which means the directory must still exist on disk.

We surface two kinds of session for a project:

  * ``root``     — cwd is the project root (the ``c`` shortcut). Every ``c``
                   press lands here, so the root dir accumulates them.
  * ``worktree`` — cwd is a ``w`` worktree, tracked in the ``worktrees`` table.
                   The table supplies the branch, base branch, and status, and
                   lets us skip worktrees whose directory was removed (their
                   history isn't resumable because the cwd is gone).

This module is pure host-filesystem reads (the TUI runs on the macOS host where
``Path.home()`` is the real ``~/.claude`` that the VM shares via virtiofs), plus
a read of the worktrees table. It is safe to call from the TUI process, which
already owns a state connection.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import state

if TYPE_CHECKING:
    from .models import Project


# Bound the work: how many newest sessions to surface per source, and how many
# lines to scan in a single .jsonl before giving up on a human-readable preview.
_MAX_PER_SOURCE = 50
_PREVIEW_SCAN_LINES = 300
_PREVIEW_MAX_CHARS = 100
# Titles: Claude Code appends an `ai-title` record (and `custom-title` after a
# `/rename`) repeatedly through a log, so the newest one is near the end. Logs
# reach several MB, so read only this much of the tail, then fall back to the
# head if the tail had none.
_TITLE_TAIL_BYTES = 256 * 1024
_TITLE_MAX_CHARS = 80


@dataclass
class SessionEntry:
    """One resumable Claude conversation."""

    session_id: str
    cwd: Path                 # original working dir — `claude --resume` runs here
    kind: str                 # "root" | "worktree"
    summary: str              # one-line human preview (first user message)
    mtime: float              # last-modified epoch seconds (for sort + age)
    jsonl_path: Path
    # Worktree-only metadata (None for root sessions):
    wt_id: str | None = None
    branch: str | None = None
    base_branch: str | None = None
    wt_status: str | None = None
    # The name Claude Code shows on the window: a `/rename` title if the user
    # set one, else Claude's auto-generated title. "" when the log has neither.
    title: str = ""


def _projects_base() -> Path:
    return Path.home() / ".claude" / "projects"


def claude_project_dirname(path: Path | str) -> str:
    """Encode a cwd the way Claude Code names its project dir.

    Claude Code replaces every character that isn't `[A-Za-z0-9]` with `-`
    — not just `/`. A worktree cwd like
    `/Users/j/Apps/.orch-worktrees/foo/wt_abc123` has a `.` (in
    `.orch-worktrees`) and a `_` (in `wt_abc123`), both of which must become
    `-` too, or the computed dir never matches the one Claude actually
    writes to (verified against `~/.claude/projects/` on disk).
    """
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _jsonl_dir_for(cwd: Path | str) -> Path:
    return _projects_base() / claude_project_dirname(cwd)


def _first_user_preview(jsonl_path: Path) -> str:
    """Cheap one-line preview: the first human message in the conversation.

    Reads line-by-line and stops at the first user text block (usually within
    the first few lines), or after _PREVIEW_SCAN_LINES. Returns "" if none.
    """
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i >= _PREVIEW_SCAN_LINES:
                    break
                line = line.strip()
                if not line or '"user"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "user":
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                text = ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            text = item.get("text", "")
                            if text.strip():
                                break
                text = text.strip()
                if not text:
                    continue
                # Collapse to the first non-empty line, trim slash-command noise.
                first_line = next(
                    (ln.strip() for ln in text.splitlines() if ln.strip()), ""
                )
                if len(first_line) > _PREVIEW_MAX_CHARS:
                    first_line = first_line[: _PREVIEW_MAX_CHARS - 1] + "…"
                return first_line
    except OSError:
        pass
    return ""


def _titles_in(lines) -> tuple[str, str]:
    """Latest (custom_title, ai_title) found in an iterable of JSONL lines."""
    custom = ai = ""
    for line in lines:
        if '-title"' not in line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue  # e.g. the partial first line of a tail read
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "custom-title" and isinstance(obj.get("customTitle"), str):
            custom = obj["customTitle"].strip() or custom
        elif obj.get("type") == "ai-title" and isinstance(obj.get("aiTitle"), str):
            ai = obj["aiTitle"].strip() or ai
    return custom, ai


def _session_title(jsonl_path: Path) -> str:
    """The session's name as Claude Code shows it: `/rename` title, else AI title.

    Reads the last _TITLE_TAIL_BYTES (where the newest title record is), and
    only if that has no title, the first _PREVIEW_SCAN_LINES lines. A
    custom title anywhere wins over an AI title.
    """
    try:
        with jsonl_path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - _TITLE_TAIL_BYTES))
            tail = fh.read().decode("utf-8", errors="replace").splitlines()
            custom, ai = _titles_in(tail)
            if size > _TITLE_TAIL_BYTES and not (custom and ai):
                fh.seek(0)
                head = []
                for i, raw in enumerate(fh):
                    if i >= _PREVIEW_SCAN_LINES:
                        break
                    head.append(raw.decode("utf-8", errors="replace"))
                h_custom, h_ai = _titles_in(head)
                custom, ai = custom or h_custom, ai or h_ai
    except OSError:
        return ""
    title = " ".join((custom or ai).split())
    if len(title) > _TITLE_MAX_CHARS:
        title = title[: _TITLE_MAX_CHARS - 1] + "…"
    return title


def _scan_dir(jsonl_dir: Path) -> list[tuple[str, Path, float, str, str]]:
    """Return (session_id, jsonl_path, mtime, preview, title) for each log.

    Empty/aborted logs (no extractable preview AND tiny on disk) are skipped —
    they carry no resumable conversation worth showing.
    """
    if not jsonl_dir.is_dir():
        return []
    rows: list[tuple[str, Path, float, str, str]] = []
    files = [p for p in jsonl_dir.glob("*.jsonl") if p.is_file()]
    # Newest first, and cap so a busy project doesn't blow the scan budget.
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for path in files[:_MAX_PER_SOURCE]:
        try:
            st = path.stat()
        except OSError:
            continue
        preview = _first_user_preview(path)
        if not preview and st.st_size < 1024:
            continue
        rows.append((
            path.stem, path, st.st_mtime, preview or "(no preview)",
            _session_title(path),
        ))
    return rows


def list_resumable_sessions(project: "Project") -> list[SessionEntry]:
    """All resumable sessions for a project — root and worktree — newest first.

    Sessions are de-duplicated by id (a session id belongs to exactly one cwd).
    Worktree sessions whose directory no longer exists are omitted.
    """
    entries: list[SessionEntry] = []
    seen: set[str] = set()

    # ── Root (`c`) sessions ────────────────────────────────────────────────
    root_dir = _jsonl_dir_for(project.path)
    for sid, path, mtime, preview, title in _scan_dir(root_dir):
        if sid in seen:
            continue
        seen.add(sid)
        entries.append(SessionEntry(
            session_id=sid, cwd=project.path, kind="root",
            summary=preview, mtime=mtime, jsonl_path=path, title=title,
        ))

    # ── Worktree (`w`) sessions ────────────────────────────────────────────
    for row in state.list_worktrees(project=project.name):
        wt_path = row.get("worktree_path")
        if not wt_path or not Path(wt_path).is_dir():
            continue  # dir removed → cwd gone → not resumable
        jsonl_dir = Path(row.get("jsonl_dir") or _jsonl_dir_for(wt_path))
        for sid, path, mtime, preview, title in _scan_dir(jsonl_dir):
            if sid in seen:
                continue
            seen.add(sid)
            entries.append(SessionEntry(
                session_id=sid, cwd=Path(wt_path), kind="worktree",
                summary=preview, mtime=mtime, jsonl_path=path,
                wt_id=row.get("id"), branch=row.get("branch"),
                base_branch=row.get("base_branch"), wt_status=row.get("status"),
                title=title,
            ))

    entries.sort(key=lambda e: e.mtime, reverse=True)
    return entries
