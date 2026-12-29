"""Provisioning and supervision for serialsvc — orch's side of it.

Everything the service needs is created here and nowhere else: the venv that
carries pyserial/esptool, the launchd agent, the state directory. The agent
runs with ``KeepAlive`` and ``RunAtLoad`` so the device is reachable from the
VM after a reboot or a replug with nobody driving it -- the whole point is
that no human is in the loop.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from . import (
    DEFAULT_UNIT,
    STATE_DIR,
    STATUS_PROBE_UNITS,
    VENV_DIR,
    VENV_PACKAGES,
    bind,
    control_url,
    data_url,
    launchd_label,
    launchd_plist,
    log_file,
    orch_pythonpath,
    remove_claim,
    reset_cooldown,
    require_macos,
    service_python,
    shared_roots,
    state_dir,
    unit,
)


def _echo(message: str) -> None:
    print(f"  {message}")


def _venv_python_candidates() -> list[str]:
    """Interpreters that can build the service venv.

    esptool 5.x needs >= 3.10. Apple's /usr/bin/python3 is still 3.9 on this
    machine, which silently resolves to esptool 4.x and a different CLI, so
    prefer an explicit modern interpreter and fall back deliberately.
    """
    found = [sys.executable]
    for name in ("python3.13", "python3.12", "python3.14", "python3"):
        path = f"/opt/homebrew/bin/{name}"
        if os.path.exists(path):
            found.append(path)
    found.append("/usr/bin/python3")
    return found


def _usable_interpreter() -> str | None:
    for candidate in _venv_python_candidates():
        try:
            out = subprocess.run(
                [candidate, "-c",
                 "import sys; print('%d.%d' % sys.version_info[:2])"],
                capture_output=True, text=True, timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if out.returncode != 0:
            continue
        try:
            major, minor = (int(x) for x in out.stdout.strip().split("."))
        except ValueError:
            continue
        if (major, minor) >= (3, 10):
            return candidate
    return None


def provision_venv(upgrade: bool = False) -> int:
    """Create/refresh the service's own venv.

    ``upgrade`` only reaches ``VENV_PACKAGES`` (pyserial, esptool) -- it is
    not how a fix to this project's own source code (server.py, client.py,
    this file, ...) reaches the live process. The launchd agent imports
    ``orch.serialsvc`` fresh from ``orch_pythonpath()`` (the host's checkout
    of this repo) every time it starts, so a source fix needs the host
    checkout updated (e.g. ``git pull``) and then the agent restarted --
    ``orch serial restart`` (or ``install`` again) on the host -- not
    ``install --upgrade``. See ``restart()`` below.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not service_python().exists():
        interpreter = _usable_interpreter()
        if interpreter is None:
            print(
                "no Python >= 3.10 found; esptool 5.x requires it.\n"
                "Install one with: brew install python@3.13",
                file=sys.stderr,
            )
            return 1
        _echo(f"creating venv with {interpreter}")
        result = subprocess.run(
            [interpreter, "-m", "venv", str(VENV_DIR)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"venv creation failed: {result.returncode}\n{result.stderr}",
                  file=sys.stderr)
            return 1

    cmd = [str(service_python()), "-m", "pip", "install", "-q",
           "--disable-pip-version-check"]
    if upgrade:
        cmd.append("--upgrade")
    cmd.extend(VENV_PACKAGES)
    _echo(f"installing {', '.join(VENV_PACKAGES)}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"pip install failed:\n{result.stdout}\n{result.stderr}",
              file=sys.stderr)
        return 1
    return 0


def _installed_env(plist_path: Path) -> dict:
    try:
        with open(plist_path, "rb") as f:
            return plistlib.load(f).get("EnvironmentVariables") or {}
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}


def _resolve_serial_pin(argv: list[str], plist_path: Path) -> str:
    """The serial number this install pins the unit to.

    ``--serial X`` (or ``ORCH_SERIAL_SERIAL``) sets it; ``--serial ""`` or
    ``--serial any`` clears it. Otherwise an existing pin is kept: a routine
    ``install --upgrade`` must not quietly turn a pinned unit back into
    "first recognised device", which with two boards attached could be the
    other unit's board.
    """
    if "--serial" in argv:
        i = argv.index("--serial")
        value = argv[i + 1] if i + 1 < len(argv) else ""
        return "" if value.strip().lower() in ("", "any", "none") else value.strip()
    for arg in argv:
        if arg.startswith("--serial="):
            value = arg.split("=", 1)[1].strip()
            return "" if value.lower() in ("", "any", "none") else value
    env = os.environ.get("ORCH_SERIAL_SERIAL", "").strip()
    if env:
        return env
    return str(_installed_env(plist_path).get("ORCH_SERIAL_SERIAL", "")).strip()


def install(argv: list[str]) -> int:
    require_macos("install")
    me = unit()
    plist_path = launchd_plist()
    pin = _resolve_serial_pin(argv, plist_path)
    if me != DEFAULT_UNIT and not pin:
        # Unpinned, unit N would take the first recognised device -- with
        # identical boards that may be the very one unit 1 holds, and two
        # processes on one tty fight over it.
        print(
            f"unit {me} needs a board pinned by USB serial number:\n"
            f"  orch serial devices          # read the serial numbers\n"
            f"  orch serial install --unit {me} --serial <serial-number>",
            file=sys.stderr,
        )
        return 2
    if provision_venv(upgrade="--upgrade" in argv) != 0:
        return 1

    state_dir().mkdir(parents=True, exist_ok=True)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    host, data_port, control_port = bind()

    env = {
        "PATH": os.environ.get(
            "PATH", "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"),
        "PYTHONPATH": orch_pythonpath(),
        "PYTHONUNBUFFERED": "1",
    }
    # Carry only deliberate overrides into the agent. launchd jobs inherit
    # almost nothing, so anything the service should honour has to be named.
    for var in (
        "ORCH_SERIAL_DEVICE", "ORCH_SERIAL_VIDPID", "ORCH_SERIAL_BAUD",
        "ORCH_SERIAL_HOST", "ORCH_SERIAL_DATA_PORT",
        "ORCH_SERIAL_CONTROL_PORT", "ORCH_SERIAL_RESET_COOLDOWN",
        "ORCH_SERIAL_STALE_READ_GRACE", "ORCH_SERIAL_REENUMERATE_WAIT",
        "ORCH_SERIAL_STATE_DIR",
        "ORCH_SERIAL_IMAGE_ROOTS", "ORCH_SITES_ROOT",
    ):
        value = os.environ.get(var, "").strip()
        if value:
            env[var] = value
    if me != DEFAULT_UNIT:
        env["ORCH_SERIAL_UNIT"] = str(me)
    if pin:
        env["ORCH_SERIAL_SERIAL"] = pin

    log_path = log_file()
    plist = {
        "Label": launchd_label(),
        "ProgramArguments": [str(service_python()), "-m", "orch.serialsvc", "run"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
        "ProcessType": "Background",
        "EnvironmentVariables": env,
    }
    with open(plist_path, "wb") as f:
        plistlib.dump(plist, f)

    subprocess.run(["launchctl", "unload", str(plist_path)],
                   capture_output=True)
    result = subprocess.run(["launchctl", "load", str(plist_path)],
                            capture_output=True, text=True)
    if result.returncode != 0:
        print(f"launchctl load failed: {result.stderr}", file=sys.stderr)
        return 1

    _echo(f"unit:      {me}"
          f"{f'  (pinned to serial {pin})' if pin else ''}")
    _echo(f"installed: {plist_path}")
    _echo(f"log:       {log_path}")
    _echo(f"control:   http://{host}:{control_port}")
    _echo(f"data:      rfc2217://{host}:{data_port}")
    _echo(f"from VM:   {control_url()}")
    return 0


def uninstall(argv: list[str]) -> int:
    require_macos("uninstall")
    plist_path = launchd_plist()
    remove_claim(unit())
    if not plist_path.exists():
        _echo("no plist installed")
        return 0
    subprocess.run(["launchctl", "unload", str(plist_path)],
                   capture_output=True)
    plist_path.unlink()
    _echo(f"removed: {plist_path}")
    return 0


def _probe(timeout: float = 2.0, n: int | None = None) -> dict | None:
    try:
        with urllib.request.urlopen(
            f"{control_url(n)}/status", timeout=timeout
        ) as resp:
            return json.loads(resp.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def _owns(probe: dict) -> str:
    """One phrase for which board a unit owns."""
    pin = probe.get("serial_pin")
    actual = probe.get("serial_number")
    if pin:
        return f"serial {pin} (pinned)" + ("" if probe.get("device")
                                           else ", not attached")
    if actual:
        return f"serial {actual} (unpinned: first recognised device)"
    return "unpinned: first recognised device"


def _other_units() -> None:
    """One line per other unit that answers, so status says which board
    each instance owns."""
    me = unit()
    for n in range(1, STATUS_PROBE_UNITS + 1):
        if n == me:
            continue
        probe = _probe(timeout=1.0, n=n)
        if probe is None:
            continue
        _echo(f"unit {n}:    {control_url(n)}  {_owns(probe)}  "
              f"device {probe.get('device') or '(none attached)'}  "
              f"[orch serial --unit {n} ...]")


def status(argv: list[str]) -> int:
    probe = _probe()
    if probe is None:
        _echo(f"serialsvc: unreachable at {control_url()}"
              f"{'' if unit() == DEFAULT_UNIT else f' (unit {unit()})'}")
        plist_path = launchd_plist()
        if plist_path.exists():
            result = subprocess.run(["launchctl", "list", launchd_label()],
                                    capture_output=True, text=True)
            if result.returncode != 0:
                _echo(f"plist installed but not loaded ({plist_path})")
            else:
                _echo(result.stdout.rstrip())
            _echo(f"log: {log_file()}")
        else:
            flag = "" if unit() == DEFAULT_UNIT else f" --unit {unit()} --serial <sn>"
            _echo(f"not installed — run: orch serial install{flag}")
        _other_units()
        return 1

    _echo(f"serialsvc: up at {control_url()}")
    _echo(f"unit:      {probe.get('unit', unit())}")
    _echo(f"owns:      {_owns(probe)}")
    _echo(f"device:    {probe.get('device') or '(none attached)'}")
    if probe.get("uf2_volumes"):
        _echo(f"uf2 drive: {probe['uf2_volumes']}  (board in its bootloader)")
    if probe.get("device") and not probe.get("port_live"):
        _echo(f"           ! {probe.get('port_detail')}")
        _echo("           try: orch serial restart")
    _echo(f"resets:    {probe.get('resets')} "
          f"(cooldown {probe.get('cooldown_remaining_s')}s "
          f"of {probe.get('reset_cooldown_s')}s)")
    if probe.get("last_flash"):
        last = probe["last_flash"]
        _echo(f"last flash: {last.get('when')} "
              f"{'ok' if last.get('ok') else 'FAILED'} "
              f"({last.get('elapsed_s')}s)")
    _echo(f"monitor:   {data_url()}")
    _other_units()
    return 0


def restart(argv: list[str]) -> int:
    """Kickstart the launchd agent so it re-execs and re-imports fresh.

    This -- not ``install --upgrade`` -- is what ships a merged source fix:
    ``launchctl kickstart -k`` kills and respawns the process, which
    re-imports ``orch.serialsvc`` from disk. That only picks up a fix if the
    host's checkout of this repo already has it (``git pull`` on the host
    first); ``--upgrade`` governs the service's own pyserial/esptool venv,
    a separate thing entirely.
    """
    require_macos("restart")
    plist_path = launchd_plist()
    if not plist_path.exists():
        return install(argv)
    result = subprocess.run(
        ["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{launchd_label()}"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        subprocess.run(["launchctl", "load", str(plist_path)],
                       capture_output=True)
    _echo("serialsvc: restarted")
    return 0


def stop(argv: list[str]) -> int:
    require_macos("stop")
    plist_path = launchd_plist()
    if not plist_path.exists():
        _echo("no plist installed")
        return 0
    subprocess.run(["launchctl", "unload", str(plist_path)],
                   capture_output=True)
    _echo("serialsvc: stopped")
    return 0


def logs(argv: list[str]) -> int:
    require_macos("logs")
    log_path = log_file()
    if not log_path.exists():
        _echo(f"no log at {log_path}")
        return 1
    follow = "-f" in argv or "--follow" in argv
    cmd = ["tail"] + (["-f"] if follow else ["-n", "200"]) + [str(log_path)]
    return subprocess.run(cmd).returncode


def doctor(argv: list[str]) -> int:
    """Check every link in the chain and say which one is broken."""
    problems = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal problems
        mark = "ok  " if ok else "FAIL"
        print(f"  [{mark}] {label}{(' — ' + detail) if detail else ''}")
        if not ok:
            problems += 1

    from . import is_macos

    print("\nserialsvc doctor\n")

    if is_macos():
        check("venv interpreter", service_python().exists(),
              str(service_python()))
        if service_python().exists():
            out = subprocess.run(
                [str(service_python()), "-c",
                 "import serial, esptool, esp_pylib.serial_reset as r; "
                 "print(serial.__version__, esptool.__version__)"],
                capture_output=True, text=True,
            )
            check("pyserial + esptool importable", out.returncode == 0,
                  out.stdout.strip() or out.stderr.strip()[-120:])
        check("launchd plist", launchd_plist().exists(), str(launchd_plist()))
        if launchd_plist().exists():
            loaded = subprocess.run(["launchctl", "list", launchd_label()],
                                    capture_output=True, text=True)
            check("agent loaded", loaded.returncode == 0)
    else:
        _echo("running inside the VM — host-side checks skipped\n")

    probe = _probe()
    check("control plane reachable", probe is not None, control_url())

    if probe is not None:
        check("device attached", bool(probe.get("attached")),
              probe.get("device") or "nothing recognised on USB")
        if probe.get("attached"):
            # A VID:PID match at a path only means *something* recognised
            # is plugged in -- it is exactly what stayed green the whole
            # time a swapped device left every real operation failing with
            # errno 6. This is the actual open/close check that catches it.
            check("port opens (not a stale handle from a device swap)",
                  bool(probe.get("port_live")), probe.get("port_detail") or "")
        volumes = probe.get("uf2_volumes")
        if isinstance(volumes, str):
            check("UF2 bootloader drives readable", False,
                  f"{volumes} -- grant the serialsvc python Removable Volumes "
                  f"access in Privacy & Security")
        elif volumes:
            _echo(f"         UF2 bootloader drive mounted: {', '.join(volumes)}")
        check("accepting monitor clients",
              bool(probe.get("data_client_accepted")),
              "busy with a flash" if not probe.get("data_client_accepted") else "")

    roots = ", ".join(str(r) for r in shared_roots())
    check("shared image roots exist",
          all(r.exists() for r in shared_roots()), roots)

    print()
    if problems:
        if (problems == 1 and probe is not None and probe.get("attached")
                and not probe.get("port_live")):
            # The daemon reopens on its own the next time a real operation
            # runs (monitor/reset/flash) -- this check caught the stale
            # handle, it doesn't need a restart to clear it.
            print("  1 problem(s): stale handle on a device that is "
                  "otherwise attached.\n"
                  "  the next monitor/reset/flash should reopen it "
                  "automatically; if it doesn't, try: orch serial restart\n")
        else:
            print(f"  {problems} problem(s). "
                  f"On the host try: orch serial install && orch serial restart\n")
        return 1
    print(f"  all good. reset cooldown is {reset_cooldown():.0f}s.\n")
    return 0
