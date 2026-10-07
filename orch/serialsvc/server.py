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

from . import (
    DEFAULT_BAUD,
    KNOWN_ADAPTERS,
    LOG_FILE,
    STATE_DIR,
    bind,
    reset_cooldown,
    service_python,
    shared_roots,
)

log = logging.getLogger("serialsvc")

# esptool is given a generous ceiling: a 4MB read at 230400 runs several
# minutes, and killing it mid-erase is worse than waiting.
FLASH_TIMEOUT = 1800.0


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
        found.append({
            "device": p.device,
            "vid": f"{vid:04x}" if vid is not None else None,
            "pid": f"{pid:04x}" if pid is not None else None,
            "adapter": known,
            "serial_number": p.serial_number,
            "location": p.location,
            "description": p.description,
            "recognised": known is not None,
        })
    found.sort(key=lambda d: (not d["recognised"], d["device"]))
    return found


def resolve_device(preferred: str | None = None) -> str | None:
    """Pick the tty to own.

    Identity beats path: ORCH_SERIAL_DEVICE may name a literal node, but the
    default is the first recognised USB-serial bridge, because the macOS node
    name embeds the USB location ID and changes when the cable moves ports.
    """
    explicit = preferred or os.environ.get("ORCH_SERIAL_DEVICE", "").strip()
    if explicit:
        return explicit if os.path.exists(explicit) else None

    want = os.environ.get("ORCH_SERIAL_VIDPID", "").strip().lower()
    for dev in list_devices():
        if want:
            if f"{dev['vid']}:{dev['pid']}" == want:
                return dev["device"]
            continue
        if dev["recognised"]:
            return dev["device"]
    return None


# ── the one owner of the tty ───────────────────────────────────────────────


class DeviceOwner:
    def __init__(self, baud: int = DEFAULT_BAUD):
        self.baud = baud
        self._lock = threading.RLock()
        self._serial: serial.Serial | None = None
        self._session: "Redirector | None" = None
        self._blocked = False
        self.resets = 0
        self.last_reset: float | None = None
        self.last_flash: dict | None = None

    # -- open/close ---------------------------------------------------------

    def device_path(self) -> str | None:
        return resolve_device()

    def _open(self) -> serial.Serial:
        if self._serial is not None and self._serial.is_open:
            return self._serial
        path = self.device_path()
        if path is None:
            raise FileNotFoundError("no recognised serial device attached")
        ser = serial.serial_for_url(path, do_not_open=True)
        ser.baudrate = self.baud
        ser.timeout = 0.5
        # Deasserted on open so merely starting the daemon, or reconnecting
        # after a flash, does not pulse EN and restart the application.
        ser.dtr = False
        ser.rts = False
        ser.open()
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

    def set_baud(self, baud: int) -> None:
        """Retune the line rate. Costs no reset.

        Needed because an application may reconfigure UART0 after boot (ours
        drops from the 115200 IDF console to 9600), so the right monitor rate
        differs from the right flashing rate.
        """
        with self._lock:
            self.baud = baud
            if self._serial is not None and self._serial.is_open:
                self._serial.baudrate = baud
                # Whatever is already buffered was framed at the old rate and
                # would surface as a burst of mojibake in the monitor.
                self._serial.reset_input_buffer()
            log.info("baud set to %d", baud)

    @contextmanager
    def exclusive(self):
        """Hand the raw device path to a subprocess, port fully released."""
        with self._lock:
            path = self.device_path()
            if path is None:
                raise FileNotFoundError("no recognised serial device attached")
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

    def enter_download_mode(self) -> None:
        with self.port() as ser:
            unix_tight_bootloader_reset(ser)
        log.info("download mode entered (ROM loader waiting)")

    def hard_reset(self) -> None:
        with self.port() as ser:
            esp_hard_reset(ser)
        log.info("hard reset issued (application firmware running)")

    def run_esptool(self, args: list[str], baud: int, bootloader: bool,
                    after: str = "hard-reset") -> dict:
        """Run one esptool command against the device.

        ``--before no-reset`` always: bootloader entry is performed here, by
        the atomic path, because esptool's own strategy would retry a
        sequential reset on every connect attempt.
        """
        with self.exclusive() as path:
            if bootloader:
                ser = serial.serial_for_url(path, do_not_open=True)
                ser.baudrate = baud
                ser.timeout = 0.5
                ser.dtr = False
                ser.rts = False
                ser.open()
                try:
                    unix_tight_bootloader_reset(ser)
                finally:
                    ser.close()

            cmd = [
                str(service_python()), "-m", "esptool",
                "--port", path,
                "--baud", str(baud),
                "--before", "no-reset",
                "--after", after,
                *args,
            ]
            log.info("esptool: %s", " ".join(cmd[3:]))
            started = time.time()
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=FLASH_TIMEOUT,
            )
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
        }
        if proc.returncode != 0:
            log.error("esptool failed (%s): %s", proc.returncode, proc.stderr[-500:])
        return result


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
                    continue
                # Block for the first byte, then sweep up whatever else has
                # landed. PortManager.escape() yields a byte at a time, so
                # chunking here is what keeps bulk transfers moving.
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
            path = owner.device_path()
            return {
                "ok": True,
                "device": path,
                "attached": path is not None,
                "baud": owner.baud,
                "resets": owner.resets,
                "reset_cooldown_s": reset_cooldown(),
                "cooldown_remaining_s": round(owner.cooldown_remaining(), 1),
                "data_client_accepted": owner.accepting_data_clients(),
                "last_flash": owner.last_flash,
                "log": str(LOG_FILE),
            }

        def _flash(self, body: dict) -> tuple[int, dict]:
            images = body.get("images")
            if not images:
                if not body.get("image"):
                    return 400, {"error": "need 'images': [{addr, path}] or 'image'"}
                images = [{"addr": body.get("addr", "0x10000"),
                           "path": body["image"]}]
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
                    return self._reply(200, {"ok": True, "devices": list_devices()})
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
                    owner.enter_download_mode()
                    return self._reply(200, {"ok": True, "state": "download"})

                if route == "/hard-reset":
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

            except FileNotFoundError as e:
                return self._reply(503, {"error": str(e)})
            except subprocess.TimeoutExpired:
                return self._reply(504, {"error": "esptool timed out"})
            except Exception as e:
                log.exception("control error")
                return self._reply(500, {"error": repr(e)})

            self._reply(404, {
                "error": "unknown route",
                "routes": ["/status", "/devices", "/data-url", "/download-mode",
                           "/hard-reset", "/flash", "/backup", "/chip"],
            })

        do_GET = _dispatch
        do_POST = _dispatch

        def log_message(self, fmt, *a):  # noqa: A003 - BaseHTTPRequestHandler API
            log.info("control %s", fmt % a)

    return Control


# ── entry point ────────────────────────────────────────────────────────────


def run() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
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
