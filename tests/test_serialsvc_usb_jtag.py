"""USB-Serial-JTAG (303a:1001) handling in the serialsvc daemon.

No board here, so the peripheral is modelled: a fake port records every
(DTR, RTS) line state it passes through, and the chip "resets" whenever a
state has RTS asserted with DTR not -- which is how esptool's and
esp_pylib's own USB-JTAG sequences use it. The point of the model is checked
against those sequences first, so the other tests rest on Espressif's code
rather than on a guess.

Needs the service venv's packages (pyserial, esptool/esp_pylib); skipped
without them.
"""

import subprocess

import pytest

pytest.importorskip("serial")
pytest.importorskip("esp_pylib.serial_reset")

from orch.serialsvc import server

JTAG_PATH = "/dev/cu.usbmodem112401"
JTAG_DEV = {
    "device": JTAG_PATH, "vid": "303a", "pid": "1001",
    "adapter": "Espressif USB-Serial-JTAG", "native_usb": False,
    "serial_number": "x", "location": "1-1", "description": "USB JTAG/serial",
    "recognised": True,
}
CH340_PATH = "/dev/cu.usbserial-11240"
CH340_DEV = dict(JTAG_DEV, device=CH340_PATH, vid="1a86", pid="7523",
                 adapter="QinHeng CH340/CH341")


class FakeJtagPort:
    """A pyserial-shaped port in front of a modelled USB-Serial-JTAG chip.

    ``open()`` follows the real order: the OS asserts both lines, then
    pyserial applies the preset DTR, then RTS. ``open_errors`` makes the
    first N opens fail the way a re-enumerating node does on macOS.
    """

    def __init__(self, path, open_errors=0, os_asserts_on_open=True):
        self.port = path
        self.name = path
        self.baudrate = 115200
        self.timeout = None
        self._dtr = True
        self._rts = True
        self.is_open = False
        self.open_errors = open_errors
        self.os_asserts_on_open = os_asserts_on_open
        self.states = []
        self.resets = 0

    # pyserial API --------------------------------------------------------
    def _apply(self, dtr, rts):
        self._dtr, self._rts = dtr, rts
        if not self.is_open:
            return
        state = (dtr, rts)
        if self.states and self.states[-1] == state:
            return
        if state == (False, True) and (not self.states
                                       or self.states[-1] != state):
            self.resets += 1
        self.states.append(state)

    @property
    def dtr(self):
        return self._dtr

    @dtr.setter
    def dtr(self, v):
        self._apply(bool(v), self._rts)

    @property
    def rts(self):
        return self._rts

    @rts.setter
    def rts(self, v):
        self._apply(self._dtr, bool(v))

    def setDTR(self, v=True):
        self.dtr = v

    def setRTS(self, v=True):
        self.rts = v

    def isOpen(self):
        return self.is_open

    def open(self):
        if self.open_errors:
            self.open_errors -= 1
            raise server.serial.SerialException(
                6, "Could not configure port: (6, 'Device not configured')")
        preset = (self._dtr, self._rts)
        self.is_open = True
        kernel = (True, True) if self.os_asserts_on_open else (False, False)
        self.states.append(kernel)
        self._apply(preset[0], kernel[1])   # pyserial: DTR first
        self._apply(preset[0], preset[1])   # then RTS

    def close(self):
        self.is_open = False

    @property
    def in_waiting(self):
        return 0


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    monkeypatch.setattr(server, "_REENUM_GONE_WATCH", 0.0)


@pytest.fixture
def jtag(monkeypatch):
    """A 303a:1001 attached; every serial_for_url hands back a fresh fake,
    all recorded in ``ports``."""
    ports = []
    monkeypatch.setattr(server, "list_devices", lambda: [dict(JTAG_DEV)])
    monkeypatch.setattr(server.os.path, "exists", lambda p: True)

    def make(path, do_not_open=False):
        p = FakeJtagPort(path)
        ports.append(p)
        return p

    monkeypatch.setattr(server.serial, "serial_for_url", make)
    return ports


# ── the model, checked against Espressif's own sequences ──────────────────


def test_model_agrees_with_esp_pylib_usb_jtag_sequence(no_sleep):
    from esp_pylib.serial_reset import usb_jtag_bootloader_reset
    port = FakeJtagPort(JTAG_PATH, os_asserts_on_open=False)
    port.dtr = False
    port.rts = False
    port.open()
    usb_jtag_bootloader_reset(port, settle_delay=0)
    # Exactly one chip reset, entered from (1,1) -- DTR was asserted just
    # before, which is what selects the ROM loader -- and released to idle.
    assert port.resets == 1
    i = port.states.index((False, True))
    assert port.states[i - 1] == (True, True)
    assert port.states[-1] == (False, False)


def test_esptool_picks_its_usb_jtag_reset_for_303a_1001():
    """``--before default-reset`` on this PID means USBJTAGSerialReset --
    the reason the daemon hands the reset to esptool."""
    esptool_loader = pytest.importorskip("esptool.loader")
    from esptool.reset import USBJTAGSerialReset
    loader = object.__new__(esptool_loader.ESPLoader)
    loader._port = FakeJtagPort(JTAG_PATH)
    loader.cache = {"usb_vid": 0x303A, "usb_pid": 0x1001}
    loader.CHIP_NAME = "ESP32-S3"
    seq = loader._construct_reset_strategy_sequence("default-reset")
    assert [type(s) for s in seq] == [USBJTAGSerialReset]


def test_esptool_usb_jtag_reset_survives_a_dropped_port(no_sleep, monkeypatch):
    """esptool's reset strategy reopens a port that drops mid-reset."""
    from esptool.reset import USBJTAGSerialReset
    monkeypatch.setattr("esptool.reset.time.sleep", lambda s: None)
    monkeypatch.setattr("esp_pylib.serial_reset.time.sleep", lambda s: None)
    port = FakeJtagPort(JTAG_PATH, open_errors=1)
    USBJTAGSerialReset(port)()
    assert port.resets == 1


# ── item 3: opening the port must not reset the chip ──────────────────────


@pytest.mark.parametrize("os_asserts", [True, False])
def test_opening_usb_jtag_never_passes_through_reset(jtag, os_asserts,
                                                     monkeypatch):
    def make(path, do_not_open=False):
        p = FakeJtagPort(path, os_asserts_on_open=os_asserts)
        jtag.append(p)
        return p
    monkeypatch.setattr(server.serial, "serial_for_url", make)
    owner = server.DeviceOwner()
    owner._open()
    assert owner.usb_jtag
    assert jtag[-1].resets == 0, jtag[-1].states


def test_old_bridge_preset_did_reset_the_chip():
    """Regression witness: (dtr=False, rts=False) on open is the rst:0x15
    seen at every monitor start."""
    port = FakeJtagPort(JTAG_PATH)
    port.dtr = False
    port.rts = False
    port.open()
    assert port.resets == 1


def test_bridge_still_opens_with_both_lines_low(monkeypatch):
    made = []
    monkeypatch.setattr(server, "list_devices", lambda: [dict(CH340_DEV)])
    monkeypatch.setattr(server.serial, "serial_for_url",
                        lambda p, do_not_open=False: made.append(
                            FakeJtagPort(p)) or made[-1])
    owner = server.DeviceOwner()
    owner._open()
    assert not owner.usb_jtag
    assert (made[-1].dtr, made[-1].rts) == (False, False)


# ── item 2: wait for re-enumeration instead of failing ────────────────────


def test_open_rides_out_errno_6_while_re_enumerating(jtag, no_sleep,
                                                     monkeypatch):
    fails = {"n": 3}

    def make(path, do_not_open=False):
        p = FakeJtagPort(path, open_errors=1 if fails["n"] else 0)
        fails["n"] = max(0, fails["n"] - 1)
        jtag.append(p)
        return p
    monkeypatch.setattr(server.serial, "serial_for_url", make)
    owner = server.DeviceOwner()
    ser = owner._open()
    assert ser.is_open
    assert len(jtag) == 4


def test_bridge_open_errors_are_not_retried(monkeypatch, no_sleep):
    monkeypatch.setattr(server, "list_devices", lambda: [dict(CH340_DEV)])
    monkeypatch.setattr(server.serial, "serial_for_url",
                        lambda p, do_not_open=False: FakeJtagPort(
                            p, open_errors=1))
    with pytest.raises(server.serial.SerialException):
        server.DeviceOwner()._open()


def test_exclusive_waits_for_a_vanished_device(monkeypatch, no_sleep):
    present = iter([[], [], [dict(JTAG_DEV)]])
    last = {"v": []}

    def devices():
        last["v"] = next(present, last["v"])
        return last["v"]
    monkeypatch.setattr(server, "list_devices", devices)
    owner = server.DeviceOwner()
    with owner.exclusive() as path:
        assert path == JTAG_PATH
    assert owner.usb_jtag


def test_open_waits_when_the_last_device_seen_was_usb_jtag(monkeypatch,
                                                           no_sleep, jtag):
    owner = server.DeviceOwner()
    owner.device_path()
    assert owner.usb_jtag
    seq = iter([[], [], [dict(JTAG_DEV)]])
    monkeypatch.setattr(server, "list_devices",
                        lambda: next(seq, [dict(JTAG_DEV)]))
    assert owner._open().port == JTAG_PATH


# ── item 1: esptool does the reset ────────────────────────────────────────


def _completed(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def test_flash_usb_jtag_uses_esptool_default_reset(jtag, no_sleep,
                                                   monkeypatch):
    calls = []
    monkeypatch.setattr(server.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _completed())
    monkeypatch.setattr(server, "unix_tight_bootloader_reset",
                        lambda ser: pytest.fail("tight reset on USB-JTAG"))
    owner = server.DeviceOwner()
    result = owner.run_esptool(["write-flash", "0x0", "/x.bin"], 460800,
                               bootloader=True)
    assert result["ok"] and result["before"] == "default-reset"
    cmd = calls[0]
    assert cmd[cmd.index("--before") + 1] == "default-reset"
    # Nothing of ours touched the lines: no port was opened at all.
    assert not any(p.states for p in jtag)


def test_flash_bridge_keeps_tight_reset_and_no_reset(monkeypatch, no_sleep):
    calls, pulses = [], []
    monkeypatch.setattr(server, "list_devices", lambda: [dict(CH340_DEV)])
    monkeypatch.setattr(server.serial, "serial_for_url",
                        lambda p, do_not_open=False: FakeJtagPort(p))
    monkeypatch.setattr(server, "unix_tight_bootloader_reset", pulses.append)
    monkeypatch.setattr(server.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or _completed())
    server.DeviceOwner().run_esptool(["flash-id"], 115200, bootloader=True)
    assert len(pulses) == 1
    assert calls[0][calls[0].index("--before") + 1] == "no-reset"


def test_flash_usb_jtag_retries_once_when_the_port_vanishes(jtag, no_sleep,
                                                            monkeypatch):
    outs = iter([
        _completed(2, "Connecting....", "ERROR: A serial exception error "
                   "occurred: Could not configure port: (6, 'Device not "
                   "configured')"),
        _completed(0, "Hash of data verified."),
    ])
    calls = []
    monkeypatch.setattr(server.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or next(outs))
    result = server.DeviceOwner().run_esptool(["flash-id"], 115200,
                                              bootloader=True)
    assert result["ok"] and result["retried_after_reenumeration"]
    assert len(calls) == 2


def test_flash_usb_jtag_gives_up_after_one_retry(jtag, no_sleep,
                                                 monkeypatch):
    gone = _completed(2, "", "could not open port /dev/cu.usbmodem112401: "
                      "[Errno 2] No such file or directory")
    calls = []
    monkeypatch.setattr(server.subprocess, "run",
                        lambda cmd, **kw: calls.append(cmd) or gone)
    result = server.DeviceOwner().run_esptool(["flash-id"], 115200,
                                              bootloader=True)
    assert not result["ok"] and len(calls) == 2
    assert "hold BOOT" in result["hint"]


# ── reset routes on USB-JTAG ──────────────────────────────────────────────


def test_download_mode_uses_usb_jtag_sequence(jtag, no_sleep):
    owner = server.DeviceOwner()
    assert owner.enter_download_mode() == "download"
    port = jtag[0]
    assert port.resets == 1
    i = port.states.index((False, True))
    assert port.states[i - 1] == (True, True)     # ROM loader selected


def test_hard_reset_usb_jtag_resets_into_the_application(jtag, no_sleep):
    owner = server.DeviceOwner()
    owner.hard_reset()
    port = jtag[0]
    assert port.resets == 1
    i = port.states.index((False, True))
    assert port.states[i - 1] == (False, False)   # DTR low: app, not ROM
    assert port.states[-1] == (False, False)
