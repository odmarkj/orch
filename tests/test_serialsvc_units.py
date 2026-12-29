"""Two boards at once: serial-number pinning and per-unit service layout.

The selector, layout and CLI tests are stdlib-only. The DeviceOwner tests
need the service venv's packages (pyserial, esp_pylib) and skip without them.
"""

import plistlib

import pytest

import orch.serialsvc as svc
from orch.serialsvc import __main__ as cli
from orch.serialsvc import manage

# The two bench boards, as macOS reports them (ESP32-S3 USB-Serial-JTAG,
# serial number = MAC).
SN_A = "90:70:69:26:71:20"
SN_B = "90:70:69:26:6C:70"


def jtag_dev(path, serial_number):
    return {
        "device": path, "vid": "303a", "pid": "1001",
        "adapter": "Espressif USB-Serial-JTAG", "native_usb": False,
        "serial_number": serial_number, "location": "1-1",
        "description": "USB JTAG/serial", "recognised": True,
    }


BOARD_A = jtag_dev("/dev/cu.usbmodem1101", SN_A)
BOARD_B = jtag_dev("/dev/cu.usbmodem1201", SN_B)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No unit/pin from the caller's shell, and claims in a temp dir rather
    than the real ~/.orch/serial."""
    for var in ("ORCH_SERIAL_UNIT", "ORCH_SERIAL_SERIAL", "ORCH_SERIAL_VIDPID",
                "ORCH_SERIAL_DEVICE", "ORCH_SERIAL_DATA_PORT",
                "ORCH_SERIAL_CONTROL_PORT", "ORCH_SERIAL_DATA_PORT_REMOTE",
                "ORCH_SERIAL_CONTROL_PORT_REMOTE", "ORCH_SERIAL_CONTROL_HOST"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(svc, "STATE_DIR", tmp_path / "serial")
    monkeypatch.setattr(svc, "LAUNCHD_PLIST",
                        tmp_path / "LaunchAgents" / "com.orch.serialsvc.plist")
    return tmp_path


# ── the selector ──────────────────────────────────────────────────────────


def test_unpinned_is_first_recognised_as_before():
    unrecognised = dict(BOARD_A, device="/dev/cu.Bluetooth", recognised=False)
    assert svc.select_device([unrecognised, BOARD_B, BOARD_A]) is BOARD_B


def test_vidpid_alone_unchanged():
    ch340 = dict(BOARD_A, device="/dev/cu.usbserial-1", vid="1a86", pid="7523")
    assert svc.select_device([ch340, BOARD_A], vidpid="303a:1001") is BOARD_A
    assert svc.select_device([BOARD_A], vidpid="1a86:7523") is None


@pytest.mark.parametrize("written", [
    SN_B, SN_B.lower(), SN_B.replace(":", ""), SN_B.replace(":", "-").lower(),
])
def test_pin_matches_case_and_separator_insensitively(written):
    pin = svc.normalise_serial(written)
    assert svc.select_device([BOARD_A, BOARD_B], serial=pin) is BOARD_B


def test_pinned_board_absent_never_falls_back_to_another():
    pin = svc.normalise_serial(SN_B)
    assert svc.select_device([BOARD_A], serial=pin) is None
    assert svc.select_device([], serial=pin) is None


def test_pin_and_vidpid_must_both_match():
    pin = svc.normalise_serial(SN_A)
    assert svc.select_device([BOARD_A], serial=pin, vidpid="303a:1001") is BOARD_A
    assert svc.select_device([BOARD_A], serial=pin, vidpid="1a86:7523") is None


def test_pin_matches_an_unrecognised_adapter_too():
    odd = dict(BOARD_A, vid="dead", pid="beef", adapter=None, recognised=False)
    assert svc.select_device([odd], serial=svc.normalise_serial(SN_A)) is odd


def test_unpinned_skips_boards_other_units_pinned():
    exclude = frozenset({svc.normalise_serial(SN_B)})
    assert svc.select_device([BOARD_B, BOARD_A], exclude=exclude) is BOARD_A
    assert svc.select_device([BOARD_B], exclude=exclude) is None


def test_device_with_no_serial_number_is_not_excluded():
    bare = dict(BOARD_A, serial_number=None)
    exclude = frozenset({svc.normalise_serial(SN_B)})
    assert svc.select_device([bare], exclude=exclude) is bare
    assert svc.select_device([bare], serial=svc.normalise_serial(SN_B)) is None


# ── unit layout ───────────────────────────────────────────────────────────


def test_unit_1_is_exactly_the_old_layout(isolated):
    assert svc.unit() == 1
    assert svc.bind() == ("127.0.0.1", 4700, 4701)
    assert svc.state_dir() == svc.STATE_DIR
    assert svc.log_file() == svc.STATE_DIR / "serialsvc.log"
    assert svc.launchd_label() == "com.orch.serialsvc"
    assert svc.launchd_plist() == svc.LAUNCHD_PLIST
    assert svc.data_url().endswith(":4700?ign_set_control")
    assert svc.control_url().endswith(":4701")


def test_unit_2_has_its_own_ports_state_and_agent(monkeypatch):
    monkeypatch.setenv("ORCH_SERIAL_UNIT", "2")
    assert svc.bind() == ("127.0.0.1", 4710, 4711)
    assert svc.state_dir() == svc.STATE_DIR.with_name("serial-2")
    assert svc.state_dir() != svc.state_dir(1)
    assert svc.log_file() != svc.log_file(1)
    assert svc.launchd_label() == "com.orch.serialsvc.2"
    assert svc.launchd_plist().name == "com.orch.serialsvc.2.plist"
    # One venv for every unit.
    assert svc.service_python() == svc.VENV_DIR / "bin" / "python"
    # Same DTR/RTS rule on the data plane as unit 1.
    assert svc.data_url().endswith(":4710?ign_set_control")
    assert svc.control_url().endswith(":4711")


def test_port_overrides_apply_to_the_current_unit_only(monkeypatch):
    monkeypatch.setenv("ORCH_SERIAL_DATA_PORT", "5000")
    monkeypatch.setenv("ORCH_SERIAL_CONTROL_PORT", "5001")
    assert svc.bind()[1:] == (5000, 5001)
    assert svc.bind(2)[1:] == (4710, 4711)


def test_cli_unit_flag_selects_the_unit(monkeypatch):
    assert cli._take_unit(["status"]) == ["status"]
    assert svc.unit() == 1
    rest = cli._take_unit(["flash", "--unit", "2", "app.bin", "--addr", "0x0"])
    assert rest == ["flash", "app.bin", "--addr", "0x0"]
    assert svc.unit() == 2
    assert cli._take_unit(["--unit=1", "monitor"]) == ["monitor"]
    assert svc.unit() == 1


@pytest.mark.parametrize("bad", [["--unit"], ["--unit", "two"], ["--unit=0"]])
def test_cli_rejects_a_bad_unit_rather_than_defaulting(bad):
    with pytest.raises(ValueError):
        cli._take_unit(bad)
    assert cli.main(["status"] + bad) == 2


# ── claims ────────────────────────────────────────────────────────────────


def test_claims_round_trip():
    svc.write_claim(2, SN_B)
    assert svc.claims() == {2: SN_B}
    assert svc.claimed_by_others(1) == {svc.normalise_serial(SN_B)}
    assert svc.claimed_by_others(2) == frozenset()
    svc.remove_claim(2)
    svc.remove_claim(2)  # idempotent
    assert svc.claims() == {}


# ── install ───────────────────────────────────────────────────────────────


def test_install_refuses_an_unpinned_second_unit(monkeypatch, capsys):
    monkeypatch.setattr(manage, "require_macos", lambda cmd: None)
    monkeypatch.setattr(manage, "provision_venv",
                        lambda upgrade=False: pytest.fail("provisioned"))
    monkeypatch.setenv("ORCH_SERIAL_UNIT", "2")
    assert manage.install([]) == 2
    assert "--serial" in capsys.readouterr().err


def test_install_keeps_an_existing_pin_unless_told(tmp_path, monkeypatch):
    plist = tmp_path / "x.plist"
    plist.write_bytes(plistlib.dumps(
        {"EnvironmentVariables": {"ORCH_SERIAL_SERIAL": SN_B}}))
    assert manage._resolve_serial_pin([], plist) == SN_B
    assert manage._resolve_serial_pin(["--serial", SN_A], plist) == SN_A
    assert manage._resolve_serial_pin([f"--serial={SN_A}"], plist) == SN_A
    assert manage._resolve_serial_pin(["--serial", "any"], plist) == ""
    monkeypatch.setenv("ORCH_SERIAL_SERIAL", SN_A)
    assert manage._resolve_serial_pin([], plist) == SN_A
    assert manage._resolve_serial_pin([], tmp_path / "missing.plist") == SN_A


def test_install_writes_a_pinned_unit_2_agent(monkeypatch, tmp_path):
    monkeypatch.setattr(manage, "require_macos", lambda cmd: None)
    monkeypatch.setattr(manage, "provision_venv", lambda upgrade=False: 0)
    monkeypatch.setattr(manage.subprocess, "run",
                        lambda *a, **k: type("R", (), {"returncode": 0,
                                                       "stderr": ""})())
    monkeypatch.setenv("ORCH_SERIAL_UNIT", "2")
    assert manage.install(["--serial", SN_B]) == 0
    written = plistlib.loads(svc.launchd_plist(2).read_bytes())
    assert written["Label"] == "com.orch.serialsvc.2"
    assert written["EnvironmentVariables"]["ORCH_SERIAL_UNIT"] == "2"
    assert written["EnvironmentVariables"]["ORCH_SERIAL_SERIAL"] == SN_B
    assert written["StandardOutPath"] == str(svc.log_file(2))
    assert not svc.LAUNCHD_PLIST.exists()  # unit 1's agent untouched


# ── the daemon's owner, two units side by side ────────────────────────────


@pytest.fixture
def server():
    pytest.importorskip("serial")
    pytest.importorskip("esp_pylib.serial_reset")
    from orch.serialsvc import server as srv
    return srv


def _resolve_as(monkeypatch, srv, unit_no, pin):
    """What a unit's process would resolve right now."""
    monkeypatch.setenv("ORCH_SERIAL_UNIT", str(unit_no))
    if pin:
        monkeypatch.setenv("ORCH_SERIAL_SERIAL", pin)
    else:
        monkeypatch.delenv("ORCH_SERIAL_SERIAL", raising=False)
    return srv.DeviceOwner().device_path()


@pytest.mark.parametrize("order", [[BOARD_A, BOARD_B], [BOARD_B, BOARD_A]])
@pytest.mark.parametrize("unit1_pin", [SN_A, None])
def test_two_units_never_resolve_the_same_device(server, monkeypatch, order,
                                                 unit1_pin):
    monkeypatch.setattr(server, "list_devices", lambda: [dict(d) for d in order])
    if unit1_pin:
        svc.write_claim(1, unit1_pin)
    svc.write_claim(2, SN_B.lower())  # unit 2's process has started

    one = _resolve_as(monkeypatch, server, 1, unit1_pin)
    two = _resolve_as(monkeypatch, server, 2, SN_B.lower())
    assert one == BOARD_A["device"]
    assert two == BOARD_B["device"]


def test_pinned_unit_follows_its_board_through_re_enumeration(server,
                                                              monkeypatch):
    """After a flash/reset the board comes back at a new node, possibly
    after the other board in enumeration order: still found by serial."""
    attached = [dict(BOARD_A), dict(BOARD_B)]
    monkeypatch.setattr(server, "list_devices", lambda: list(attached))
    monkeypatch.setenv("ORCH_SERIAL_UNIT", "2")
    monkeypatch.setenv("ORCH_SERIAL_SERIAL", SN_B)
    owner = server.DeviceOwner()
    assert owner.device_path() == BOARD_B["device"]
    assert owner.usb_jtag

    attached[:] = [dict(BOARD_A)]                      # mid-reset: gone
    assert owner.device_path() is None                 # not board A
    attached[:] = [dict(BOARD_B, device="/dev/cu.usbmodem1401"),
                   dict(BOARD_A)]
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    assert owner._wait_for_device(1.0) == "/dev/cu.usbmodem1401"


def test_native_usb_touch_stays_on_the_units_own_board(server, monkeypatch):
    rp_a = dict(BOARD_A, vid="239a", pid="80f4", native_usb=True,
                device="/dev/cu.usbmodem101", serial_number="AAA")
    rp_b = dict(rp_a, device="/dev/cu.usbmodem102", serial_number="BBB")
    monkeypatch.setattr(server, "list_devices", lambda: [rp_a, rp_b])
    monkeypatch.setenv("ORCH_SERIAL_SERIAL", "bbb")
    assert server.native_usb_device() == rp_b["device"]
    monkeypatch.delenv("ORCH_SERIAL_SERIAL")
    assert server.native_usb_device() == rp_a["device"]
    svc.write_claim(2, "AAA")
    assert server.native_usb_device() == rp_b["device"]


def test_server_records_and_withdraws_its_claim(server, monkeypatch):
    monkeypatch.setenv("ORCH_SERIAL_UNIT", "2")
    monkeypatch.setenv("ORCH_SERIAL_SERIAL", SN_B)
    server._record_claim()
    assert svc.claims() == {2: SN_B}
    monkeypatch.delenv("ORCH_SERIAL_SERIAL")
    server._record_claim()
    assert svc.claims() == {}
