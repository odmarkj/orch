# VM-Crash Session Durability

Problem: the Lima VM has been crashing repeatedly, and each time, the user's
mental model is "all sessions are gone." Scope of this plan, per discussion
2026-10-13: no auto-relaunch of iTerm tabs, no VM watchdog, interactive
(`c`/`w`) sessions only — bridges already have adequate crash recovery via
the janitor's stale-inflight timeout/retry.

## What already survives a crash (verified by reading, not assumed)

- Conversation history: Claude writes `.jsonl` logs under
  `~/.claude/projects/<encoded-cwd>/`, and `~/.claude` is a writable virtiofs
  mount (`lima/orch.yaml`) — same host path on both sides. A VM crash doesn't
  touch host disk, so every turn already flushed to the log survives.
- Worktree bookkeeping: the `worktrees` table lives in `~/.orch/state.db`,
  owned by the daemon, which runs on the **host** (launchd), not the VM.
  `~/.orch` is mounted read-only into the VM specifically so a VM-side
  process can never corrupt it (see the comment in `lima/orch.yaml` about the
  2026-09-28 WAL-deletion incident). Survives regardless of VM state.
- `orch/worktrees.py:cleanup_closed_session` no longer eagerly deletes a
  worktree in any outcome (`kept`, `kept-clean`, `kept-dirty`) — disk
  survives a "session ended" sweep either way, clean or dirty.
- `orch/sessions.py:list_resumable_sessions` (the `v` picker's data source)
  reads the jsonl dirs directly and reads `state.list_worktrees()` with **no
  status filter** — so a worktree row that got (mis)classified as
  `kept`/`kept-dirty` by a post-crash sweep still shows up in the picker as
  long as its directory exists on disk. Resume-ability itself isn't broken
  today.

## What's actually broken

1. **`OrchApp._do_refresh_session_cache` (orch/app.py:794) can't tell "VM
   crashed/rebooted" from "user closed every tab."** It only calls
   `vm_is_running()` — true/false — never anything that identifies *which*
   boot of the VM it's talking to. After a crash+restart, the 15s tick finds
   zero live pid files (correct: the old ones vanished with the VM's
   tmpfs/root disk) and runs exactly the same path as a deliberate close:
   - fires `fire_last_session_hook` for every project that had `was=True`
   - clears `.orch/status` and `.orch/waiting_for_input` (app.py:872-876)
   - sweeps every `WT_ACTIVE` worktree row through `cleanup_closed_session`,
     relabeling it `kept*` (app.py:830-856)

   None of this deletes anything, but it destroys the one piece of
   information that would tell the user *which* projects need a `v` press:
   after the sweep, a crash-interrupted session looks identical in the data
   model to one the user closed cleanly on purpose.

2. **Root (`c`) sessions have no durable "this was active" record at all.**
   Only `self._session_cache` (app.py:735), an in-memory dict inside the
   running TUI process. Worktree sessions at least get a DB row; root
   sessions get nothing durable — the *only* reason they're still resumable
   post-crash is that the `v` picker re-derives everything from the jsonl
   directory on every call, not from any "was this active" bookkeeping.

3. **Nothing surfaces "a crash happened, here's what to resume."** The user
   has to notice dead iTerm tabs, remember which projects they had open, and
   press `v` on each one by hand with no prompt telling them where to look.

4. **Minor:** `sessions.py:_scan_dir` skips a jsonl under 1024 bytes with no
   extractable preview ("too small to be worth showing"). A session crashed
   moments after it started has exactly that shape and would be silently
   dropped from the picker.

## Plan

### 1. Detect a VM reboot, not just "VM down"
Add `vm.vm_boot_id() -> str | None` — one more line tacked onto the existing
`vm_exec` round trip the 15s tick already makes
(`cat /proc/sys/kernel/random/boot_id`). Persist the last-seen id in
`~/.orch/` (host-durable, survives the VM dying) and compare each tick.
A changed id — including the common case where the VM already restarted
itself by the time the tick runs — is the one unambiguous signal that
whatever was running inside it is really gone, as opposed to a flaky SSH
round trip or the VM being deliberately stopped and not yet restarted.

### 2. Stop conflating "rebooted" with "closed" in the refresh tick
In `_do_refresh_session_cache`, branch on the boot-id check before running
today's detach sweep:
- **Reboot detected:** skip `fire_last_session_hook` and the
  `.orch/status` / `waiting_for_input` clear for every project that had a
  live session. Mark affected worktree rows with a new status,
  `WT_INTERRUPTED`, instead of running them through
  `cleanup_closed_session` (which is for genuine closes and decides
  keep-vs-GC based on commits/dirty state — irrelevant here, nothing closed
  on purpose). `list_worktrees()` is already status-agnostic so the `v`
  picker is unaffected either way; this is purely so the data honestly
  records "interrupted," not "closed."
- **No reboot, VM just unreachable this tick:** don't sweep yet — wait for
  it to come back and the boot-id comparison to resolve one way or the
  other. (Side benefit: fixes the existing case where a transient SSH
  hiccup could trigger the same "session ended" sweep as a real close.)
- **No reboot, sessions genuinely detached:** unchanged, today's path.

### 3. Give root (`c`) sessions the same durable record worktrees already have
Add a small table to `state.db`, e.g. `root_sessions(project_name, cwd,
last_seen_at, status)`, written whenever `_session_cache` flips a project to
`True` for the first time and cleared on a genuine detach. This is the
minimum needed so step 2 and step 4 can treat root and worktree sessions
the same way — today only worktrees have anything durable to mark
`WT_INTERRUPTED`.

### 4. Make "what to resume" visible, not just a one-shot notification
- Fire one `_osascript_notify` on reboot detection naming the affected
  projects (and branches, for worktree sessions) — reuses
  `iterm.py`'s existing notification helper.
- Add a 4th sidebar indicator state alongside `active`/`waiting`/`idle`
  (app.py:42) for "interrupted by VM restart, not yet resumed," cleared the
  moment the user actually resumes via `v` (`_resume_picked` already flips
  worktree rows back to `WT_ACTIVE`; extend it to clear the root-session
  marker too). This is what actually answers "let me press v and see them"
  — a glance at the sidebar shows which projects to check, rather than
  relying on memory or a transient macOS notification.

### 5. Close the small-jsonl visibility gap
In `_scan_dir`, a session present in the interrupted-set from step 3/4
should be force-included regardless of size — it's known to have existed,
not guessed at from file size. Everything else keeps today's heuristic.

## Explicitly out of scope (per discussion)
- No automatic iTerm tab reopen / auto `--resume` — the user wants to
  trigger resume themselves via `v`.
- No background watchdog that restarts the VM when nobody's using the TUI.
- No changes to bridge/headless crash recovery — the janitor's
  stale-inflight timeout + retry already covers that path adequately; a VM
  crash just makes it fire sooner than the timeout would've.

## Files touched
- `orch/vm.py` — `vm_boot_id()`
- `orch/app.py` — boot-id comparison + branch in `_do_refresh_session_cache`,
  new sidebar indicator state, `_resume_picked` clears the interrupted marker
- `orch/state.py` — `WT_INTERRUPTED` status, `root_sessions` table + CRUD
- `orch/sessions.py` — force-include interrupted sessions regardless of size
- `orch/worktrees.py` — unchanged (cleanup_closed_session stays "genuine
  close" only; the reboot path never calls it)

## Estimate
~250-350 LoC. Mostly in `app.py` (the refresh tick and sidebar) and a small
schema bump in `state.py`. No new background threads, no new daemon
behavior — all of it rides the existing 15s TUI tick.
