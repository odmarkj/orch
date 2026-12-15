"""Regression tests for the `v` (resume) picker's session discovery.

The bug (found 2026-10-13): orch computed the Claude Code project-log
directory as `cwd.replace("/", "-")`, but Claude Code actually replaces
*every* non-alphanumeric character with `-`. Every worktree cwd contains
`.orch-worktrees` (a dot) and `wt_<id>` (an underscore), so the computed
directory never matched the one Claude actually wrote to — worktree
sessions were always invisible to the resume picker and to the live
status watcher, even though their `.jsonl` logs existed right next to the
(empty) directory orch was looking in.

Verified against real directories under `~/.claude/projects/` for a
worktree whose cwd was
`/Users/joshuaodmark/Apps/.orch-worktrees/orch/wt_01a136ab11f8cd5da950`:
Claude Code wrote to
`-Users-joshuaodmark-Apps--orch-worktrees-orch-wt-01a136ab11f8cd5da950`
(note the doubled `-orch` from the `.` and the dashed `wt-...` from the
`_`), while the old `/`-only replace computed
`-Users-joshuaodmark-Apps-.orch-worktrees-orch-wt_01a136ab11f8cd5da950` —
a directory Claude never writes to.
"""

import json

from orch.models import Project
from orch.sessions import claude_project_dirname, list_resumable_sessions
import orch.sessions as sessions_mod
import orch.state as state


def test_claude_project_dirname_dashes_dots_and_underscores():
    cwd = "/Users/joshuaodmark/Apps/.orch-worktrees/orch/wt_01a136ab11f8cd5da950"
    assert claude_project_dirname(cwd) == (
        "-Users-joshuaodmark-Apps--orch-worktrees-orch-wt-01a136ab11f8cd5da950"
    )


def test_claude_project_dirname_plain_path_unchanged_but_for_slashes():
    # No dots/underscores: old and new behavior agree here, so this must
    # keep working exactly as before.
    cwd = "/Users/joshuaodmark/Apps/orch"
    assert claude_project_dirname(cwd) == "-Users-joshuaodmark-Apps-orch"


def _write_session(jsonl_dir, session_id: str, preview_text: str) -> None:
    jsonl_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps({
        "type": "user",
        "message": {"content": [{"type": "text", "text": preview_text}]},
    })
    (jsonl_dir / f"{session_id}.jsonl").write_text(line + "\n")


def test_list_resumable_sessions_finds_worktree_session_with_dotted_path(
    tmp_path, monkeypatch,
):
    """End-to-end: a worktree cwd with a `.` and `_` must resolve to the
    same directory Claude Code actually wrote its log into.
    """
    projects_base = tmp_path / "claude_home" / ".claude" / "projects"
    monkeypatch.setattr(sessions_mod, "_projects_base", lambda: projects_base)

    project_path = tmp_path / "Apps" / "demo"
    project_path.mkdir(parents=True)
    project = Project(path=project_path)

    wt_path = tmp_path / "Apps" / ".orch-worktrees" / "demo" / "wt_abc123"
    wt_path.mkdir(parents=True)

    real_jsonl_dir = projects_base / claude_project_dirname(wt_path)
    _write_session(real_jsonl_dir, "sess-1", "hello from the worktree")

    monkeypatch.setattr(
        state, "list_worktrees",
        lambda project=None: [{
            "id": "wt_abc123",
            "worktree_path": str(wt_path),
            "jsonl_dir": None,  # forces the fallback through _jsonl_dir_for
            "branch": "feature",
            "base_branch": "main",
            "status": "kept-clean",
        }],
    )

    entries = list_resumable_sessions(project)

    assert len(entries) == 1
    entry = entries[0]
    assert entry.session_id == "sess-1"
    assert entry.kind == "worktree"
    assert entry.summary == "hello from the worktree"
    assert entry.cwd == wt_path


# ── Session titles (the name Claude Code shows on the window) ─────────────────

def _jl(obj) -> str:
    return json.dumps(obj) + "\n"


def _user(text: str) -> str:
    return _jl({"type": "user", "message": {"content": [{"type": "text", "text": text}]}})


def test_session_title_reads_ai_title(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(
        _user("can you look at this blade")
        + _jl({"type": "ai-title", "aiTitle": "Delrin RC blade design for Carvera"})
    )
    assert sessions_mod._session_title(p) == "Delrin RC blade design for Carvera"


def test_custom_title_beats_ai_title_and_latest_wins(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(
        _jl({"type": "custom-title", "customTitle": "old name"})
        + _jl({"type": "ai-title", "aiTitle": "AI name"})
        + _jl({"type": "custom-title", "customTitle": "My rename"})
        + _jl({"type": "ai-title", "aiTitle": "Later AI name"})
    )
    assert sessions_mod._session_title(p) == "My rename"


def test_session_title_found_in_tail_of_large_log(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions_mod, "_TITLE_TAIL_BYTES", 200)
    p = tmp_path / "s.jsonl"
    p.write_text(
        _user("first") + _user("x" * 2000)
        + _jl({"type": "ai-title", "aiTitle": "Tail title"})
    )
    assert sessions_mod._session_title(p) == "Tail title"


def test_session_title_falls_back_to_head_of_large_log(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions_mod, "_TITLE_TAIL_BYTES", 200)
    p = tmp_path / "s.jsonl"
    p.write_text(
        _jl({"type": "ai-title", "aiTitle": "Head title"})
        + "".join(_user("y" * 300) for _ in range(5))
    )
    assert sessions_mod._session_title(p) == "Head title"


def test_session_title_empty_when_absent(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(_user("hello"))
    assert sessions_mod._session_title(p) == ""


def test_list_resumable_sessions_carries_title(tmp_path, monkeypatch):
    projects_base = tmp_path / ".claude" / "projects"
    monkeypatch.setattr(sessions_mod, "_projects_base", lambda: projects_base)
    monkeypatch.setattr(state, "list_worktrees", lambda project=None: [])
    project_path = tmp_path / "Apps" / "demo"
    project_path.mkdir(parents=True)
    d = projects_base / claude_project_dirname(project_path)
    d.mkdir(parents=True)
    (d / "sess-1.jsonl").write_text(
        _user("first sentence") + _jl({"type": "ai-title", "aiTitle": "Dual 4K camera capture test plan"})
    )
    [entry] = list_resumable_sessions(Project(path=project_path))
    assert entry.summary == "first sentence"
    assert entry.title == "Dual 4K camera capture test plan"
