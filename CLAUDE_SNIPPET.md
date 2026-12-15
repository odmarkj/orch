# Orch integration snippet

Add this block to the CLAUDE.md of every project you want orch to track:

```markdown
## Orch integration

After every response, overwrite `.orch/status` with exactly one present-tense
sentence describing what you are currently doing. No preamble, no punctuation
beyond the sentence itself, one line only.

Examples:
- Scraping attendee data from site 3 of 5, parsing JSON response
- Waiting for build to complete before running integration tests
- Refactoring the SMS outreach sequence, extracting send logic into service class

When you need input from the developer, write your question to
`.orch/waiting_for_input` (one file, plain text). The orchestrator will send a
macOS notification and open your session automatically. When you get the answer,
delete the file.

If `.orch/pending_task` exists when you start, read it, delete it, and treat
its contents as your current task.

When working through TODOS.md:
- Mark items you start with `- [~]` (in progress)
- Mark completed items with `- [x]` (done)
- Work through items in the order they appear unless a specific task overrides

When you finish a task and have no more work to do, clear `.orch/status` by
writing an empty string. This tells the orchestrator you are idle and ready for
the next task.
```

Claude will update these files automatically. Orch reads them in real time to
show live status, fire notifications, and track progress — zero LLM calls.

## Web fetching

The fetch service on `127.0.0.1:9876` is orch-owned and shared by every
project. Its contract is unchanged from before orch adopted it, so any
CLAUDE.md already documenting it stays correct. Two things are worth adding to
the block describing it:

```markdown
`status` is `done | cached | blocked | failed`. A missing credential is
reported as `status: "failed"` with `error_class: "not_configured"` — it is a
gap in the fetch service, **not** the site blocking you. Do not retry it or
route around it; fix the configuration. `GET /status` lists which tiers are
live and what each dead one is waiting for.

If the daemon is down, fall back to WebFetch. Bring it back with
`orch fetch restart`, and diagnose with `orch fetch doctor`.
```

Do not install a systemd unit for port 9876 from a project. orch provisions
the service; projects call it.

## USB serial / firmware devices

A USB device plugged into the Mac cannot appear inside the VM — `vmType: vz`
has no generic USB passthrough, and Lima has no USB stanza. Do not go looking
for `/dev/ttyUSB*`, do not try to install a CH340/CP210x driver in the guest,
and do not build a `socat` PTY bridge: a PTY has no modem-control lines, so it
monitors fine and fails every firmware upload silently.

Use `orch serial` instead. It works from inside the VM and needs nothing
installed here:

```bash
orch serial status                              # device + reset budget
orch serial devices                             # what's attached
orch serial monitor --baud 9600 --seconds 30    # stream output
orch serial flash build/firmware.bin --addr 0x10000
orch serial backup flash-backup.bin --size 0x400000
orch serial reset [--bootloader]
orch serial doctor                              # names the broken link
```

Rules that matter:

- **Resets are rate-limited (60 s) on purpose.** A reset can cost a cellular
  re-attach and minutes of 3GPP backoff. A `429` with `retry_after_s` is the
  service protecting the hardware — wait, do not loop, and do not reach for
  `--force` unless you know why you need it.
- **Firmware paths must be under `~/Apps`**, which is mounted at the same
  absolute path on the host and here, so a build needs no copying. A path
  outside it is refused.
- **Back up before writing**: `orch serial backup` first. Flash writes erase.
- Flashing several images in one call costs one reset, not one per image.
- If it is unreachable, say so and stop — the fix is `orch serial install` on
  the macOS **host**, which is not something you can do from here.
- **Check `monitor`'s exit code, not just elapsed time.** A device flash's
  own auto-reset can leave the bridge relaying zero bytes while every
  liveness check still reports healthy — no exception, `doctor` green,
  `monitor`'s subprocess still exits normally. `monitor` now self-heals that
  (forces a server-side reopen after a few idle seconds post-connect) and,
  if that still produces nothing, exits **1** with a message on stderr
  saying so. Treat that nonzero exit as "the bridge failed," not as
  "the device never booted" — a boot-sentinel watcher that only ever reads
  elapsed wall-clock time against its own timeout cannot tell those apart,
  and mistaking the former for the latter is exactly what deleted a
  real, booting device's record in production once already.
- **A merge to serialsvc is not live until the host restarts it.** The
  launchd agent is a long-running process; pulling new source on disk does
  not make it re-import anything. After a serialsvc fix lands on `main`,
  someone needs to run, on the host: `orch serial restart` (source-only
  changes) or `orch serial install --upgrade` (a pyserial/esptool version
  bump). `doctor` cannot tell you this is needed — it checks the files
  import cleanly and the agent is loaded, not which code the already-running
  process has in memory.

## Reference projects

All projects under `~/Apps/` are accessible at their original paths inside the
Lima VM. This lets Claude look at other projects when you say things like
"look at how project X does it" or "reuse the parser from Y".

Use `--allowedDirectories` to control write access — reference projects are
readable but writes are scoped to the current project.

## Cross-project bridge

Add this to the CLAUDE.md of projects that should be able to communicate:

```markdown
## Cross-project bridge

When you identify an issue, question, or need related to another orch-managed
project, submit a bridge request via the `orch bridge` CLI. It posts to the
orch daemon over HTTP, which atomically queues the request, runs a subagent on
a worktree of the target project, and reports status back.

This works from inside the Lima VM. The CLI auto-resolves the daemon at
`host.lima.internal:7777` when run from the VM, and `127.0.0.1:7777` when run
on the macOS host. Override with `ORCH_DAEMON_HOST` if needed.

\```bash
orch bridge submit \\
  --target project-name \\
  --intent fix \\
  --summary "Brief one-line description" \\
  --context-file ./context.md \\
  --request-file ./request.md \\
  [--relevant-file path/to/file] [--relevant-file ...] \\
  [--parent-id br_...]   # only when this is a sub-request of an existing bridge
\```

The command returns immediately with a bridge id (`br_...`). Use it to check
progress:

\```bash
orch bridge status br_...   # full record + event log
orch bridge list            # everything you've submitted
orch bridge cancel br_...   # cancel pending or kill an inflight worker
orch bridge retry  br_...   # resubmit a failed bridge as a new record
\```

**Intents:**
- `fix` — Request code changes in the target project (creates a branch and PR)
- `review` — Ask for a review of code or approach (returns feedback text)
- `query` — Ask a question about the target project (returns answer text)
- `inform` — One-way notification, no response expected

**Payload size — put long detail in a file.** Keep `--context` and `--request`
to roughly a page each. Both projects share the VM filesystem, so for anything
longer (logs, diffs, full reports) write it to a file and reference the path
from the request — `/tmp/my-report.md` is readable by the target's agent, and
a path costs a line instead of ten kilobytes. This is a convention, not a hard
cap: the prompt is handed to the target agent over stdin, so a long request
will be delivered, it just makes for a worse brief.

If a bridge ever comes back `[permanent]` saying the request could not be
delivered, that is this limit being hit somewhere it still bites. Resubmitting
the same bytes cannot help — shorten the request, move the bulk into a file,
and submit again.

The daemon enforces per-target serialization (one bridge per target at a time
by default), retries transient failures automatically (a timeout is not
retried; its error says how to resume), and rejects requests
when the target project disables bridges via its `.orch/project.toml`. After
submitting, continue your current work — you do not need to wait. Poll
`orch bridge status <id>` only if a follow-up depends on the result.

If you fire a bridge while *handling* one (i.e. the bridge subagent itself
needs help from a third project), pass `--parent-id` with the id of the bridge
that's calling you. The daemon tracks depth automatically and rejects chains
that grow too deep. Never compute or pass a depth value yourself.

The legacy file-based protocol (`.orch/bridge_request`,
`.orch/bridge_responses/`, `.orch/_bridge_depth`) was removed — `orch bridge
submit` is the only supported path.
```
