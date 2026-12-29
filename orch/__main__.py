"""
orch CLI

  orch                              Launch TUI
  orch plan                         Generate and print day plan
  orch plan --json                  Output plan as JSON
  orch logs [project]               Tail logs
  orch logs [project] -g error      Grep filter
  orch logs [project] --past        Read saved log files
  orch bridge submit ...            Submit a cross-project bridge request
  orch bridge list [--source X]     List bridges (filterable by source/target/status)
  orch bridge status <id>           Show full record + event log for a bridge
  orch bridge cancel <id>           Cancel a pending or inflight bridge
  orch bridge retry <id>            Resubmit a failed bridge as a new record
  orch daemon run                   Run the daemon loop (foreground; for launchd)
  orch daemon install               Install + load launchd plist
  orch daemon uninstall             Unload + remove launchd plist
  orch daemon status                Show launchd state + healthz probe
  orch daemon start | stop          Kickstart / stop the launchd job
  orch stage <project> <stage>      Advance project to a new stage
  orch vm start                     Start the Lima VM
  orch vm stop                      Stop the Lima VM
  orch vm status                    Check VM status
  orch vm ssh                       SSH into the VM
  orch vm create                    Create the VM from template
  orch credbroker status            Show launchd agent status
  orch credbroker install           Install + load launchd agent
  orch credbroker uninstall         Unload + remove launchd agent
  orch credbroker run               Run broker loop in foreground (for launchd)
  orch credbroker sync              One-shot Keychain→file mirror (debug)
  orch credbroker refresh           Force-refresh OAuth tokens via /oauth/token
  orch fetch doctor                 Diagnose the local fetch service (:9876)
  orch fetch install                Provision + start the fetch service
  orch fetch adopt                  Retire legacy asha units, then install
  orch fetch start | stop | restart  Control the fetch service
  orch fetch status | logs          systemd state / journal
  orch fetch sync-credentials       Rewrite ~/.config/orch/fetch.env
  orch serial install               Provision venv + load launchd agent
  orch serial status | doctor       Service, device and reset-budget state
  orch serial devices               List attached serial devices
  orch serial monitor [--baud N]    Stream device output (works in the VM)
  orch serial flash <img> [--addr]  Flash firmware (works in the VM)
  orch serial backup <dest.bin>     Read flash to a file
  orch serial reset [--bootloader]  Reset, or enter download mode
  orch serial --unit 2 <verb>       Same, against a second board (orch serial help)
  orch init [dir]                   Bootstrap project for Claude Code
  orch runner setup <owner>/<repo>  Register + install a self-hosted CI runner
  orch ignore <project>              Hide project from orch
  orch ignore <project> --undo      Un-hide project
  orch setup                        First-time setup
"""

from __future__ import annotations

import sys
from pathlib import Path


def _find_project(name_or_cwd: str | None):
    from .discovery import discover_projects, SITES_ROOT
    from .models import Project

    projects = discover_projects()

    if name_or_cwd is None:
        cwd = Path.cwd()
        if (cwd / ".claude").is_dir():
            return Project(path=cwd)
        print(f"Not inside a project directory. Available: {', '.join(p.name for p in projects)}")
        sys.exit(1)

    for p in projects:
        if p.name == name_or_cwd:
            return p

    matches = [p for p in projects if name_or_cwd.lower() in p.name.lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        print(f"Ambiguous: {', '.join(p.name for p in matches)}")
        sys.exit(1)

    print(f"Project '{name_or_cwd}' not found in {SITES_ROOT}")
    sys.exit(1)


def cmd_plan(argv: list[str]) -> None:
    from .discovery import discover_projects, SITES_ROOT
    from .planner import generate, format_plan
    from .lifecycle import ensure_initialized
    import json as _json

    as_json = "--json" in argv

    print("  Gathering project context…" if not as_json else "", flush=True)

    projects = discover_projects()
    # Ensure every project has a lifecycle file so the planner has data
    for p in projects:
        ensure_initialized(p)

    if not projects:
        print(f"No projects found in {SITES_ROOT}")
        sys.exit(1)

    if not as_json:
        print(f"  {len(projects)} projects found. Calling Claude…\n", flush=True)

    try:
        plan = generate(projects)
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if as_json:
        print(_json.dumps({
            "date":                plan.date,
            "one_liner":           plan.one_liner,
            "focus_projects":      plan.focus_projects,
            "plan":                plan.plan,
            "stalled":             plan.stalled,
            "launch_debt_warning": plan.launch_debt_warning,
            "skip_today":          plan.skip_today,
        }, indent=2))
    else:
        print(format_plan(plan))


def cmd_logs(argv: list[str]) -> None:
    from .logs import (
        find_containers, container_display_name,
        list_log_files, print_past_logs, tail_project, log_dir,
    )

    project_name = None
    grep         = None
    since        = "1h"
    do_list      = False
    do_past      = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-g", "--grep") and i + 1 < len(argv):
            i += 1; grep = argv[i]
        elif arg in ("-s", "--since") and i + 1 < len(argv):
            i += 1; since = argv[i]
        elif arg == "--list":
            do_list = True
        elif arg == "--past":
            do_past = True
        elif not arg.startswith("-"):
            project_name = arg
        i += 1

    project = _find_project(project_name)

    if do_list:
        containers = find_containers(project)
        if not containers:
            print(f"No containers found for '{project.name}'")
        else:
            print(f"\n  Containers for {project.name}:\n")
            for c in containers:
                print(f"  {container_display_name(c):<50} {c.get('ID','')[:12]}  {c.get('Status','')}")
            print(f"\n  Logs → {log_dir(project)}")
        return

    if do_past:
        print_past_logs(project, grep=grep)
        return

    tail_project(project, grep=grep, since=since)


def cmd_bridge(argv: list[str]) -> None:
    from . import bridge_cli
    sys.exit(bridge_cli.main(argv))


def cmd_daemon(argv: list[str]) -> None:
    from . import daemon
    sys.exit(daemon.main(argv))


def cmd_stage(argv: list[str]) -> None:
    from .lifecycle import STAGES, advance_stage, STAGE_EMOJI

    if len(argv) < 2:
        print("Usage: orch stage <project> <stage> [note]")
        print(f"Stages: {' | '.join(STAGES)}")
        sys.exit(1)

    project_name = argv[0]
    stage        = argv[1].lower()
    note         = " ".join(argv[2:]) if len(argv) > 2 else ""

    project = _find_project(project_name)

    if stage not in STAGES:
        print(f"Unknown stage '{stage}'. Valid: {', '.join(STAGES)}")
        sys.exit(1)

    lc = advance_stage(project, stage, note)
    emoji = STAGE_EMOJI.get(stage, "")
    print(f"  {emoji} {project.name} → {stage}")
    if note:
        print(f"  Note: {note}")
    print(f"  Ledger entries: {len(lc.ledger)}")


def cmd_vm(argv: list[str]) -> None:
    from .vm import vm_status, vm_start, vm_stop, vm_create, vm_delete, VM_NAME

    action = argv[0] if argv else "status"

    if action == "start":
        print(f"  Starting VM '{VM_NAME}'…")
        vm_start()
        print(f"  VM running.")

    elif action == "stop":
        vm_stop()
        print(f"  VM stopped.")

    elif action == "status":
        status = vm_status()
        print(f"  VM '{VM_NAME}': {status}")

    elif action == "create":
        print(f"  Creating VM '{VM_NAME}' from template…")
        vm_create()
        print(f"  VM created. Start with: orch vm start")

    elif action == "delete":
        vm_delete()
        print(f"  VM deleted.")

    elif action == "ssh":
        import os
        os.execvp("limactl", ["limactl", "shell", VM_NAME])

    else:
        print(f"Unknown action '{action}'. Use: start, stop, status, create, delete, ssh")
        sys.exit(1)


def cmd_credbroker(argv: list[str]) -> None:
    from . import credbroker

    action = argv[0] if argv else "status"
    rest = argv[1:]

    if action == "run":
        sys.exit(credbroker.main(rest))
    elif action == "install":
        sys.exit(credbroker.install_launchd())
    elif action == "uninstall":
        sys.exit(credbroker.uninstall_launchd())
    elif action == "status":
        sys.exit(credbroker.status_launchd())
    elif action == "sync":
        sys.exit(credbroker.main(["--once"] + rest))
    elif action == "refresh":
        sys.exit(credbroker.main(["--refresh"] + rest))
    else:
        print(
            "Unknown action '"
            + action
            + "'. Use: run, install, uninstall, status, sync, refresh"
        )
        sys.exit(1)


def cmd_fetch(argv: list[str]) -> None:
    """Manage the local web fetch service.

    The service is a systemd *user* unit inside the Lima VM, so on the macOS
    host every action is forwarded into the VM rather than attempted locally —
    there is no systemd here, and silently doing nothing would be worse than
    the round trip.
    """
    import platform

    if platform.system() == "Darwin":
        from .fetchsvc import orch_pythonpath
        from .vm import vm_exec, vm_ensure_running

        vm_ensure_running()
        # The VM runs the *installed* orch at its shared path, not whichever
        # checkout (or bridge worktree) the host command was launched from.
        remote = (
            f"PYTHONPATH={orch_pythonpath()} python3 -m orch.fetchsvc "
            + " ".join(argv or ["doctor"])
        )
        sys.exit(vm_exec(remote, capture=False, timeout=900).returncode)

    from .fetchsvc.__main__ import main as fetch_main

    sys.exit(fetch_main(argv))


def cmd_ignore(argv: list[str]) -> None:
    from .lifecycle import ignore_project, unignore_project

    if len(argv) < 1:
        print("Usage: orch ignore <project>       # ignore a project")
        print("       orch ignore <project> --undo # un-ignore a project")
        sys.exit(1)

    project_name = argv[0]
    undo = "--undo" in argv

    # For ignore, we need to find the project even if it's already ignored.
    # discover_projects() skips ignored ones, so we search manually.
    from .discovery import SITES_ROOT
    from .models import Project

    project_path = SITES_ROOT / project_name
    if not project_path.is_dir() or not (project_path / ".claude").is_dir():
        print(f"Project '{project_name}' not found in {SITES_ROOT}")
        sys.exit(1)

    project = Project(path=project_path)

    if undo:
        unignore_project(project)
        print(f"  {project.name} is no longer ignored")
    else:
        ignore_project(project)
        print(f"  {project.name} is now ignored")
        print(f"  To undo: orch ignore {project.name} --undo")
        print(f"  Or edit: {project_path}/.orch/project.toml → set ignored = false")


def _ensure_vm() -> None:
    """Check VM state before launching the TUI. Start if stopped, exit if not created."""
    import shutil
    if not shutil.which("limactl"):
        print("Lima is not installed. Run: brew install lima && orch setup")
        sys.exit(1)

    from .vm import vm_status

    status = vm_status()
    if status == "NotCreated":
        print("VM not found. Run: orch setup")
        sys.exit(1)

    if status != "Running":
        print("  Starting VM…", flush=True)
        from .vm import vm_start
        vm_start()
        print("  VM running.")


def main() -> None:
    argv = sys.argv[1:]

    if not argv:
        _ensure_vm()
        from .app import OrchApp
        OrchApp().run()
        return

    sub = argv[0]

    if sub in ("plan",):
        cmd_plan(argv[1:])
    elif sub in ("logs", "log"):
        cmd_logs(argv[1:])
    elif sub in ("bridge",):
        cmd_bridge(argv[1:])
    elif sub in ("stage",):
        cmd_stage(argv[1:])
    elif sub in ("vm",):
        cmd_vm(argv[1:])
    elif sub in ("init",):
        from .init import cmd_init
        cmd_init(argv[1:])
    elif sub in ("runner",):
        from .runner import cmd_runner
        cmd_runner(argv[1:])
    elif sub in ("ignore",):
        cmd_ignore(argv[1:])
    elif sub in ("fetch",):
        cmd_fetch(argv[1:])
    elif sub in ("credbroker",):
        cmd_credbroker(argv[1:])
    elif sub in ("daemon",):
        cmd_daemon(argv[1:])
    elif sub in ("serial",):
        from .serialsvc.__main__ import main as serial_main
        sys.exit(serial_main(argv[1:]))
    elif sub in ("setup",):
        from .setup import main as setup_main
        setup_main()
    elif sub in ("-h", "--help", "help"):
        print(__doc__)
    else:
        from .app import OrchApp
        OrchApp().run()


if __name__ == "__main__":
    main()
