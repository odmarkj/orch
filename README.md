<p align="center">
  <img src="assets/orch-logo.svg" alt="orch — claude session orchestrator" width="400">
</p>

<p align="center">
  <em>You are the team. Orch is your ops layer.</em>
</p>

<p align="center">
  <a href="https://github.com/odmarkj/orch/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/version-0.2.0-green.svg" alt="Version: 0.2.0">
  <img src="https://img.shields.io/badge/python-%3E%3D3.11-brightgreen.svg" alt="Python: >=3.11">
  <img src="https://img.shields.io/badge/platform-macOS-lightgrey.svg" alt="Platform: macOS">
  <a href="TODO-buymeacoffee-url"><img src="https://img.shields.io/badge/Buy%20Me%20A%20Coffee-donate-yellow.svg?logo=buy-me-a-coffee&logoColor=white" alt="Buy Me A Coffee"></a>
</p>

<p align="center">
  <a href="#who-this-is-for">Who This Is For</a> &bull;
  <a href="#quick-start">Quick Start</a> &bull;
  <a href="#how-it-works">How It Works</a> &bull;
  <a href="#architecture">Architecture</a> &bull;
  <a href="#cli-commands">CLI Commands</a> &bull;
  <a href="#interface-shortcuts">Interface Shortcuts</a> &bull;
  <a href="#getting-started">Getting Started</a> &bull;
  <a href="#billing--subscription-usage">Billing</a> &bull;
  <a href="#contributing">Contributing</a>
</p>

---

## Who this is for

You're one person — or maybe two or three — shipping real products. Not a 20-person team with dedicated DevOps, a QA department, and CI pipelines that someone else maintains. **You** write the code, run the dev server, test locally, fix the bug, push to production, and handle the customer email that comes in while you're doing all of that. Across multiple projects.

Claude Code changed the game — you can move faster than ever. But now the bottleneck isn't writing code. It's everything around it:

- **You're the context switch.** Five projects open, five terminal tabs, five different states of "where was I?" You `cd` between them, re-read the last commit, try to remember what you were doing. The overhead eats the speed Claude gave you.
- **You can't see what's happening.** Claude is running in one tab. Is it done? Is it stuck waiting for a yes/no? Is it spinning on a bad approach? You won't know until you check — and you're in another tab.
- **Permission prompts kill flow.** Claude asks to write a file. You approve. Claude asks to run a test. You approve. Claude asks to edit another file. Twenty interruptions into a task that should have been autonomous.
- **Nothing tells you what matters.** Ten projects, ten TODO lists, ten different levels of "almost shipped." You pick whatever feels urgent, not what actually moves the needle. Three projects sit in MVP purgatory for weeks.
- **Local iteration has no structure.** You test by hand, eyeball the output, push when it looks right. There's no feedback loop between "Claude wrote code" and "this actually works" that doesn't involve you sitting there watching.

### Where orch fits

Orch is the ops layer for the person who is the team. It doesn't assume you have CI. It doesn't assume someone else reviews your PRs. It gives you a single terminal where every project is visible, every Claude session is tracked, and the work that matters floats to the top.

| Your day without orch | Your day with orch |
|-------------|-----------|
| Open five terminal tabs, `cd` into each project, try to remember where you left off | Open orch. Every project is there. Status dots show what's running, what's waiting, what's idle. |
| Claude asks permission 20 times during a refactor. You babysit the tab. | Claude runs in an isolated VM session with full permissions. You check back when it's done. |
| A Claude session needs input. You don't notice for 40 minutes. | macOS notification fires. iTerm2 tab opens with the session resumed. You answer, move on. |
| You start the day staring at ten projects. Pick one based on gut feeling. | `orch plan` reads every project's stage, stall score, pending todos, and tells you the three that matter today. |
| A project sits in "almost done" for three weeks because nothing reminds you. | Stall detection flags it. Launch debt score rises. The day planner keeps surfacing it until you ship or kill it. |
| You want to knock out five small tasks but can only run one Claude at a time. | Press `g`. Orch dispatches them in parallel — three at once, each in its own worktree — and opens PRs when they're done. |

---

## Quick Start

```bash
# Clone and install
git clone https://github.com/odmarkj/orch.git
cd orch
pip install -e . --break-system-packages

# First-time setup (iTerm2 profile, Lima VM, tools)
orch setup

# Start the VM and launch
orch vm start
orch
```

That's it. Orch auto-discovers any project under `~/Apps/` (or your configured root) with a `.git/` directory. No registration, no config files per project — just code.

---

## How It Works

Everything runs on your machine. No cloud services, no CI dependency, no team infrastructure required. Orch operates through a few core systems that work together:

### Live status monitoring

Each project's Claude session writes a one-line status to `.orch/status` after every response. Orch watches these files via filesystem events — zero polling, instant updates. Status dots in the TUI show green (active), yellow (waiting for input), or dim (idle).

When Claude needs input, it writes to `.orch/waiting_for_input`. Orch fires a macOS notification and opens an iTerm2 tab with the session already resumed. You answer, Claude continues, the file is deleted, the dot goes green.

### VM execution environment

> **Migration note (v0.3):** Orch originally used per-project Docker containers
> for isolation. This was replaced with a single Lima VM for simplicity,
> efficiency, and speed — session start dropped from minutes (container build)
> to sub-second (tmux attach), and CPU/memory overhead dropped dramatically
> since there's only one VM instead of N containers. The mount namespace
> sandbox (`unshare --mount`) provides equivalent write isolation without
> container boundaries.

When you select a project, orch connects to a single Lima VM running Ubuntu with Apple's Virtualization.framework and virtiofs mounts. Your `~/Apps` directory is mounted at the same path inside the VM, so all file paths resolve identically — no path translation, no mount hacks.

Inside the VM, Claude runs with `--dangerously-skip-permissions` in a sandboxed mount namespace — `~/Apps` is read-only except for the current project directory. This means fully autonomous operation within a project — no permission prompts interrupting multi-step tasks — while preventing cross-project writes.

Each session runs inside a **systemd scope**, so when a session ends (or you close the iTerm2 window), every process it spawned — background servers, dev watchers, build tools — is automatically cleaned up. No orphaned processes accumulating in the long-running VM.

Per-project environment isolation is handled by **direnv** (environment variables) and **mise** (Python/Node/Go toolchain versions). No containers to start up, rebuild, or configure per project.

**Environment variables** — each project can have a `.envrc` file loaded by direnv. A parent `.envrc` in `~/Apps/` can hold shared credentials (API tokens, etc.) inherited by all projects.

### Reference projects

All projects under `~/Apps/` are accessible at their original paths inside the VM. You can tell Claude "look at how project-x handles rate limiting" and it already knows where to find them — no special configuration needed.

### Shared services

The VM runs a few services that every project shares rather than each one
standing up its own. orch provisions them (`lima/provision-services.sh`) and
owns their lifecycle; projects consume them.

| Service | Endpoint | Owner |
|---|---|---|
| PostgreSQL 17 + pgvector | `:5432` | orch |
| Redis 8 | `:6379` | orch |
| Web fetch | `127.0.0.1:9876` | orch, backed by `~/Apps/web-fetch` |
| USB serial device | host `127.0.0.1:4700` / `:4701` (a second board: `:4710` / `:4711`) | orch (`orch serialsvc`, runs on the **host**) |

**A project must not install a systemd unit for a shared port.** The fetch
service spent four months being served by an untracked snapshot of an
unrelated project, because that project shipped its own unit files and won the
race for the port. Nothing recorded which implementation was live. Ownership
lives in one place now.

### USB serial devices

A USB-serial device plugged into the Mac **cannot** be passed into the VM.
The VM is `vmType: vz`, and Virtualization.framework exposes no generic USB
passthrough — its USB API covers mass storage only. Lima has no USB stanza
either. This is architectural, not a missing setting; switching to QEMU to
get `usb-host` would mean rebuilding the VM and taking a large Apple Silicon
performance hit.

So `orch serialsvc` runs on the **host**, owns the tty, and hands the VM
everything over loopback. Every verb works from inside the VM:

```bash
orch serial status          # service, device, reset budget
orch serial devices         # what's attached (matched by VID/PID)
orch serial monitor --baud 9600 --seconds 30
orch serial flash build/firmware.bin --addr 0x10000
orch serial flash 0x1000:bootloader.bin 0x10000:app.bin
orch serial flash build/firmware.uf2   # RP2040 and other UF2 boards
orch serial backup flash-backup.bin --size 0x400000
orch serial reset [--bootloader]
orch serial doctor          # checks every link, names the broken one
```

Install once on the host: `orch serial install`. It provisions its own venv
(pyserial + esptool, so orch keeps no new dependency), installs a launchd
agent with `RunAtLoad`/`KeepAlive`, and comes back by itself after a reboot
or a replug. The VM side needs nothing installed — the client is stdlib-only.

**Two boards at once.** One service process owns one tty, and two identical
boards (same VID:PID) differ only in their USB serial number — for an
ESP32's USB-Serial-JTAG that is the chip's MAC, stable across ports, resets
and flashes. So a second board gets a second copy of the service, *unit 2*,
pinned to its board by serial number, with its own ports (`4710` data,
`4711` control), state directory (`~/.orch/serial-2`), log, reset budget and
launchd agent (`com.orch.serialsvc.2`). The two share nothing but the venv.
On the host, with both boards plugged in:

```bash
orch serial devices                                  # read the serial numbers
orch serial install --serial 90:70:69:26:71:20       # pin unit 1 (recommended)
orch serial install --unit 2 --serial 90:70:69:26:6C:70
orch serial status                                   # which board each unit owns
```

Every verb then takes `--unit 2` (or `ORCH_SERIAL_UNIT=2`); without it, unit
1, exactly as before. From the VM unit 2's console is
`rfc2217://host.lima.internal:4710?ign_set_control` — reachable the same way
as 4700, since Lima forwards `host.lima.internal` to the host's loopback for
any port. A pinned unit finds its board again by serial number after every
reset or re-enumeration and never falls back to another board; the match
ignores case and `:`/`-` separators (`ORCH_SERIAL_SERIAL` is the same
setting as an environment variable). A pin survives a reinstall
(`--serial any` clears it), unit 2 refuses to install unpinned, and an
unpinned unit 1 skips any board another unit has pinned (each pinned unit
records its serial in `~/.orch/serial/claims/` when it starts). UF2
bootloader drives carry no serial number, so flash a UF2 board with only
that board in its bootloader. `orch serial uninstall --unit 2` removes unit 2.

**Shipping a merged serialsvc source fix is not `orch serial install
--upgrade`.** That flag only upgrades the pyserial/esptool packages inside
the service's own venv. The launchd agent re-imports `orch.serialsvc` fresh
from the host's checkout of this repo every time it (re)starts, so landing a
fix in `orch/serialsvc/*.py` on `main` does nothing to the live process by
itself — pull the merge into the host's checkout, then run `orch serial
restart` (which kills and respawns the agent) on the host. Skipping the pull
and only restarting just re-execs the same old code.

Two non-obvious constraints are handled by the service rather than left to
callers:

**Bootloader entry cannot happen from the VM.** ESP32 auto-reset circuits are
interlocked: asserting both DTR and RTS pulls neither EN nor IO0 low, so
entering download mode requires changing both lines in a *single*
`ioctl(TIOCMSET)`. RFC 2217 carries one control line per subnegotiation,
which makes the invalid intermediate state ~50 ms wide — long enough that the
chip leaves reset with IO0 still high and boots the application. The symptom
is esptool reporting `No serial data received` while the data path is
demonstrably fine. `POST /download-mode` performs the atomic pulse train on
the host; the guest then runs esptool with `--before no-reset`. A `socat PTY`
bridge cannot do this at all: Linux PTYs have no modem-control lines, so such
a bridge monitors perfectly and fails every upload silently.

**Resets are rate-limited (default 60 s).** On a board driving a cellular
modem, each reset restarts the modem's attach sequence, and repeated failed
attaches walk it into multi-minute 3GPP backoff. esptool's default strategy
re-runs its reset on *every* connect attempt, so one failed flash can mean
seven modem restarts. Every reset here is deliberate and counted; the service
answers `429` with a `retry_after_s` inside the cooldown. Pass `--force` when
you mean it. Flashing a batch of images costs one reset, not one per image.

Firmware paths must resolve under `~/Apps`, which is virtiofs-mounted at the
*same absolute path* on both sides — so a VM build is flashed with no copying,
and a path that resolves outside the shared root is refused because it would
not mean the same thing in both places. Validation happens before the budget,
so a bad path costs no reset.

**UF2 boards** (RP2040, and Adafruit's SAMD and ESP32-S2/S3) take no
serial protocol at all: the bootloader mounts as a drive (`RPI-RP2`), and
copying a `.uf2` onto it is the flash. That drive appears only under the
host's `/Volumes`, which is deliberately not shared into the VM, so `flash`
hands any `.uf2` to `POST /uf2` and the host does the copy. If no drive is
mounted it first sends a 1200-baud touch to a running native-USB board
(Adafruit `0x239A` / Raspberry Pi `0x2E8A`), which CircuitPython and Arduino
firmware answer by rebooting into the bootloader; that touch is the only part
that spends a reset. Two silent failures are made loud: an image built for
another chip family (the RP2040 ROM ignores every block and the board just
sits there) is refused before writing, and success is judged by the drive
unmounting, because the bootloader reboots under the final write and the
copy's own return code means nothing. Native-USB boards are also opened with
DTR asserted, since TinyUSB firmware discards console output until a
terminal raises it. If the drive is unreadable from the launchd agent, grant
the service's python Removable Volumes access in Privacy & Security.

Host-side esptool runs roughly 2× faster than in-VM esptool over the RFC 2217
data plane (~10.6 KB/s vs ~5.8 KB/s measured at 230400), because pyserial's
RFC 2217 client queues a byte at a time. `flash`/`backup`/`chip` therefore run
on the host; `monitor` uses the data plane, where latency is irrelevant.

### Web fetch service

A tier-escalating fetcher on `127.0.0.1:9876`: it tries a direct HTTP request
first and climbs to proxied and browser-rendered tiers only when a site
refuses the cheap one, caching results for 24h and learning per host which
tier to start from. Lima forwards the port, so the same URL works from inside
the VM and from the macOS host.

```bash
curl -sX POST http://127.0.0.1:9876/fetch \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com"}'
```

| Endpoint | Purpose |
|---|---|
| `POST /fetch` | One URL, synchronous. Body: `url`, `render`, `mode`, `force_refresh`, `include_html`, … |
| `POST /fetch/batch` | 1–10000 URLs queued. Body: `urls`, `queue` (`fetch_default`\|`fetch_bulk`) |
| `GET /fetch/batch/<id>` | Batch progress and per-URL outcome |
| `GET /fetch/<request_id>` | One queued request's full result |
| `GET /health` | Liveness — `{"status": "ok"}` |
| `GET /status` | Which tiers are live and why the rest are not |

Responses carry `{status, tier_used, cached, cost_usd, markdown, chunks,
metadata, …}` with `status` in `done | cached | blocked | failed`.

**`blocked` means the site refused us. A configuration gap says so instead.**
A tier with no credentials is skipped, and when *every* eligible tier is
skipped the old service returned `blocked` / `"escalation exhausted"` with an
empty `attempts` list — indistinguishable from a bot wall, and the actual
cause was an empty `ZYTE_API_KEY`. Now that case returns `status: "failed"`
with `error_class: "not_configured"`, names the missing setting, and startup
logs the full tier inventory:

```
tiers live: direct | tiers skipped: zyte-http(zyte_api_key), zyte-browser(zyte_api_key), …
only the direct tier is live: any site that needs a proxy or a browser will
fail with error_class=not_configured, not 'blocked'
```

`orch fetch doctor` prints the same picture on demand.

#### Ownership and credentials

The HTTP layer is orch's (`orch/fetchsvc/`); the fetching is `web-fetch` at
`~/Apps/web-fetch`, imported in-process and run from its own virtualenv. The split is deliberate: the shape at `:9876`
is the platform contract orch publishes to every Claude session, while
web-fetch stays a library other projects embed directly without inheriting a
web server.

Credentials come from exactly one orch-owned file, `~/.config/orch/fetch.env`
(mode 600), loaded by the unit with `EnvironmentFile=`. The service inherits no
ambient environment and reads no project `.env`. `orch fetch sync-credentials`
mirrors `~/.config/<provider>/<secret>` into it and **refuses to write an empty
value** — an unset key is reported, never persisted as `""`.

```bash
orch fetch doctor              # why isn't it working?
orch fetch install             # provision + start (idempotent)
orch fetch adopt               # retire legacy units, then install
orch fetch restart | logs
orch fetch sync-credentials    # rewrite ~/.config/orch/fetch.env
```

Run from the macOS host, each command is forwarded into the VM.

### Auto-dispatch with parallel worktrees

When auto-dispatch is enabled (`g` in the TUI), orch automatically picks up pending todos from `TODOS.md` and runs them — each in its own git worktree with a dedicated Claude instance. Up to 3 tasks run in parallel by default (configurable via `max_parallel`).

The full pipeline for each dispatched todo:

1. **Worktree created** — a new branch `auto/<slug>-<random>` is checked out in `../.orch-worktrees/`
2. **Claude works the task** — runs autonomously in the worktree with `--dangerously-skip-permissions`
3. **Code review** (optional) — a second Claude instance reviews the diff for bugs, security issues, and quality
4. **Commit & push** — changes are committed and pushed to the branch with retry backoff
5. **PR created** — a pull request is opened via `gh` CLI with the task description and review findings
6. **Cleanup** — worktree is removed, local branch is deleted, todo is marked `[x]`, next pending todo fills the slot

This means you can add 10 todos to a project, press `g`, and walk away. Orch will churn through them 3 at a time, each producing a PR ready for merge.

### Code review

Per-project opt-in. Add `code_review = true` to `.orch/project.toml`:

```toml
[project]
name = "my-project"
code_review = true
```

When enabled, after Claude finishes a task but before the commit and PR, a separate Claude instance reviews the diff. The review is included in the PR body and posted as a comment.

### Project lifecycle

Every project tracks its stage in `.orch/project.toml`:

```
idea → building → mvp → staging → live → maintaining
```

The ledger is append-only — every transition is dated and noted. Orch uses this history to detect stalled projects (current gap > 1.5x the project's own average pace) and calculates **launch debt** — days spent in `mvp` or `staging` without shipping. Both feed into the day planner.

---

## Architecture

```
Host (macOS)                          Lima VM (Ubuntu)
┌──────────────────┐                  ┌──────────────────────────┐
│ orch TUI (app.py)│──── SSH ────────▶│ tmux sessions per agent  │
│ watchdog on       │                  │ direnv + mise per project│
│ ~/Apps/*/.claude/ │◀── virtiofs ───▶│ ~/Apps/* (same paths)    │
│                   │                  │ claude CLI (global)      │
│ iTerm2 tabs       │                  │ docker engine            │
│ (SSH into VM)     │                  │ k3s                      │
│                   │                  │ VNC server               │
└──────────────────┘                  └──────────────────────────┘
```

### Key design decisions

- **Filesystem events over polling** — Watchdog monitors `.claude/` directories for instant status updates with zero CPU overhead. virtiofs propagates events natively without Docker Desktop's filesystem overhead.
- **Single VM execution** — All Claude sessions run inside one Lima VM with virtiofs mounts at host paths. No containers to build, start, or manage per project. Session start is sub-second (tmux attach) vs. minutes for container builds.
- **Per-project isolation via direnv + mise** — Environment variables and toolchain versions are isolated per project without container boundaries. `--add-dir` prevents cross-project writes.
- **No dependencies beyond the stdlib** — The TOML parser and Anthropic API client are hand-rolled. Only `textual` (TUI) and `watchdog` (file events) are external.
- **iTerm2 via SSH + tmux** — Sessions connect to the VM via `limactl shell` with tmux for persistence. Clipboard, images, and paste all work natively — no container boundary to cross.
- **Append-only ledger** — Project lifecycle transitions are never edited, only appended. Full audit trail for stall detection and planning.

---

## CLI Commands

```bash
orch                                # Launch TUI
orch plan                           # Generate AI day plan
orch plan --json                    # Day plan as JSON
orch stage <project> <stage>        # Advance project lifecycle stage
orch stage <project> <stage> note   # With a note in the ledger
orch logs <project>                 # Show recent session output
orch logs <project> -g error        # Grep filter
orch logs <project> --past          # Read saved log files
orch bridge                         # Start mobile web bridge (Ctrl-C to stop)
orch vm start                       # Start the Lima VM
orch vm stop                        # Stop the Lima VM
orch vm status                      # Check VM status
orch vm ssh                         # SSH into the VM
orch vm create                      # Create VM from template
orch fetch doctor                   # Diagnose the local fetch service (:9876)
orch fetch install                  # Provision + start the fetch service
orch fetch adopt                    # Retire legacy units, then install
orch fetch start|stop|restart       # Control the fetch service
orch fetch status | logs            # systemd state / journal
orch fetch sync-credentials         # Rewrite ~/.config/orch/fetch.env
orch init [dir]                     # Bootstrap a project for Claude + orch
orch init --name NAME --stage mvp   # With options (see Bootstrapping below)
orch ignore <project>               # Hide project from orch
orch ignore <project> --undo        # Un-hide project
orch setup                          # First-time setup
```

### Day planner

`orch plan` makes a single Claude API call with context from every project: stage, stall score, launch debt, pending todos, git activity, and current Claude status. Returns a prioritized plan with focus projects (max 4), rationale, and suggested tasks pulled from your `TODOS.md`.

Requires `ANTHROPIC_API_KEY` in your environment or iTerm2 profile.

---

## Interface Shortcuts

### TUI keybindings

| Key | Action |
|-----|--------|
| `j` / `k` or arrows | Navigate project list |
| `Enter` | Select project |
| `t` | Send a task to Claude in VM |
| `a` | Add a todo to TODOS.md |
| `g` | Toggle auto-dispatch (parallel worktrees) |
| `e` | Open iTerm2 tab with Claude (host) |
| `c` | Open iTerm2 window with Claude (VM session) |
| `x` | Open VM shell at project directory |
| `dd` | Stop agent session |
| `l` | View session logs |
| `p` | Generate day plan in iTerm2 tab |
| `b` | Toggle mobile web bridge on/off |
| `s` | Set project stage (`stage` or `stage: note`) |
| `i` | Ignore/hide selected project from orch |
| `r` | Rescan projects directory |
| `o` | Edit ~/.orch/config.toml |
| `q` | Quit |
| `Escape` | Cancel input |

### TODOS.md format

```markdown
## Pending
- [ ] Build flavor profile recommendation engine
- [ ] Vectorize the tasting notes corpus

## In Progress
- [~] Refactor SMS outreach sequence

## Done
- [x] Set up pgvector schema
```

Pending count shows next to the project name in the TUI. Claude marks items in-progress and done automatically as it works.

---

## Getting Started

### Installation

```bash
git clone https://github.com/odmarkj/orch.git
cd orch
pip install -e . --break-system-packages
```

### First-time setup

```bash
orch setup
```

`orch setup` will:
1. Install the iTerm2 dynamic profile
2. Verify macOS notification support
3. Check for Lima and offer to install via Homebrew
4. Create the Lima VM (downloads Ubuntu, installs tools — 5-10 minutes)
5. Check for the GitHub CLI (`gh`)
6. Create `~/.orch/config.toml` with default settings

### Enable live status in your projects

Add the contents of `CLAUDE_SNIPPET.md` to the `CLAUDE.md` of each project you want orch to track. This instructs Claude to:

- Write a one-line status to `.orch/status` after every response
- Write questions to `.orch/waiting_for_input` when it needs you
- Mark `TODOS.md` items as in-progress (`[~]`) and done (`[x]`)

### Bootstrapping a project with `orch init`

`orch init` is a one-shot bootstrapper for a new (or existing) project directory. It drops in everything a Claude Code session and orch expect — a CLAUDE.md with the status/bridge protocol already written out, sensible `.claude/` settings, a reference library, lifecycle tracking, and a snapshot of your other orch-managed projects.

```bash
cd ~/Apps/my-new-project
orch init --description "What this project does"

# Or from anywhere, targeting a directory that may not exist yet:
orch init ~/Apps/another-project --name another-project --stage idea
```

**What it creates** (all additive — existing files are never overwritten):

| Path | Purpose |
|------|---------|
| `.git/` + `.gitignore` | Initialized with orch state files already ignored |
| `CLAUDE.md` | Memory protocol, `.orch/status`/`waiting_for_input` integration, cross-project bridge docs, reference library usage |
| `.claude/settings.local.json` | Default permissions tuned for orch's sandboxed VM |
| `.claude/rules/cc-*.md` | Skeleton rule files Claude can flesh out as conventions emerge |
| `.claude-docs/` | Reference library — patterns/guides from other projects to use as a compass (never a manual) |
| `.claude-docs/sibling-projects.md` | Table of every other orch-managed project: name, stage, detected stack, purpose. Regenerated on each run |
| `.orch/project.toml` | Lifecycle stage and ledger, ready for `orch stage` |

**Options:**

| Flag | Default | Effect |
|------|---------|--------|
| `dir` (positional) | `$PWD` | Target directory. Created if it doesn't exist. |
| `--name NAME` | directory basename | Project name recorded in lifecycle and CLAUDE.md heading |
| `--stage STAGE` | `building` | Initial stage (`idea`, `building`, `mvp`, `staging`, `live`, `maintaining`) |
| `--description DESC` | empty | One-line description stored in project.toml and CLAUDE.md |
| `--plugins` | off | Also runs `npx curated-context setup` and prompts for `claude-mem` if not already installed globally |

Safe to re-run on an existing project — only missing files are added, and the sibling-projects table is refreshed.

### Configuration

`orch setup` creates `~/.orch/config.toml`:

```toml
[iterm]
profile = "orch"
dedicated_window = true
window_title = "orch sessions"

[notifications]
sound_input_needed = "Glass"
sound_resumed = "Pop"
notify_on_resume = true

[vm]
# Lima VM name (matches lima/orch.yaml template)
name = "orch"

[dispatch]
# Max Claude instances running in parallel per project (each gets a worktree)
max_parallel = 3
# Deadline for each headless run on a dispatched todo (default: the bridge's
# worker_timeout_seconds, 3600)
# worker_timeout_seconds = 3600

[bridge]
port = 7777

[planner]
model = "claude-sonnet-4-20250514"
```

### Per-project config

Projects can have their own settings in `.orch/project.toml`:

```toml
[project]
name = "my-project"

# Enable automatic code review on dispatched tasks (off by default)
code_review = true

[hooks]
# Run when the first session starts for this project
on_first_session = "sudo systemctl start docker"
# Run when the last session ends
on_last_session = "sudo systemctl stop docker"

[agent]
# Agent CLI for headless runs and iTerm2 sessions: "claude" (default) or "asha"
executor = "claude"
```

Hooks run inside the VM at the project directory. Use them to start/stop services that a project needs (databases, k3s, Docker, etc.) so they only run on demand instead of consuming resources permanently.

`[agent] executor` switches one project's agent CLI, so a new agent can be rolled out a project at a time. Headless runs use `asha chat`; the iTerm2 agent tab uses `asha shell`, which is the Claude Code TUI with Asha's configuration applied and takes the same arguments (`--resume`, `--append-system-prompt-file`). Tabs for an opted-in project carry the executor in their name and badge (`myproj · asha`). An unrecognised value fails the run or the launch rather than silently falling back to Claude, and before opening a tab orch checks `asha --version` in the VM so a missing binary is reported in the TUI rather than as a tab that flashes "command not found". `orch bridge status` shows which executor handled each run.

Headless runs are stopped at their deadline inside the VM: `timeout` sends the agent's process group SIGTERM, then SIGKILL 30 s later. A timed-out bridge is not retried automatically, because a rerun from scratch would most likely time out again. Its error gives the command that resumes the stopped session from the worktree, which is kept for that purpose, and `orch bridge retry <id>` starts over. A timed-out auto-dispatched todo is marked `- [!]`, which keeps it from being dispatched again.

### Per-project toolchain (optional)

Use mise for per-project Python/Node/Go versions:

```toml
# .mise.toml in project root
[tools]
python = "3.12"
node = "22"
```

Use direnv for per-project environment variables:

```bash
# .envrc in project root
source_up_if_exists   # inherit parent .envrc
use mise              # activate mise-managed toolchain
export MY_API_KEY="..."
```

### Mobile access

Full TUI works on iPad via SSH. `orch plan` and `orch stage` work well on phone. See [MOBILE.md](MOBILE.md) for the complete setup guide with Termius and Cloudflare Tunnel instructions.

### File reference

| File | Purpose |
|------|---------|
| `~/Apps/<project>/.orch/status` | One-line live status, written by Claude |
| `~/Apps/<project>/.orch/waiting_for_input` | Claude's question; triggers notification + iTerm2 tab |
| `~/Apps/<project>/.orch/pending_task` | Task queued from orch, read by Claude |
| `~/Apps/<project>/.orch/sessions.json` | `{"active": "<session-id>"}` for `--resume` |
| `~/Apps/<project>/.orch/auto_dispatch` | Auto-dispatch enabled flag (existence = on) |
| `~/Apps/<project>/.orch/active_todo` | Currently dispatched todo text |
| `~/Apps/<project>/.orch/last_review.md` | Most recent code review output |
| `~/Apps/<project>/TODOS.md` | Project todo list |
| `~/Apps/<project>/.orch/project.toml` | Lifecycle stage, ledger, and per-project config |
| `~/Apps/.orch-worktrees/` | Temporary worktrees for parallel dispatch |
| `~/.orch/config.toml` | Orch configuration |
| `~/.orch/logs/<project>/` | Session log files |

---

## VM Capabilities

The Lima VM provides a full Linux environment with:

- **Docker Engine** — run `docker compose up` for multi-service stacks
- **k3s** — native Kubernetes cluster for testing full applications
- **VNC** — attach a display at `localhost:5900` for GUI debugging
- **Port forwarding** — dev server ports (3000-9999) auto-forward to host
- **SSH agent** — GitHub auth passes through automatically
- **Wrangler** — run local Cloudflare Workers dev servers
- **Shared Postgres/Redis** — `:5432` and `:6379`, provisioned once for all projects
- **Web fetch** — tier-escalating fetcher on `127.0.0.1:9876` (see above)

---

## Billing & Subscription Usage

Orch is **not** a third-party Claude client. It launches the official `claude` CLI binary — Anthropic's own Claude Code — as a subprocess for every session, both interactive and headless. Orch never implements its own API client or authentication layer; it simply orchestrates the first-party tool you already have installed.

This matters because Anthropic's [billing policy](https://support.anthropic.com/en/articles/11145840-how-does-usage-based-billing-work-for-the-claude-max-plan) distinguishes between:

- **First-party tools** (Claude Code, Claude chat, Claude Cowork) — usage counts against your subscription.
- **Third-party harnesses** (tools that connect to your Claude account via their own API client) — usage draws from extra usage credits, not your subscription.

Since orch launches `claude` directly, all usage is attributed to Claude Code and counts as normal subscription usage. No extra usage charges apply.

---

## System Requirements

- **Python** >= 3.11
- **macOS** (iTerm2 integration uses AppleScript, Lima uses Apple Virtualization.framework)
- **Lima** (`brew install lima`) — lightweight Linux VM
- **iTerm2** (for tab management and notifications)
- **macOS notifications** — uses built-in `osascript`; ensure Focus/Do Not Disturb is off

Optional:
- **GitHub CLI** (`brew install gh`) — enables auto-dispatch PR creation and code review comments
- **Cloudflare Tunnel** — for mobile access outside your home network

---

## Contributing

Contributions are welcome! Please:

1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Submit a Pull Request

### Development

```bash
git clone https://github.com/odmarkj/orch.git
cd orch
pip install -e . --break-system-packages
orch setup
```

### Project structure

```
orch/
├── orch/                  # Python package
│   ├── __init__.py
│   ├── __main__.py        # CLI entry point and subcommand routing
│   ├── app.py             # Textual TUI application
│   ├── agent.py           # Agent session management (tmux, worktrees, dispatch)
│   ├── bridge.py          # Mobile web bridge (HTTP server + REST API)
│   ├── comm.py            # Cross-project agent communication protocol
│   ├── discovery.py       # Auto-discovery of projects in ~/Apps
│   ├── fetchsvc/          # Local web fetch service on :9876
│   │   ├── __init__.py    #   paths, settings, credential sources
│   │   ├── __main__.py    #   `python -m orch.fetchsvc <action>`
│   │   ├── batch.py       #   SQLite batch queue + in-process workers
│   │   ├── diagnostics.py #   "not configured" vs "blocked"
│   │   ├── manage.py      #   systemd unit, credentials, database, doctor
│   │   └── server.py      #   the HTTP contract
│   ├── iterm.py           # iTerm2 tab management and notifications
│   ├── lifecycle.py       # Project stages, ledger, stall detection
│   ├── logs.py            # Session log capture and rotation
│   ├── models.py          # Project and Session data models
│   ├── planner.py         # AI day planner (Claude API)
│   ├── setup.py           # First-time setup wizard
│   └── vm.py              # Lima VM lifecycle management
├── lima/
│   ├── orch.yaml          # Lima VM template (Ubuntu, virtiofs, provisioning)
│   └── provision-services.sh  # Shared Postgres, Redis and fetch service
├── profiles/
│   └── orch-iterm2-profile.json  # iTerm2 dynamic profile
├── CLAUDE_SNIPPET.md      # Status integration snippet for projects
├── MOBILE.md              # Mobile access setup guide
├── pyproject.toml         # Package configuration
└── README.md
```

---

## License

MIT

---

## Support

- **Bug reports** — [GitHub Issues](https://github.com/odmarkj/orch/issues)
- **Feature requests** — [GitHub Issues](https://github.com/odmarkj/orch/issues)

---

## Sponsors

A special thanks to our project sponsors:

<p align="center">
  <a href="https://localdataexchange.com">
    <img src="https://www.localdataexchange.com/wp-content/uploads/2023/04/1145x433-LDE-black.png" alt="Local Data Exchange" width="300">
  </a>
</p>

---

<p align="center">
  <sub>Built for people who ship, not people who manage people who ship.</sub>
</p>
