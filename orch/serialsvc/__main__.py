"""`python -m orch.serialsvc` — also what the launchd agent invokes.

Dispatch is split deliberately. The management verbs drive launchd and the
tty, so they refuse to run anywhere but the macOS host. Everything else is an
HTTP call to the control plane and behaves identically on the host and in the
VM, which is the property that lets a VM session do the whole job.
"""

from __future__ import annotations

import os
import sys

USAGE = """\
orch serial — host-owned USB serial device, driven from anywhere

  Host-only (manages the launchd agent and the tty):
    orch serial install [--upgrade]   Provision venv + load launchd agent
    orch serial uninstall             Unload + remove the agent
    orch serial restart | stop        Kickstart / unload the agent
    orch serial logs [-f]             Tail the service log

  Shipping a merged serialsvc source fix to the live process is: pull the
  merge into the host's checkout of this repo, then `orch serial restart`.
  `install --upgrade` only upgrades the service's own pyserial/esptool venv
  -- it does not redeploy this project's code, and restarting without first
  pulling just re-runs the same old source.

  Works on the host and inside the VM:
    orch serial status                Service + device + reset budget
    orch serial doctor                Check every link in the chain
    orch serial devices               List attached serial devices
    orch serial chip                  Identify chip + flash (costs 1 reset)
    orch serial monitor [--baud N] [--seconds N]
    orch serial flash <img> [--addr 0x10000] [--baud N] [--erase] [--force]
    orch serial flash 0x1000:boot.bin 0x10000:app.bin
    orch serial flash firmware.uf2 [--volume RPI-RP2]   (RP2040 & other UF2 boards)
    orch serial backup <dest.bin> [--addr 0x0] [--size 0x400000]
    orch serial reset [--bootloader] [--force]

Firmware paths must live under the shared root (~/Apps), which is mounted at
the same absolute path on the host and in the VM — so a VM build is flashed
with no copying. A .uf2 is copied by the host onto the board's bootloader
drive; a running CircuitPython/Arduino board is rebooted into it first.

Every reset is rate-limited (default 60s); on hardware that attaches to a
cellular network a reset is expensive. --force overrides.

Two boards at once (units). Each board gets its own copy of the service --
own ports, state dir, log, reset budget and launchd agent -- pinned to its
board by USB serial number, so it finds that board again after every flash
or reset and never picks up the other one. Any verb above takes --unit N
(or ORCH_SERIAL_UNIT=N); without it, unit 1, exactly as before.

    unit 1   rfc2217 :4700  control :4701   ~/.orch/serial     com.orch.serialsvc
    unit 2   rfc2217 :4710  control :4711   ~/.orch/serial-2   com.orch.serialsvc.2

  On the host, with both boards plugged in:
    orch serial devices                              # read the serial numbers
    orch serial install --serial 90:70:69:26:71:20   # pin unit 1 (recommended)
    orch serial install --unit 2 --serial 90:70:69:26:6C:70
    orch serial status                               # says which board each unit owns

  From the VM: orch serial --unit 2 monitor, or the console directly at
  rfc2217://host.lima.internal:4710?ign_set_control. The serial number is
  matched ignoring case and ':'/'-' separators; a pin survives a reinstall
  (--serial any clears it). An unpinned unit 1 skips any board another unit
  has pinned. UF2 drives are not pinned: flash a UF2 board with only that
  board in its bootloader.
"""


def _take_unit(argv: list[str]) -> list[str]:
    """Strip ``--unit N`` / ``--unit=N`` from anywhere in argv and select
    that unit for this process. Done through the environment because every
    address and path (``bind()``, ``state_dir()``, ``launchd_label()``) reads
    it, on the host and in the VM alike."""
    from . import parse_unit

    out, i = [], 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--unit":
            if i + 1 >= len(argv):
                raise ValueError("--unit wants a number")
            os.environ["ORCH_SERIAL_UNIT"] = str(parse_unit(argv[i + 1]))
            i += 2
            continue
        if arg.startswith("--unit="):
            os.environ["ORCH_SERIAL_UNIT"] = str(parse_unit(arg.split("=", 1)[1]))
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        argv = _take_unit(argv)
    except ValueError as e:
        print(f"orch serial: {e}", file=sys.stderr)
        return 2
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0

    sub, rest = argv[0], argv[1:]

    if sub == "run":
        from . import require_macos
        require_macos("run")
        from .server import run
        return run()

    from . import manage

    if sub == "install":
        return manage.install(rest)
    if sub == "uninstall":
        return manage.uninstall(rest)
    if sub == "restart":
        return manage.restart(rest)
    if sub == "stop":
        return manage.stop(rest)
    if sub == "logs":
        return manage.logs(rest)
    if sub == "status":
        return manage.status(rest)
    if sub == "doctor":
        return manage.doctor(rest)

    from . import client

    routes = {
        "devices": client.cmd_devices,
        "reset": client.cmd_reset,
        "flash": client.cmd_flash,
        "backup": client.cmd_backup,
        "chip": client.cmd_chip,
        "monitor": client.cmd_monitor,
    }
    if sub in routes:
        return routes[sub](rest)

    print(f"unknown command: serial {sub}\n", file=sys.stderr)
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
