"""The serialsvc daemon: RFC 2217 data plane + HTTP control plane.

Runs under launchd on the macOS host. Requires the service venv (pyserial,
esptool); see ``orch serial install``.

Exclusivity is the central concern. One tty, three kinds of consumer:

  * a long-lived RFC 2217 session (monitoring from the VM),
  * atomic DTR/RTS pulse trains (bootloader entry, hard reset),
  * an esptool subprocess (flash, backup, chip id).

The subprocess needs the port to itself, so ``DeviceOwner.exclusive()``
drops any live data session, closes the port, runs the operation, and
reopens. A monitor client therefore sees its connection drop during a flash,
which is both unavoidable and the honest signal.

Staleness is the other central concern. The macOS node name
(``/dev/cu.usbserial-XXXXX``) is keyed to the USB location ID, so a device
swapped behind the same physical port -- same adapter, different board --
keeps the same path. ``is_open`` on a cached ``Serial`` object only tracks
whether *this process* called ``close()``, not whether the fd still belongs
to a live device, so a naive cache stays "open" and reports healthy forever
while every ioctl on it fails with ``OSError(6, 'Device not configured')``.
``DeviceOwner._open()`` screens for this on every call (``_handle_is_live()``)
and reopens fresh rather than trusting the cache; ``live_check()`` exposes
the same screen, read-only, for ``doctor``/``status`` to report it instead of
staying green.

A second, nastier flavour of staleness has no errno at all. A device's own
reset (e.g. the one esptool issues at the end of a flash) can detach and
re-present its USB-CDC interface without ever changing the macOS node name,
the same way a physical swap behind a USB-serial adapter does not. Unlike
the swap case, though, an fd opened against the pre-reset instance does not
reliably start raising on ioctls afterward -- ``in_waiting`` can keep
answering 0, cleanly, forever. There is no exception for ``_handle_is_live()``
to catch, because nothing is wrong with the fd by any check that does not
involve time: it is just no longer connected to anything that will ever send
another byte. ``Redirector._try_heal()`` is the time-based check that
catches this instead: a fresh monitor session that relays zero bytes within
``stale_read_grace()`` seconds of connecting is suspect -- a real boot prints
its first lines within a couple of seconds -- and gets exactly one forced
reopen before anyone concludes the device itself is silent.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import serial
import serial.rfc2217
import serial.tools.list_ports

# Espressif's own pulse trains, shared by esptool and esp-idf-monitor.
# Imported rather than reimplemented: the DTR/RTS convention here is
# active-low (asserted drives the pin LOW, so PIN_LOW is True), and getting
# one step backwards silently boots the application instead of the ROM
# loader. That bug is invisible except as "No serial data received".
from esp_pylib.serial_reset import hard_reset as esp_hard_reset
from esp_pylib.serial_reset import unix_tight_bootloader_reset
from esp_pylib.serial_reset import usb_jtag_bootloader_reset

from . import (
    DEFAULT_BAUD,
    KNOWN_ADAPTERS,
    NATIVE_USB_VENDORS,
    USB_JTAG_VIDPID,
    bind,
    claimed_by_others,
    claims,
    log_file,
    normalise_serial,
    reenumerate_wait,
    reset_cooldown,
    remove_claim,
    select_device,
    serial_pin,
    service_python,
    shared_roots,
    stale_read_grace,
    state_dir,
    uf2,
    unit,
    write_claim,
)

log = logging.getLogger("serialsvc")

# esptool is given a generous ceiling: a 4MB read at 230400 runs several
# minutes, and killing it mid-erase is worse than waiting.
FLASH_TIMEOUT = 1800.0

# macOS's signature for "the fd is attached to a device that is no longer
# there": an ENXIO from the kernel, surfaced by pyserial as either a bare
# OSError(6, 'Device not configured') or a SerialException wrapping it (e.g.
# "Could not configure port: (6, 'Device not configured')"). This is exactly
# what a USB device swap behind the same OS path produces -- the macOS node
# name is keyed to the USB location ID, so the new device gets the *same*
# /dev/cu.* path, but any fd opened against the old device is permanently
# dead. It does not clear on retry or on a physical reconnect; only a fresh
# open() against the (new) path works.
_STALE_DEVICE_ERRNO = 6

# How long to watch for a USB-Serial-JTAG node to disappear after a reset
# before assuming this reset kept USB up (see ``_wait_reenumerated``).
_REENUM_GONE_WATCH = 1.5


def _is_stale_device_error(exc: BaseException) -> bool:
    """True for the specific errno-6 'device swapped under us' signature."""
    if getattr(exc, "errno", None) == _STALE_DEVICE_ERRNO:
        return True
    return "Device not configured" in str(exc)


def _text_has_stale_device_error(*texts: str) -> bool:
    """Same check against subprocess output (esptool has no exception to
    inspect -- the daemon only sees its stdout/stderr)."""
    return any("Device not configured" in t for t in texts if t)


# What esptool prints when the port itself went away under it, as opposed
# to the chip not answering: the node vanished before esptool's open, or
# died mid-connect when the chip reset and re-enumerated.
_PORT_GONE_MARKERS = ("Device not configured", "could not open port",
                      "No such file or directory")


def _text_has_port_gone(*texts: str) -> bool:
    return any(m in t for t in texts if t for m in _PORT_GONE_MARKERS)


# ── device discovery ───────────────────────────────────────────────────────


def list_devices() -> list[dict]:
    """Serial devices present, recognised adapters first.

    On macOS both /dev/tty.* and /dev/cu.* exist for one device; cu ("call
    out") is the right one for a host-initiated session because it does not
    block waiting for carrier detect.
    """
    found = []
    for p in serial.tools.list_ports.comports():
        if p.device.startswith("/dev/tty.") and os.path.exists(
            p.device.replace("/dev/tty.", "/dev/cu.")
        ):
            continue
        vid, pid = p.vid, p.pid
        known = KNOWN_ADAPTERS.get((vid, pid)) if vid is not None else None
        native = known is None and vid in NATIVE_USB_VENDORS
        if native:
            known = f"{NATIVE_USB_VENDORS[vid]} native USB ({p.description})"
        found.append({
            "device": p.device,
            "vid": f"{vid:04x}" if vid is not None else None,
            "pid": f"{pid:04x}" if pid is not None else None,
            "adapter": known,
            "native_usb": native,
            "serial_number": p.serial_number,
            "location": p.location,
            "description": p.description,
            "recognised": known is not None,
        })
    found.sort(key=lambda d: (not d["recognised"], d["device"]))
    return found


def resolve_device_info(preferred: str | None = None) -> dict | None:
    """Pick the tty to own, with what is known about it.

    Identity beats path: ORCH_SERIAL_DEVICE may name a literal node, but the
    default is the first recognised USB-serial bridge, because the macOS node
    name embeds the USB location ID and changes when the cable moves ports.
    ORCH_SERIAL_SERIAL pins one board by USB serial number, which is how two
    units with identical boards each keep their own (see ``select_device``).
    """
    devices = list_devices()
    explicit = preferred or os.environ.get("ORCH_SERIAL_DEVICE", "").strip()
    if explicit:
        if not os.path.exists(explicit):
            return None
        return next((d for d in devices if d["device"] == explicit),
                    {"device": explicit, "vid": None, "pid": None})

    pin = serial_pin()
    return select_device(
        devices,
        serial=pin,
        vidpid=os.environ.get("ORCH_SERIAL_VIDPID", "").strip().lower(),
        exclude=frozenset() if pin else claimed_by_others(),
    )


def resolve_device(preferred: str | None = None) -> str | None:
    info = resolve_device_info(preferred)
    return info["device"] if info else None


def is_usb_jtag_info(info: dict | None) -> bool:
    """Is this the chip's own USB-Serial-JTAG peripheral (303a:1001)?"""
    if not info or info.get("vid") is None or info.get("pid") is None:
        return False
    return (int(info["vid"], 16), int(info["pid"], 16)) == USB_JTAG_VIDPID


def is_native_usb(path: str | None) -> bool:
    return any(d["device"] == path and d["native_usb"] for d in list_devices())


def native_usb_device() -> str | None:
    """The board a 1200-baud touch may be aimed at.

    Never ``resolve_device()``: with an ESP32 on a CH340 also attached, that
    can name the bridge, and opening a bridge toggles DTR -- a reset of the
    wrong board, and on this rig a cellular re-attach. A unit pinned by
    serial number only ever touches its own board; an unpinned one skips the
    boards other units have pinned.
    """
    pin = serial_pin()
    others = frozenset() if pin else claimed_by_others()
    for dev in list_devices():
        if not dev["native_usb"]:
            continue
        sn = normalise_serial(dev.get("serial_number"))
        if (pin and sn != pin) or (not pin and sn and sn in others):
            continue
        return dev["device"]
    return None


def touch_1200(path: str) -> None:
    """Ask a running CircuitPython/Arduino/TinyUSB firmware to reboot into
    its UF2 bootloader.

    The convention is the line coding, not the bytes: the firmware watches
    for the host setting 1200 baud and then dropping DTR. The device
    disconnects as it reboots, so errors on the way out are expected.
    """
    ser = serial.Serial()
    ser.port = path
    ser.baudrate = 1200
    ser.open()
    try:
        ser.dtr = False
    except (OSError, serial.SerialException):
        pass
    try:
        ser.close()
    except (OSError, serial.SerialException):
        pass
    log.info("1200-baud touch sent to %s", path)


# ── the one owner of the tty ───────────────────────────────────────────────


class DeviceOwner:
    def __init__(self, baud: int = DEFAULT_BAUD):
        self.baud = baud
        self._lock = threading.RLock()
        self._serial: serial.Serial | None = None
        self._session: "Redirector | None" = None
        self._blocked = False
        # Whether the device most recently resolved was a USB-Serial-JTAG
        # chip. Remembered across a resolve that finds nothing, because that
        # is exactly the moment it matters: such a device vanishes for about
        # a second on every chip reset, and "absent" then means "wait", not
        # "gone".
        self.usb_jtag = False
        self.resets = 0
        self.last_reset: float | None = None
        self.last_flash: dict | None = None

    # -- open/close ---------------------------------------------------------

    def device_info(self) -> dict | None:
        info = resolve_device_info()
        if info is not None:
            self.usb_jtag = is_usb_jtag_info(info)
        return info

    def device_path(self) -> str | None:
        info = self.device_info()
        return info["device"] if info else None

    def _wait_for_device(self, timeout: float) -> str | None:
        """Poll for the device to be present again, e.g. after a USB-Serial-
        JTAG chip reset re-enumerated it. Returns its (possibly new) path."""
        deadline = time.monotonic() + timeout
        while True:
            path = self.device_path()
            if path is not None or time.monotonic() >= deadline:
                return path
            time.sleep(0.2)

    def _wait_reenumerated(self, path: str | None) -> str | None:
        """After resetting a USB-Serial-JTAG device: let the old node go,
        then wait for the new one.

        A chip reset can take the device off the bus, and opening the node
        in the instant before it disappears hands back an fd that dies a
        moment later (errno 6). So watch briefly for the disappearance
        first; if it never goes (a reset that kept USB up), nothing is lost
        but the short watch.
        """
        gone_by = time.monotonic() + _REENUM_GONE_WATCH
        while time.monotonic() < gone_by:
            if path is None or self.device_path() != path:
                break
            time.sleep(0.1)
        found = self._wait_for_device(reenumerate_wait())
        if found is None:
            log.warning("USB-Serial-JTAG device did not re-enumerate within "
                        "%.0fs of a reset", reenumerate_wait())
        else:
            log.info("USB-Serial-JTAG device back at %s", found)
        return found

    def _new_serial(self, path: str, baud: int, usb_jtag: bool,
                    native: bool = False) -> serial.Serial:
        """An unopened handle with line states preset for this device.

        Deasserted on open for a UART bridge so merely starting the daemon,
        or reconnecting after a flash, does not pulse EN and restart the
        application.

        A native-USB board is the opposite case: DTR reaches no reset pin,
        and TinyUSB firmware (CircuitPython, Arduino-Pico, Pico SDK stdio)
        treats it as "a terminal is listening" and discards console output
        until it is asserted -- a monitor would connect and see nothing.

        USB-Serial-JTAG is a third case: the peripheral resets the chip
        whenever RTS is asserted with DTR not. The OS asserts both lines on
        open and pyserial then applies DTR before RTS, so the bridge preset
        (both low) walks (1,1) -> (0,1) -> (0,0) and resets the chip on
        every monitor connect (rst:0x15 USB_UART_CHIP_RESET). Keeping DTR
        asserted walks (1,1) -> (1,0) instead, and from (0,0) it is
        (1,0) -> (1,0): never the reset state either way.
        """
        ser = serial.serial_for_url(path, do_not_open=True)
        ser.baudrate = baud
        ser.timeout = 0.5
        ser.dtr = True if usb_jtag else native
        ser.rts = False
        return ser

    def _open_raw(self, path: str, baud: int, usb_jtag: bool,
                  native: bool = False) -> serial.Serial:
        """Open ``path``; for USB-Serial-JTAG, ride out a re-enumeration.

        A node that is mid-re-enumeration either is missing ("could not
        open port") or opens into ENXIO ("Device not configured"). Both
        clear on their own within a second or two, so retry until
        ``reenumerate_wait()`` rather than failing on the first.
        """
        deadline = time.monotonic() + (reenumerate_wait() if usb_jtag else 0)
        while True:
            ser = self._new_serial(path, baud, usb_jtag, native)
            try:
                ser.open()
                return ser
            except (OSError, serial.SerialException) as e:
                if not usb_jtag or time.monotonic() >= deadline:
                    raise
                log.info("%s not ready (%s); waiting for re-enumeration",
                         path, e)
            time.sleep(0.25)
            path = self.device_path() or path

    def _handle_is_live(self) -> bool:
        """Does the cached handle's fd still belong to a live device?

        ``pyserial``'s ``is_open`` only tracks whether *this object's*
        ``close()`` has been called -- it says nothing about whether the
        underlying fd still points at a real device. After a USB swap behind
        the same path, the fd is permanently dead and every ioctl on it
        raises; ``in_waiting`` is a cheap one to use as the probe.
        """
        try:
            self._serial.in_waiting
            return True
        except (OSError, serial.SerialException):
            return False

    def _open(self) -> serial.Serial:
        path = self.device_path()
        if path is None and self.usb_jtag:
            path = self._wait_for_device(reenumerate_wait())
        if path is None:
            self._close()
            raise FileNotFoundError("no recognised serial device attached")
        if (self._serial is not None and self._serial.is_open
                and self._serial.port == path and self._handle_is_live()):
            return self._serial
        if self._serial is not None:
            # Either a device swap left the old fd dead, or the resolved
            # path moved out from under it -- either way the cached handle
            # is no good and the only fix is to open a fresh one.
            log.warning("stale handle on %s; closing and reopening", path)
            self._close()
        usb_jtag = self.usb_jtag
        ser = self._open_raw(path, self.baud, usb_jtag,
                             native=not usb_jtag and is_native_usb(path))
        self._serial = ser
        log.info("opened %s @ %d", path, ser.baudrate)
        return ser

    def _close(self) -> None:
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None

    @contextmanager
    def port(self):
        """Borrow the open port under the lock."""
        with self._lock:
            yield self._open()

    def reopen_for_session(self) -> serial.Serial:
        """Force a fresh handle, bypassing the cache's own live-looking
        verdict.

        ``_open()`` only reopens when ``_handle_is_live()`` catches an
        exception, which the no-errno staleness flavour never produces. A
        session's own stale-read watchdog (``Redirector._try_heal``) has
        evidence ``_handle_is_live()`` cannot see -- zero bytes delivered in
        the window right after a reset, when a real device would already be
        chattering -- so it calls this instead of relying on the cache.
        """
        with self._lock:
            self._close()
            return self._open()

    def set_baud(self, baud: int) -> None:
        """Retune the line rate. Costs no reset.

        Needed because an application may reconfigure UART0 after boot (ours
        drops from the 115200 IDF console to 9600), so the right monitor rate
        differs from the right flashing rate.

        This is also where the original device-swap bug showed up: a
        ``monitor`` call sets the baud before connecting, which touched
        ``self._serial.baudrate`` directly on a cached handle. If that
        handle was stale (device swapped behind the same path), the ioctl
        failed with ``OSError(6, 'Device not configured')`` *before* the
        liveness check in ``_open()`` ever ran, and the error reached the
        client as a bare ``SerialException``. Route the stale case through
        the same close-and-reopen the rest of the owner uses, instead of
        reconfiguring a handle that may already be dead.
        """
        with self._lock:
            self.baud = baud
            if self._serial is not None and self._serial.is_open:
                if not self._handle_is_live():
                    log.warning("stale handle while setting baud; reopening")
                    self._close()
                else:
                    try:
                        self._serial.baudrate = baud
                        # Whatever is already buffered was framed at the old
                        # rate and would surface as a burst of mojibake in
                        # the monitor.
                        self._serial.reset_input_buffer()
                    except (OSError, serial.SerialException) as e:
                        if not _is_stale_device_error(e):
                            raise
                        log.warning(
                            "device went stale mid-reconfigure (%s); reopening", e)
                        self._close()
            if self._serial is None:
                # Reopen now (at the new baud) rather than leaving it to the
                # next operation, so a monitor connection right after this
                # call gets a live handle on the first try.
                try:
                    self._open()
                except FileNotFoundError:
                    pass
            log.info("baud set to %d", baud)

    @contextmanager
    def exclusive(self, require_device: bool = True):
        """Hand the raw device path to a subprocess, port fully released.

        A UF2 flash passes ``require_device=False``: a board already sitting
        in its bootloader has no serial port at all, only a drive.
        """
        with self._lock:
            path = self.device_path()
            if path is None and require_device:
                # A USB-Serial-JTAG board drops off the bus for about a
                # second on every chip reset -- every few seconds, if its
                # flash is blank and the ROM watchdog keeps firing. A flash
                # takes far longer than this wait, so always give the device
                # the chance to come back before calling it absent.
                path = self._wait_for_device(reenumerate_wait())
                if path is None:
                    raise FileNotFoundError(
                        "no recognised serial device attached")
            self._blocked = True
            session, self._session = self._session, None
            if session is not None:
                session.stop()
            self._close()
            try:
                yield path
            finally:
                self._blocked = False

    def accepting_data_clients(self) -> bool:
        return not self._blocked

    def register_session(self, session: "Redirector | None") -> None:
        self._session = session

    def live_check(self) -> tuple[bool, str]:
        """Does the tracked device actually answer right now?

        This is the check ``doctor``/``status`` were missing: both only
        ever asked "is a recognised VID:PID present at this path", which
        stays true across a device swap because the OS node name is keyed
        to the USB location, not to the device behind it. Only an actual
        open (or a touch of an already-open handle) can tell a live device
        from a dead fd wearing the same path.

        Deliberately read-only: it reports a stale handle without clearing
        it, so ``doctor``/``status`` stay side-effect-free. The actual
        recovery happens lazily in ``_open()`` the next time a real
        operation runs.
        """
        with self._lock:
            path = self.device_path()
            if path is None:
                return False, "no recognised serial device attached"
            if self._blocked:
                # A flash/backup/chip call owns the fd right now; opening a
                # second handle to probe would race it.
                return True, f"{path} (skipped: exclusive operation in progress)"
            if (self._serial is not None and self._serial.is_open
                    and self._serial.port == path):
                if self._handle_is_live():
                    return True, path
                return False, (
                    f"{path}: stale handle (errno 6, 'Device not "
                    f"configured') -- the device behind this path changed "
                    f"since it was opened"
                )
            try:
                probe = serial.serial_for_url(path, do_not_open=True)
                probe.timeout = 0.2
                probe.open()
                probe.close()
                return True, path
            except (OSError, serial.SerialException) as e:
                return False, f"{path}: cannot open ({e})"

    # -- reset budget -------------------------------------------------------

    def cooldown_remaining(self) -> float:
        if self.last_reset is None:
            return 0.0
        return max(0.0, reset_cooldown() - (time.monotonic() - self.last_reset))

    def spend_reset(self, force: bool = False) -> float:
        """Consume one reset from the budget, or report the wait.

        Returns 0.0 when the caller may proceed, otherwise the seconds
        remaining. Deliberately a check-and-commit so a retry loop cannot
        drain the hardware: on this rig a reset costs a cellular re-attach.
        """
        with self._lock:
            remaining = self.cooldown_remaining()
            if remaining > 0 and not force:
                return remaining
            self.resets += 1
            self.last_reset = time.monotonic()
            return 0.0

    # -- operations ---------------------------------------------------------

    def _run_with_reopen_retry(self, fn) -> None:
        """Run ``fn(ser)`` against the port; on a stale-handle error, drop
        the cached handle and retry exactly once against a freshly opened
        one.

        ``_open()`` already screens for staleness on entry, so this mostly
        covers the race where the device goes away *between* that check and
        the ioctl pulse train itself. If the retry also hits the same
        error, the port is not just stale -- something is still wrong after
        a reopen -- so that's surfaced with a concrete next step rather than
        a bare errno.
        """
        with self.port() as ser:
            try:
                fn(ser)
                return
            except (OSError, serial.SerialException) as e:
                if not _is_stale_device_error(e):
                    raise
                log.warning("stale handle mid-operation (%s); reopening and "
                            "retrying once", e)
                self._close()
        try:
            with self.port() as ser:
                fn(ser)
        except (OSError, serial.SerialException) as e:
            if not _is_stale_device_error(e):
                raise
            raise RuntimeError(
                f"{e} -- reopening the port did not clear it; try: "
                f"orch serial restart (on the macOS host)"
            ) from e

    def enter_download_mode(self) -> str:
        """Put the owned board in its bootloader; returns the state reached.

        A native-USB board has no EN/IO0 wiring for the ESP pulse train to
        drive -- it would be a silent no-op reported as success -- so it gets
        the 1200-baud touch, and its "download mode" is a UF2 drive.
        """
        if is_native_usb(self.device_path()):
            with self.exclusive() as path:
                touch_1200(path)
            volume = uf2.wait_for_volume(None)
            if volume is None:
                raise RuntimeError(
                    "1200-baud touch sent but no UF2 drive mounted; the "
                    "running firmware does not honour it (bare Pico SDK "
                    "builds don't). Hold BOOT while plugging in instead.")
            log.info("UF2 bootloader entered (%s)", volume["name"])
            return f"uf2 bootloader ({volume['name']})"
        if self.usb_jtag:
            # The UART-bridge pulse train is just a chip reset on this
            # peripheral, and the chip boots the application. Espressif's
            # USB-JTAG sequence is the one that lands in the ROM loader.
            self._usb_jtag_reset(usb_jtag_bootloader_reset)
            log.info("download mode entered via USB-Serial-JTAG")
            return "download"
        self._run_with_reopen_retry(unix_tight_bootloader_reset)
        log.info("download mode entered (ROM loader waiting)")
        return "download"

    def hard_reset(self) -> None:
        if is_native_usb(self.device_path()):
            # Same trap as above: the pulse train would "succeed" and the
            # board would keep running untouched.
            raise ValueError(
                "native-USB boards have no reset line on the serial port; "
                "press RESET, or flash a UF2 (the board reboots after)")
        if self.usb_jtag:
            self._usb_jtag_reset(_usb_jtag_hard_reset)
        else:
            self._run_with_reopen_retry(esp_hard_reset)
        log.info("hard reset issued (application firmware running)")

    def _usb_jtag_reset(self, sequence) -> str | None:
        """Run a reset ``sequence(ser)`` on a USB-Serial-JTAG device, then
        wait for it to re-enumerate.

        Exclusive rather than on the shared handle: the reset can take the
        node away, so a live monitor session on it is finished either way,
        and the next open has to wait for the new node.
        """
        with self.exclusive() as path:
            ser = self._open_raw(path, self.baud, usb_jtag=True)
            try:
                sequence(ser)
            finally:
                try:
                    ser.close()
                except Exception:
                    pass
            return self._wait_reenumerated(path)

    def flash_uf2(self, image: Path, info: dict, volume_name: str | None,
                  force: bool) -> tuple[int, dict]:
        """Copy a UF2 image onto the board's bootloader drive.

        If no drive is mounted, a running native-USB board is touched into
        its bootloader first -- the only part of this that costs a reset,
        since a board already in the bootloader is running nothing.
        """
        with self.exclusive(require_device=False):
            touched = None
            volume = uf2.pick_volume(uf2.find_volumes(), volume_name)
            if volume is None:
                touched = native_usb_device()
                if touched is None:
                    return 503, {
                        "error": "no UF2 bootloader drive mounted and no "
                                 "native-USB board attached to reboot into one",
                        "hint": "hold the button labelled BOOT (BOOTSEL) "
                                "while plugging the board in -- not RESET",
                    }
                wait = self.spend_reset(force)
                if wait:
                    return 429, {
                        "error": "reset cooldown active",
                        "retry_after_s": round(wait, 1),
                        "hint": "rebooting into the bootloader is a reset; "
                                "pass force=true to override",
                    }
                touch_1200(touched)
                volume = uf2.wait_for_volume(volume_name)
                if volume is None:
                    return 504, {
                        "error": f"1200-baud touch sent to {touched} but no "
                                 f"UF2 drive mounted",
                        "hint": "the running firmware does not honour the "
                                "touch; hold BOOT while plugging in instead",
                    }

            mismatch = uf2.check_compatible(info, volume)
            if mismatch:
                return 400, {"error": mismatch, "volume": volume}

            log.info("uf2: %s -> %s", image, volume["volume"])
            result = uf2.copy_to_volume(image, volume)

        result.update({
            "image": str(image),
            "volume": volume["name"],
            "board_id": volume.get("board_id"),
            "families": [uf2.family_name(f) for f in info["families"]],
            "touched": touched,
        })
        if not result["ok"]:
            log.error("uf2 flash failed: %s", result["error"])
            return 500, result
        if result.get("write_error"):
            log.info("uf2: write ended with %s (normal: the drive "
                     "unmounts under the final flush)", result["write_error"])
        # Report the serial port the new firmware brings up, if it brings
        # one up -- that is what a caller's next step (monitor) needs.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result["serial"] = native_usb_device()
            if result["serial"]:
                break
            time.sleep(0.5)
        return 200, result

    def run_esptool(self, args: list[str], baud: int, bootloader: bool,
                    after: str = "hard-reset") -> dict:
        """Run one esptool command against the device.

        For a UART bridge, ``--before no-reset``: bootloader entry is
        performed here, by the atomic path, because esptool's own strategy
        would retry a sequential reset on every connect attempt.

        For USB-Serial-JTAG (303a:1001) the opposite: ``--before
        default-reset``. That pulse train is a plain chip reset there, which
        re-enumerates USB and leaves esptool opening a dead node (errno 6).
        esptool picks USBJTAGSerialReset for this PID and reopens the port
        if it drops mid-reset, so it is the one that should do the reset. If
        the port still disappears under it (a blank-flash board's ROM
        watchdog can fire between our check and esptool's open), it is run
        once more after the device re-enumerates.
        """
        with self.exclusive() as path:
            usb_jtag = self.usb_jtag
            before = "default-reset" if (bootloader and usb_jtag) else "no-reset"
            if bootloader and not usb_jtag:
                ser = serial.serial_for_url(path, do_not_open=True)
                ser.baudrate = baud
                ser.timeout = 0.5
                ser.dtr = False
                ser.rts = False
                try:
                    ser.open()
                    unix_tight_bootloader_reset(ser)
                except (OSError, serial.SerialException) as e:
                    # This open is already against the raw path, not a
                    # cached handle -- staleness here means the host-side
                    # driver for the tty is wedged, not just our own fd.
                    if _is_stale_device_error(e):
                        raise RuntimeError(
                            f"{e} -- fresh open of {path} still fails; try: "
                            f"orch serial restart (on the macOS host)"
                        ) from e
                    raise
                finally:
                    # ``close()`` on a handle whose ``open()`` itself failed
                    # is a no-op in pyserial, but don't bet the operation's
                    # own error on that.
                    try:
                        ser.close()
                    except Exception:
                        pass

            started = time.time()
            proc = _esptool(path, baud, before, after, args)
            retried = False
            if (usb_jtag and proc.returncode != 0
                    and _text_has_port_gone(proc.stdout, proc.stderr)):
                log.warning("esptool lost the USB-Serial-JTAG port; waiting "
                            "for it to re-enumerate and running once more")
                again = self._wait_for_device(reenumerate_wait())
                if again is not None:
                    path, retried = again, True
                    proc = _esptool(path, baud, before, after, args)
            if usb_jtag and after != "no-reset":
                # esptool's hard reset re-enumerates the device; hand it back
                # only once it is there again, so the caller's next step (a
                # monitor) opens the new node, not the dying one.
                self._wait_reenumerated(path)
            elapsed = time.time() - started

        result = {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "elapsed_s": round(elapsed, 1),
            # Tails only: a 4MB write produces thousands of progress lines and
            # the caller wants the verdict, not the transcript. Full output is
            # in the service log.
            "stdout": proc.stdout[-4000:],
            "stderr": proc.stderr[-2000:],
            "before": before,
        }
        if retried:
            result["retried_after_reenumeration"] = True
        if proc.returncode != 0 and usb_jtag:
            log.error("esptool failed (%s): %s", proc.returncode, proc.stderr[-500:])
            if _text_has_port_gone(proc.stdout, proc.stderr):
                result["hint"] = (
                    "the USB-Serial-JTAG port kept disappearing under esptool "
                    "(the chip resets and re-enumerates USB). A board with "
                    "blank flash resets itself every few seconds; hold BOOT "
                    "while pressing RESET so it stays in the ROM loader, then "
                    "flash again")
        elif proc.returncode != 0:
            log.error("esptool failed (%s): %s", proc.returncode, proc.stderr[-500:])
            # esptool runs as its own subprocess against the raw path, so
            # unlike monitor/reset there is no cached handle of ours to be
            # stale here -- but the underlying tty can still be wedged
            # (e.g. the host-side driver itself needs a kick after a swap),
            # and esptool's own error text is the only place that shows.
            if _text_has_stale_device_error(proc.stdout, proc.stderr):
                result["hint"] = (
                    "esptool could not configure the port (errno 6, "
                    "'Device not configured') -- the signature of a device "
                    "swapped behind the same OS path. If this recurs, try: "
                    "orch serial restart (on the macOS host)"
                )
        return result


def _usb_jtag_hard_reset(ser: serial.Serial) -> None:
    """Restart the application over USB-Serial-JTAG.

    The idle state on our handles keeps DTR asserted (see
    ``DeviceOwner._new_serial``), and with DTR asserted an RTS pulse is not a
    reset on this peripheral. Drop DTR first, then pulse RTS with esptool's
    USB timings (``HardReset(uses_usb=True)``); releasing RTS with DTR low
    boots the application, not the ROM loader.
    """
    ser.dtr = False
    esp_hard_reset(ser, hold_delay=0.2, post_release_delay=0.2)


def _esptool(path: str, baud: int, before: str, after: str,
             args: list[str]) -> subprocess.CompletedProcess:
    cmd = [
        str(service_python()), "-m", "esptool",
        "--port", path,
        "--baud", str(baud),
        "--before", before,
        "--after", after,
        *args,
    ]
    log.info("esptool: %s", " ".join(cmd[3:]))
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=FLASH_TIMEOUT,
    )


# ── data plane ─────────────────────────────────────────────────────────────


class Redirector:
    """Bridges one TCP client to the tty, speaking RFC 2217.

    RFC 2217 is what makes an in-VM esptool possible at all: it tunnels baud
    changes, data-bit/parity/stop settings, buffer purges and modem status,
    none of which survive a plain TCP relay -- and none of which a Linux PTY
    can represent, which is why ``socat PTY`` can monitor but never flash.
    """

    def __init__(self, owner: DeviceOwner, serial_instance, sock):
        self.owner = owner
        self.serial = serial_instance
        self.socket = sock
        self._write_lock = threading.Lock()
        self.rfc2217 = serial.rfc2217.PortManager(
            self.serial, self, logger=logging.getLogger("rfc2217")
        )
        self.alive = False
        # Stale-read watchdog state (see ``_try_heal``): set once the first
        # byte lands, and once ``_try_heal`` has been attempted, so the
        # check fires at most once per session rather than fighting a truly
        # silent device in a reopen loop.
        self._started = time.monotonic()
        self._first_byte_at: float | None = None
        self._heal_attempted = False

    def run(self) -> None:
        self.alive = True
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._poll_modem, daemon=True).start()
        self._writer()

    def stop(self) -> None:
        self.alive = False
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass

    def _poll_modem(self) -> None:
        while self.alive:
            time.sleep(1)
            try:
                self.rfc2217.check_modem_lines()
            except Exception:
                break

    def _reader(self) -> None:
        while self.alive:
            try:
                data = self.serial.read(1)
                if not data:
                    if self._maybe_stale():
                        continue
                    break
                # Block for the first byte, then sweep up whatever else has
                # landed. PortManager.escape() yields a byte at a time, so
                # chunking here is what keeps bulk transfers moving.
                if self._first_byte_at is None:
                    self._first_byte_at = time.monotonic()
                extra = self.serial.in_waiting
                if extra:
                    data += self.serial.read(extra)
                # Doubling IAC (0xFF) is the whole of escape(); bytes.replace
                # is the same transformation at C speed, and 0xFF is dense in
                # flash images.
                self._send(data.replace(b"\xff", b"\xff\xff"))
            except Exception:
                break
        self.alive = False

    def _maybe_stale(self) -> bool:
        """Called on every empty read; decides whether this is ordinary
        silence or grounds for ``_try_heal``.

        Only fires once, and only in the opening window: a device that has
        already said something is trusted for the rest of the session no
        matter how long it later goes quiet (waiting on a sentinel line can
        legitimately take minutes). Returns True to keep the read loop
        going, False if healing was attempted and failed -- at which point
        the session is no better off staying up against a handle that is
        now confirmed bad.
        """
        if (self._first_byte_at is not None or self._heal_attempted
                or time.monotonic() - self._started < stale_read_grace()):
            return True
        self._heal_attempted = True
        return self._try_heal()

    def _try_heal(self) -> bool:
        """One-shot recovery for a handle that looks open but has relayed
        nothing: drop it and ask the owner for a fresh one, on the same TCP
        connection, instead of leaving the client to sit against silence
        until its own timeout. If the device really is quiet, this costs an
        extra close/open and nothing else -- a fresh handle is just as quiet
        as the old one. If the handle was the problem, real bytes start
        flowing. If reopening itself fails, that is surfaced as a session
        teardown (a dropped connection) rather than more silence, so a
        caller can tell "I tried and it broke" apart from "nothing came
        back yet".
        """
        path = self.owner.device_path()
        log.warning(
            "no bytes from %s within %.0fs of connecting; handle looked "
            "open but may be stale after a reset -- reopening",
            path, stale_read_grace(),
        )
        try:
            fresh = self.owner.reopen_for_session()
        except (OSError, serial.SerialException, FileNotFoundError) as e:
            log.error("reopen during stale-read heal failed: %s", e)
            return False
        self.serial = fresh
        self.rfc2217 = serial.rfc2217.PortManager(
            self.serial, self, logger=logging.getLogger("rfc2217")
        )
        return True

    def _send(self, data: bytes) -> None:
        with self._write_lock:
            self.socket.sendall(data)

    # PortManager calls back into ``write`` for its own subnegotiations.
    write = _send

    def _writer(self) -> None:
        while self.alive:
            try:
                chunk = self.socket.recv(4096)
                if not chunk:
                    break
                payload = b"".join(self.rfc2217.filter(chunk))
                if payload:
                    self.serial.write(payload)
            except Exception:
                break
        self.alive = False


def serve_data(owner: DeviceOwner, host: str, port: int) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(1)
    log.info("data:    rfc2217://%s:%d", host, port)
    while True:
        conn, addr = srv.accept()
        # The flashing protocol is tight request/response; coalescing hurts.
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if not owner.accepting_data_clients():
            log.info("refusing %s: device busy", addr)
            try:
                conn.sendall(b"device busy\r\n")
                conn.close()
            except Exception:
                pass
            continue
        log.info("client connected: %s", addr)
        session = None
        try:
            with owner.port() as ser:
                session = Redirector(owner, ser, conn)
                owner.register_session(session)
            session.run()
        except Exception as e:
            log.error("session error: %s", e)
        finally:
            owner.register_session(None)
            try:
                conn.close()
            except Exception:
                pass
            log.info("client disconnected: %s", addr)


# ── control plane ──────────────────────────────────────────────────────────


def _validate_image(raw: str) -> Path:
    """Resolve a firmware path, refusing anything outside the shared roots."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError(f"image path must be absolute: {raw}")
    resolved = path.resolve()
    roots = shared_roots()
    if not any(resolved.is_relative_to(r.resolve()) for r in roots):
        raise ValueError(
            f"{resolved} is outside the shared roots "
            f"({', '.join(str(r) for r in roots)}); the host and the VM would "
            f"not agree on what that path means"
        )
    if not resolved.is_file():
        raise ValueError(f"no such file: {resolved}")
    return resolved


def _volume_names() -> list[str] | str:
    """For status: a missing privacy grant must not take status down too."""
    try:
        return [v["name"] for v in uf2.find_volumes()]
    except PermissionError as e:
        return f"unreadable: {e}"


def make_control_handler(owner: DeviceOwner):
    class Control(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "orch-serialsvc"

        def _reply(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, indent=2).encode() + b"\n"
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError as e:
                raise ValueError(f"invalid JSON body: {e}")

        def _budget(self, body: dict) -> float:
            return owner.spend_reset(force=bool(body.get("force")))

        # -- routes ---------------------------------------------------------

        def _status(self) -> dict:
            info = owner.device_info()
            path = info["device"] if info else None
            # A path existing is not the same question as the port actually
            # opening -- that's exactly the check that let a device swap
            # hide behind a permanently-green doctor/status. live_check()
            # answers the real question with a trivial open/close (or a
            # touch of the handle already open), without disturbing an
            # in-progress flash/backup/chip.
            live_ok, live_detail = owner.live_check()
            _, data_port, control_port = bind()
            return {
                "ok": True,
                "unit": unit(),
                "data_port": data_port,
                "control_port": control_port,
                # What this unit is pinned to (as configured, "" = unpinned:
                # first recognised device not pinned by another unit), and the
                # serial number of the device it actually resolved.
                "serial_pin": os.environ.get("ORCH_SERIAL_SERIAL", "").strip(),
                "serial_number": (info or {}).get("serial_number"),
                "device": path,
                "attached": path is not None,
                "port_live": live_ok,
                "port_detail": live_detail,
                "baud": owner.baud,
                "resets": owner.resets,
                "reset_cooldown_s": reset_cooldown(),
                "cooldown_remaining_s": round(owner.cooldown_remaining(), 1),
                "data_client_accepted": owner.accepting_data_clients(),
                "last_flash": owner.last_flash,
                "uf2_volumes": _volume_names(),
                "log": str(log_file()),
            }

        def _flash(self, body: dict) -> tuple[int, dict]:
            images = body.get("images")
            if not images:
                if not body.get("image"):
                    return 400, {"error": "need 'images': [{addr, path}] or 'image'"}
                images = [{"addr": body.get("addr", "0x10000"),
                           "path": body["image"]}]
            if any(str(e.get("path", "")).lower().endswith(".uf2") for e in images):
                # esptool would write the UF2 container bytes verbatim to
                # flash -- a bricked app partition, not an error.
                return 400, {"error": "UF2 images go to POST /uf2, not esptool"}
            args: list[str] = []
            if body.get("erase"):
                args.append("--erase-all")
            for entry in images:
                try:
                    resolved = _validate_image(entry["path"])
                except (KeyError, ValueError) as e:
                    return 400, {"error": str(e)}
                args.extend([str(entry.get("addr", "0x10000")), str(resolved)])

            wait = self._budget(body)
            if wait:
                return 429, {
                    "error": "reset cooldown active",
                    "retry_after_s": round(wait, 1),
                    "hint": "each flash resets the board; pass force=true to override",
                }

            result = owner.run_esptool(
                ["write-flash", *args],
                baud=int(body.get("baud", 230400)),
                bootloader=True,
                after=body.get("after", "hard-reset"),
            )
            owner.last_flash = {
                "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "images": [{"addr": e.get("addr", "0x10000"), "path": e["path"]}
                           for e in images],
                "ok": result["ok"],
                "elapsed_s": result["elapsed_s"],
            }
            return (200 if result["ok"] else 500), result

        def _backup(self, body: dict) -> tuple[int, dict]:
            dest = body.get("path")
            if not dest:
                return 400, {"error": "need 'path' to write the image to"}
            dest_path = Path(dest).expanduser()
            try:
                roots = shared_roots()
                if not any(dest_path.resolve().parent.is_relative_to(r.resolve())
                           for r in roots):
                    return 400, {"error": f"{dest_path} is outside the shared roots"}
            except OSError as e:
                return 400, {"error": str(e)}
            dest_path.parent.mkdir(parents=True, exist_ok=True)

            wait = self._budget(body)
            if wait:
                return 429, {"error": "reset cooldown active",
                             "retry_after_s": round(wait, 1)}
            result = owner.run_esptool(
                ["read-flash", str(body.get("addr", "0x0")),
                 str(body.get("size", "0x400000")), str(dest_path)],
                baud=int(body.get("baud", 230400)),
                bootloader=True,
                after=body.get("after", "hard-reset"),
            )
            result["path"] = str(dest_path)
            return (200 if result["ok"] else 500), result

        def _uf2(self, body: dict) -> tuple[int, dict]:
            if not body.get("image"):
                return 400, {"error": "need 'image': an absolute path to a .uf2"}
            try:
                image = _validate_image(body["image"])
                info = uf2.parse_image(image)
            except (ValueError, OSError) as e:
                return 400, {"error": str(e)}
            code, result = owner.flash_uf2(
                image, info, body.get("volume"), bool(body.get("force")))
            if code in (200, 500):
                owner.last_flash = {
                    "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "images": [{"uf2": result.get("volume"), "path": str(image)}],
                    "ok": result["ok"],
                    "elapsed_s": result["elapsed_s"],
                }
            return code, result

        def _chip(self, body: dict) -> tuple[int, dict]:
            wait = self._budget(body)
            if wait:
                return 429, {"error": "reset cooldown active",
                             "retry_after_s": round(wait, 1)}
            result = owner.run_esptool(
                ["flash-id"], baud=int(body.get("baud", 115200)),
                bootloader=True, after=body.get("after", "hard-reset"),
            )
            return (200 if result["ok"] else 500), result

        def _dispatch(self) -> None:
            route = self.path.split("?")[0].rstrip("/") or "/"
            try:
                body = self._body() if self.command == "POST" else {}
            except ValueError as e:
                return self._reply(400, {"error": str(e)})

            try:
                if route in ("/", "/status", "/healthz"):
                    return self._reply(200, self._status())
                if route == "/devices":
                    owned = owner.device_path()
                    pinned = {normalise_serial(v): u
                              for u, v in claims().items()}
                    devices = list_devices()
                    for dev in devices:
                        dev["owned"] = dev["device"] == owned
                        dev["pinned_by_unit"] = pinned.get(
                            normalise_serial(dev.get("serial_number")))
                    return self._reply(200, {
                        "ok": True,
                        "unit": unit(),
                        "devices": devices,
                        # A board in its UF2 bootloader has no serial port;
                        # this is the only place it shows up.
                        "uf2_volumes": uf2.find_volumes(),
                    })
                if route == "/data-url":
                    from . import data_url
                    return self._reply(200, {"ok": True, "url": data_url()})

                if route == "/baud":
                    # A client that cannot negotiate RFC 2217 (the stdlib
                    # monitor) still needs to choose a rate, and changing baud
                    # costs nothing -- no reset, no budget.
                    try:
                        want = int(body.get("baud", owner.baud))
                    except (TypeError, ValueError):
                        return self._reply(400, {"error": "baud must be an integer"})
                    owner.set_baud(want)
                    return self._reply(200, {"ok": True, "baud": owner.baud})

                if route == "/download-mode":
                    wait = self._budget(body)
                    if wait:
                        return self._reply(429, {
                            "error": "reset cooldown active",
                            "retry_after_s": round(wait, 1),
                        })
                    state = owner.enter_download_mode()
                    return self._reply(200, {"ok": True, "state": state})

                if route == "/hard-reset":
                    if is_native_usb(owner.device_path()):
                        # Refused before the budget: there is no reset to
                        # spend it on.
                        return self._reply(400, {
                            "error": "native-USB boards have no reset line on "
                                     "the serial port; press RESET, or flash "
                                     "a UF2 (the board reboots after)",
                        })
                    wait = self._budget(body)
                    if wait:
                        return self._reply(429, {
                            "error": "reset cooldown active",
                            "retry_after_s": round(wait, 1),
                        })
                    owner.hard_reset()
                    return self._reply(200, {"ok": True, "state": "running"})

                if route == "/flash":
                    return self._reply(*self._flash(body))
                if route == "/backup":
                    return self._reply(*self._backup(body))
                if route == "/chip":
                    return self._reply(*self._chip(body))
                if route == "/uf2":
                    return self._reply(*self._uf2(body))

            except FileNotFoundError as e:
                return self._reply(503, {"error": str(e)})
            except PermissionError as e:
                # Reading /Volumes from a launchd agent needs macOS's
                # Removable Volumes grant; without it this is all you get.
                return self._reply(403, {
                    "error": str(e),
                    "hint": "on the macOS host, allow the serialsvc python "
                            f"({service_python()}) under System Settings > "
                            "Privacy & Security > Files and Folders > "
                            "Removable Volumes, then: orch serial restart",
                })
            except subprocess.TimeoutExpired:
                return self._reply(504, {"error": "esptool timed out"})
            except Exception as e:
                log.exception("control error")
                return self._reply(500, {"error": repr(e)})

            self._reply(404, {
                "error": "unknown route",
                "routes": ["/status", "/devices", "/data-url", "/download-mode",
                           "/hard-reset", "/flash", "/backup", "/chip", "/uf2"],
            })

        do_GET = _dispatch
        do_POST = _dispatch

        def log_message(self, fmt, *a):  # noqa: A003 - BaseHTTPRequestHandler API
            log.info("control %s", fmt % a)

    return Control


# ── entry point ────────────────────────────────────────────────────────────


def _record_claim() -> None:
    """Publish (or withdraw) this unit's pin so an unpinned unit skips the
    board. A file rather than config each unit must repeat: installing unit 2
    then needs nothing changed on unit 1."""
    me = unit()
    raw = os.environ.get("ORCH_SERIAL_SERIAL", "").strip()
    if not raw:
        remove_claim(me)
        return
    write_claim(me, raw)
    pin = normalise_serial(raw)
    for other, value in claims().items():
        if other != me and normalise_serial(value) == pin:
            log.warning("unit %d is also pinned to serial %s -- two units "
                        "must not own one board", other, raw)
    log.info("pinned:  serial number %s", raw)


def run() -> int:
    state_dir().mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log.info("unit:    %d", unit())
    _record_claim()
    host, data_port, control_port = bind()
    baud = DEFAULT_BAUD
    raw = os.environ.get("ORCH_SERIAL_BAUD", "").strip()
    if raw:
        try:
            baud = int(raw)
        except ValueError:
            pass

    owner = DeviceOwner(baud=baud)
    path = owner.device_path()
    if path is None:
        # Not fatal: the device may be unplugged now and attached later, and
        # launchd KeepAlive restarting in a tight loop would be worse.
        log.warning("no recognised serial device attached yet; control plane up")
    else:
        log.info("device:  %s", path)

    control = ThreadingHTTPServer((host, control_port), make_control_handler(owner))
    threading.Thread(target=control.serve_forever, daemon=True).start()
    log.info("control: http://%s:%d", host, control_port)

    serve_data(owner, host, data_port)
    return 0
