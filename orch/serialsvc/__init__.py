"""Serial/USB device service — orch's side of the host-owned tty.

Why this exists at all: the Lima VM runs ``vmType: vz``, and
Virtualization.framework exposes no generic USB passthrough (its USB API
covers mass storage only). Lima has no USB stanza either. So a USB-serial
adapter plugged into the Mac can never appear as a device *inside* the VM,
and every Claude session that needs one lives in the VM.

The shape that follows from that: macOS owns the tty, and this service hands
the VM everything it needs over loopback.

    rfc2217://127.0.0.1:4700   data, baud, flush   (monitor, in-VM esptool)
    http://127.0.0.1:4701      control plane       (reset, flash, status)

Both bind loopback only. The guest reaches them as ``host.lima.internal``
because Lima's user-mode network forwards the gateway to the host's loopback
stack, so nothing is exposed to the LAN.

Two hard-won details are encoded in the control plane rather than left to
callers:

*Bootloader entry cannot be done from the VM.* ESP32 auto-reset circuits are
interlocked -- asserting both DTR and RTS pulls neither EN nor IO0 low -- so
entering download mode requires changing both lines in a single
``ioctl(TIOCMSET)``. RFC 2217 carries one control line per subnegotiation,
making the invalid intermediate state ~50ms wide, which releases reset with
IO0 still high and boots the application instead. Hence ``POST
/download-mode``: the host performs the atomic pulse train, and the guest
runs esptool with ``--before no-reset``. (Not for the chip's own
USB-Serial-JTAG peripheral, 303a:1001: there that pulse train is a plain
chip reset that re-enumerates USB, so a host-side flash lets esptool do its
USB-JTAG reset itself; see ``USB_JTAG_VIDPID``.)

*Resets are not free.* On a board driving a cellular modem, every reset
restarts the modem's attach sequence; repeated failed attaches walk it into
multi-minute 3GPP backoff. esptool's default strategy re-runs its reset on
every connect attempt, so one failed flash can mean seven modem restarts.
Every reset here is deliberate, counted, and rate-limited (see
``reset_cooldown``), so an agent retrying in a loop cannot quietly thrash the
hardware.
"""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

SERVICE_NAME = "orch-serialsvc"
LAUNCHD_LABEL = "com.orch.serialsvc"

# ── Filesystem layout ───────────────────────────────────────────────────────
# Same reasoning as fetchsvc: inside the VM the host's ~/Apps is virtiofs
# mounted at the *host's* path, not under $HOME, so there is no portable way
# to derive it. Prefer an explicit setting; fall back to the known path.
_FALLBACK_SITES_ROOT = Path("/Users/joshuaodmark/Apps")

CONFIG_DIR = Path.home() / ".config" / "orch"
# Unit 1's state directory, which is also the base every other unit's is
# derived from (``state_dir()``) and where the one shared venv lives.
STATE_DIR = Path(
    os.environ.get("ORCH_SERIAL_STATE_DIR") or (Path.home() / ".orch" / "serial")
).expanduser()
LOG_FILE = STATE_DIR / "serialsvc.log"  # unit 1's; see ``log_file()``

# The service's own virtualenv. pyserial and esptool live here rather than in
# orch's dependency set: orch stays importable with nothing but the stdlib,
# which is what lets the VM-side client run on the guest's system python.
VENV_DIR = STATE_DIR / "venv"
VENV_PACKAGES = ("pyserial>=3.5", "esptool>=5.0")

LAUNCHD_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_DATA_PORT = 4700
DEFAULT_CONTROL_PORT = 4701

# ── Units: one service process per board ───────────────────────────────────
# Two identical boards (same VID:PID) cannot be told apart by anything but
# their USB serial number, and one process owns exactly one tty. So a second
# board gets a second copy of the same service -- "unit 2" -- with its own
# ports, state directory, log, reset budget and launchd agent, pinned to its
# board by serial number (``ORCH_SERIAL_SERIAL``). Unit 1 is what existed
# before units did, and with nothing configured it is exactly that.
#
#   unit 1   data 4700  control 4701  ~/.orch/serial     com.orch.serialsvc
#   unit 2   data 4710  control 4711  ~/.orch/serial-2   com.orch.serialsvc.2
#
# Clients pick a unit with ``--unit N`` or ``ORCH_SERIAL_UNIT=N``.
DEFAULT_UNIT = 1
UNIT_PORT_STRIDE = 10
# How many units ``orch serial status`` looks for beyond the selected one.
STATUS_PROBE_UNITS = 3

# Idle/monitor baud. 115200 is the ESP-IDF console and ROM-loader default;
# an application that reconfigures UART0 (ours drops to 9600 after boot)
# needs --baud on the monitor call.
DEFAULT_BAUD = 115200

# Seconds between resets the service will honour. Tuned for hardware where a
# reset costs a cellular re-attach, not for how fast the chip can reboot.
DEFAULT_RESET_COOLDOWN = 60.0

# Seconds a fresh monitor session gives a handle to produce its first byte
# before treating it as suspect. Not a general idle timeout -- a monitor
# legitimately sits quiet for minutes waiting on a sentinel log line. This
# only fires in the opening window right after connecting, which is exactly
# where a handle can look open (``is_open`` true, ``in_waiting`` raising
# nothing) while actually belonging to a device that reset and moved on: a
# real boot prints its first lines within a couple of seconds, so silence
# past this grace period is the signal, not the data itself. See
# ``Redirector._try_heal`` in server.py.
DEFAULT_STALE_READ_GRACE = 5.0

# USB-serial bridges worth claiming, by (vid, pid). Matching on identity
# rather than on a /dev path matters: the macOS node name embeds the USB
# location ID (/dev/cu.usbserial-11240), so it changes the moment the cable
# moves to a different hub port.
KNOWN_ADAPTERS: dict[tuple[int, int], str] = {
    (0x1A86, 0x7523): "QinHeng CH340/CH341",
    (0x1A86, 0x55D4): "QinHeng CH9102",
    (0x10C4, 0xEA60): "Silicon Labs CP210x",
    (0x0403, 0x6001): "FTDI FT232R",
    (0x0403, 0x6015): "FTDI FT231X",
    (0x303A, 0x1001): "Espressif USB-Serial-JTAG",
}

# The ESP32-C3/S3/C6/H2/P4 on-chip USB-Serial-JTAG peripheral. Listed above
# as a known adapter, but it is not a bridge in front of the chip: it *is*
# the chip. DTR/RTS are decoded by the peripheral itself (any line state
# with RTS asserted and DTR not is a chip reset), and a chip reset can drop
# the device off the bus for about a second while it re-enumerates. So it
# gets esptool's own reset (``--before default-reset`` picks
# USBJTAGSerialReset for this PID), line states on open that never pass
# through the reset combination, and a wait for re-enumeration after every
# reset. See ``DeviceOwner`` in server.py.
USB_JTAG_VIDPID = (0x303A, 0x1001)

# Seconds to wait for a USB-Serial-JTAG device to come back after a reset
# (ours, esptool's, or the chip's own watchdog) before calling it gone.
# Re-enumeration takes about a second on macOS; this leaves headroom for a
# blank-flash board whose ROM watchdog resets it every few seconds.
DEFAULT_REENUMERATE_WAIT = 10.0

# Boards whose MCU *is* the USB device (RP2040, SAMD, ESP32-S2/S3 under
# CircuitPython/Arduino), matched by vendor alone: the PID changes with the
# firmware -- CircuitPython, Arduino and MicroPython each enumerate the same
# Feather RP2040 differently. These are a different animal from the bridges
# above: DTR/RTS reach no reset pins, bootloader entry is a 1200-baud touch,
# and firmware goes on as a UF2 file copied to a drive, not through esptool.
NATIVE_USB_VENDORS: dict[int, str] = {
    0x239A: "Adafruit",
    0x2E8A: "Raspberry Pi",
}


def is_macos() -> bool:
    return platform.system() == "Darwin"


def sites_root() -> Path:
    """Root holding the project checkouts (``~/Apps``, mounted at the same
    absolute path inside the VM)."""
    env = os.environ.get("ORCH_SITES_ROOT", "").strip()
    if env:
        return Path(env).expanduser()
    return _FALLBACK_SITES_ROOT


def shared_roots() -> tuple[Path, ...]:
    """Directories a firmware image may be read from.

    A flash request names a path, never a payload, because ~/Apps is
    virtiofs-mounted at an identical absolute path on both sides -- a VM build
    is already readable by the host with no copying. Restricting to the shared
    roots keeps that property honest: a path that resolves outside them does
    not mean the same thing in both places, so it is refused rather than
    silently read from the host's filesystem.
    """
    extra = os.environ.get("ORCH_SERIAL_IMAGE_ROOTS", "").strip()
    roots = [sites_root()]
    if extra:
        roots.extend(Path(p).expanduser() for p in extra.split(os.pathsep) if p)
    return tuple(roots)


def service_python() -> Path:
    """Interpreter with pyserial + esptool available."""
    return VENV_DIR / "bin" / "python"


def orch_path_entries() -> tuple[Path, ...]:
    """Repo root(s) that ``import orch`` should resolve from."""
    return (Path(__file__).resolve().parents[2],)


def orch_pythonpath() -> str:
    return os.pathsep.join(str(p) for p in orch_path_entries())


def unit() -> int:
    """Which service unit this process is (server) or talks to (client)."""
    raw = os.environ.get("ORCH_SERIAL_UNIT", "").strip()
    try:
        n = int(raw) if raw else DEFAULT_UNIT
    except ValueError:
        return DEFAULT_UNIT
    return n if n >= 1 else DEFAULT_UNIT


def parse_unit(raw: str) -> int:
    """Strict form for the command line: a typo must not silently fall back
    to unit 1 and flash or reset the other board."""
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"--unit wants a number >= 1, not {raw!r}")
    if n < 1:
        raise ValueError(f"--unit wants a number >= 1, not {raw!r}")
    return n


def _is_current(n: int | None) -> bool:
    return n is None or n == unit()


def state_dir(n: int | None = None) -> Path:
    """Per-unit state (log, claim). Unit 1 keeps the historical directory;
    unit N is its sibling ``<dir>-N``."""
    n = unit() if n is None else n
    if n == DEFAULT_UNIT:
        return STATE_DIR
    return STATE_DIR.with_name(f"{STATE_DIR.name}-{n}")


def log_file(n: int | None = None) -> Path:
    return state_dir(n) / "serialsvc.log"


def launchd_label(n: int | None = None) -> str:
    n = unit() if n is None else n
    return LAUNCHD_LABEL if n == DEFAULT_UNIT else f"{LAUNCHD_LABEL}.{n}"


def launchd_plist(n: int | None = None) -> Path:
    return LAUNCHD_PLIST.with_name(f"{launchd_label(n)}.plist")


# ── Pinning a board by USB serial number ───────────────────────────────────
# For the ESP32's USB-Serial-JTAG the serial number is the chip's MAC, stable
# across ports, reboots, flashes and re-enumeration -- unlike the /dev node,
# which is keyed to the USB location, and unlike VID:PID, which two
# identical boards share.


def normalise_serial(raw: str | None) -> str:
    """Comparison form of a USB serial number: case and the usual separators
    do not count, so ``90:70:69:26:6C:70`` matches ``90706926 6c70``."""
    if not raw:
        return ""
    return "".join(c for c in str(raw).lower() if c not in ":-. _")


def serial_pin() -> str:
    """This unit's pinned serial number (normalised), or "" when unpinned."""
    return normalise_serial(os.environ.get("ORCH_SERIAL_SERIAL", "").strip())


def select_device(devices: list[dict], *, serial: str = "",
                  vidpid: str = "", exclude: frozenset[str] | set[str] = frozenset()
                  ) -> dict | None:
    """The device a unit owns, from ``list_devices()`` output.

    - ``serial`` (normalised) pins the board: only a device with that serial
      number matches, recognised adapter or not, and if it is absent the
      answer is None -- never "some other board instead". This is what
      re-enumeration after a reset resolves through, so a pinned unit finds
      its own board again wherever it reappears.
    - ``vidpid`` ("303a:1001") narrows further, as ``ORCH_SERIAL_VIDPID``
      always has; on its own it is the first device with that identity.
    - neither: the first recognised device, as before units existed, except
      that boards ``exclude``d (pinned by another unit) are skipped, so an
      unpinned unit 1 cannot take unit 2's board.
    """
    for dev in devices:
        sn = normalise_serial(dev.get("serial_number"))
        if serial:
            if sn != serial:
                continue
        elif sn and sn in exclude:
            continue
        if vidpid:
            if f"{dev.get('vid')}:{dev.get('pid')}" != vidpid:
                continue
        elif not serial and not dev.get("recognised"):
            continue
        return dev
    return None


def claims_dir() -> Path:
    """Where each pinned unit records the serial number it owns, shared by
    all units on the host."""
    return STATE_DIR / "claims"


def write_claim(n: int, serial_raw: str) -> None:
    claims_dir().mkdir(parents=True, exist_ok=True)
    (claims_dir() / f"unit-{n}").write_text(serial_raw.strip() + "\n")


def remove_claim(n: int) -> None:
    try:
        (claims_dir() / f"unit-{n}").unlink()
    except FileNotFoundError:
        pass


def claims() -> dict[int, str]:
    """{unit: raw serial} for every pinned unit that has started."""
    found: dict[int, str] = {}
    try:
        entries = list(claims_dir().iterdir())
    except OSError:
        return found
    for entry in entries:
        name = entry.name
        if not name.startswith("unit-"):
            continue
        try:
            n = int(name[len("unit-"):])
            value = entry.read_text().strip()
        except (ValueError, OSError):
            continue
        if value:
            found[n] = value
    return found


def claimed_by_others(n: int | None = None) -> frozenset[str]:
    """Normalised serials pinned by units other than ``n``."""
    n = unit() if n is None else n
    return frozenset(normalise_serial(v) for u, v in claims().items() if u != n)


def bind(n: int | None = None) -> tuple[str, int, int]:
    """(host, data_port, control_port) for a unit's two listeners.

    Port overrides in the environment belong to the current unit only; any
    other unit is at its default ports.
    """
    n = unit() if n is None else n
    current = _is_current(n)
    host = os.environ.get("ORCH_SERIAL_HOST", "").strip() or DEFAULT_HOST
    offset = UNIT_PORT_STRIDE * (n - 1)

    def _port(var: str, default: int) -> int:
        raw = os.environ.get(var, "").strip() if current else ""
        try:
            return int(raw) if raw else default
        except ValueError:
            return default

    return (
        host,
        _port("ORCH_SERIAL_DATA_PORT", DEFAULT_DATA_PORT + offset),
        _port("ORCH_SERIAL_CONTROL_PORT", DEFAULT_CONTROL_PORT + offset),
    )


def reset_cooldown() -> float:
    raw = os.environ.get("ORCH_SERIAL_RESET_COOLDOWN", "").strip()
    try:
        return float(raw) if raw else DEFAULT_RESET_COOLDOWN
    except ValueError:
        return DEFAULT_RESET_COOLDOWN


def stale_read_grace() -> float:
    raw = os.environ.get("ORCH_SERIAL_STALE_READ_GRACE", "").strip()
    try:
        return float(raw) if raw else DEFAULT_STALE_READ_GRACE
    except ValueError:
        return DEFAULT_STALE_READ_GRACE


def reenumerate_wait() -> float:
    raw = os.environ.get("ORCH_SERIAL_REENUMERATE_WAIT", "").strip()
    try:
        return float(raw) if raw else DEFAULT_REENUMERATE_WAIT
    except ValueError:
        return DEFAULT_REENUMERATE_WAIT


def control_host() -> str:
    """Where the control plane is reachable *from the caller*.

    The same ``orch serial`` verbs run on the host and in the VM; only the
    address of the host's loopback differs.
    """
    override = os.environ.get("ORCH_SERIAL_CONTROL_HOST", "").strip()
    if override:
        return override
    return DEFAULT_HOST if is_macos() else "host.lima.internal"


def _remote_port(var: str, port: int, n: int | None) -> int:
    raw = os.environ.get(var, "").strip() if _is_current(n) else ""
    try:
        return int(raw) if raw else port
    except ValueError:
        return port


def control_url(n: int | None = None) -> str:
    _, _, port = bind(n)
    port = _remote_port("ORCH_SERIAL_CONTROL_PORT_REMOTE", port, n)
    return f"http://{control_host()}:{port}"


def data_url(n: int | None = None) -> str:
    """pyserial URL for the data plane, as seen by the caller.

    ``ign_set_control`` is not optional: without it a client's control-line
    writes race the download mode the host just established, and the
    sequential DTR/RTS transitions would knock the chip back into the
    application. Bootloader entry belongs to ``POST /download-mode``.
    """
    _, port, _ = bind(n)
    port = _remote_port("ORCH_SERIAL_DATA_PORT_REMOTE", port, n)
    return f"rfc2217://{control_host()}:{port}?ign_set_control"


def require_macos(command: str) -> None:
    """Fail fast for verbs that drive launchd or the tty itself."""
    if is_macos():
        return
    print(
        f"orch serial {command}: host-only — it manages the launchd agent and\n"
        f"the USB tty, neither of which exists inside the VM.\n\n"
        f"Run it in a terminal on the macOS host.\n\n"
        f"From the VM these work against {control_url()}:\n"
        f"  orch serial [--unit N] status | devices | monitor | flash | reset | backup",
        file=sys.stderr,
    )
    raise SystemExit(2)
