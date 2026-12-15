"""VM-side client for serialsvc. Stdlib only.

These verbs are the whole interface a Claude session in the VM needs: it
never touches the tty, never performs a reset sequence, and never needs
anything installed on the host beyond the service itself. ``monitor`` is the
one verb that wants pyserial (for the RFC 2217 data plane) and degrades to
printing the URL when it is absent.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

from . import control_url, data_url


def _call(route: str, payload: dict | None = None, timeout: float = 1900.0) -> tuple[int, dict]:
    url = f"{control_url()}{route}"
    data = json.dumps(payload or {}).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except json.JSONDecodeError:
            return e.code, {"error": e.reason}
    except (urllib.error.URLError, OSError) as e:
        return 0, {
            "error": f"cannot reach serialsvc at {control_url()}: {e}",
            "hint": "on the macOS host run: orch serial install",
        }


# The signature of a device swapped behind the same OS path: the macOS node
# name is keyed to the USB location, not the device, so doctor/devices stay
# green while every real open fails with this errno. Checked against
# whatever text the server handed back (error/hint/stdout/stderr) so the
# guidance shows up regardless of which verb or code path produced it.
_STALE_DEVICE_MARKERS = ("Device not configured", "Errno 6", "OSError(6")


def _looks_like_stale_device(body: dict) -> bool:
    text = " ".join(str(body.get(k, "")) for k in
                     ("error", "hint", "stdout", "stderr"))
    return any(marker in text for marker in _STALE_DEVICE_MARKERS)


def _stale_device_hint() -> None:
    print("  this is the signature of a device swapped behind the same OS "
          "path (same adapter, new board) -- serialsvc reopens the port on "
          "the next attempt automatically; if it keeps happening, try: "
          "orch serial restart (on the macOS host)", file=sys.stderr)


def _print(status: int, body: dict) -> int:
    if status == 0:
        print(f"  {body['error']}", file=sys.stderr)
        if body.get("hint"):
            print(f"  {body['hint']}", file=sys.stderr)
        return 1
    if status == 429:
        print(f"  refused: {body.get('error')}", file=sys.stderr)
        print(f"  retry in {body.get('retry_after_s')}s "
              f"— every reset restarts the board (and its modem attach).",
              file=sys.stderr)
        print("  override with --force if you are sure.", file=sys.stderr)
        return 2
    if not body.get("ok", status < 400):
        print(f"  failed ({status}): {body.get('error') or ''}", file=sys.stderr)
        for stream in ("stdout", "stderr"):
            if body.get(stream):
                print(body[stream].rstrip(), file=sys.stderr)
        if body.get("hint"):
            print(f"  {body['hint']}", file=sys.stderr)
        elif _looks_like_stale_device(body):
            _stale_device_hint()
        return 1
    return 0


def _flag(argv: list[str], name: str) -> bool:
    return name in argv


def _opt(argv: list[str], name: str, default: str | None = None) -> str | None:
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return default


def cmd_devices(argv: list[str]) -> int:
    status, body = _call("/devices", timeout=10)
    rc = _print(status, body)
    if rc:
        return rc
    devices = body.get("devices") or []
    if not devices:
        print("  no serial devices attached")
        return 1
    for d in devices:
        tag = d.get("adapter") or d.get("description") or "unknown"
        mark = "*" if d.get("recognised") else " "
        print(f"  {mark} {d['device']}  {d.get('vid')}:{d.get('pid')}  {tag}")
    print("\n  * = recognised USB-serial bridge (the one serialsvc will claim)")
    return 0


def cmd_status(argv: list[str]) -> int:
    status, body = _call("/status", timeout=10)
    rc = _print(status, body)
    if rc:
        return rc
    print(json.dumps(body, indent=2))
    return 0


def cmd_reset(argv: list[str]) -> int:
    bootloader = _flag(argv, "--bootloader") or _flag(argv, "-b")
    route = "/download-mode" if bootloader else "/hard-reset"
    status, body = _call(route, {"force": _flag(argv, "--force")}, timeout=60)
    rc = _print(status, body)
    if rc:
        return rc
    print(f"  device state: {body.get('state')}")
    return 0


def cmd_flash(argv: list[str]) -> int:
    """orch serial flash <image> [--addr 0x10000] [--baud N] [--erase]

    Repeat ``<addr>:<image>`` to write several images in one pass (one reset
    for the batch rather than one per image).
    """
    positional = [a for a in argv if not a.startswith("-")]
    # Drop values consumed by flags so they are not mistaken for images.
    for name in ("--addr", "--baud", "--after"):
        value = _opt(argv, name)
        if value in positional:
            positional.remove(value)
    if not positional:
        print("  usage: orch serial flash <image.bin> [--addr 0x10000] "
              "[--baud 230400] [--erase]\n"
              "         orch serial flash 0x1000:boot.bin 0x10000:app.bin",
              file=sys.stderr)
        return 2

    images = []
    for item in positional:
        if ":" in item and not item.startswith("/"):
            addr, _, path = item.partition(":")
            images.append({"addr": addr, "path": path})
        else:
            images.append({"addr": _opt(argv, "--addr", "0x10000"), "path": item})

    payload = {
        "images": images,
        "baud": int(_opt(argv, "--baud", "230400")),
        "erase": _flag(argv, "--erase"),
        "force": _flag(argv, "--force"),
        "after": _opt(argv, "--after", "hard-reset"),
    }
    for entry in images:
        print(f"  writing {entry['path']} @ {entry['addr']}")
    print("  (host-side esptool; one reset for the batch)")
    started = time.time()
    status, body = _call("/flash", payload)
    rc = _print(status, body)
    if rc:
        return rc
    print(f"  flashed in {body.get('elapsed_s')}s "
          f"(wall {time.time() - started:.1f}s)")
    return 0


def cmd_backup(argv: list[str]) -> int:
    positional = [a for a in argv if not a.startswith("-")]
    for name in ("--addr", "--size", "--baud"):
        value = _opt(argv, name)
        if value in positional:
            positional.remove(value)
    if not positional:
        print("  usage: orch serial backup <dest.bin> [--addr 0x0] "
              "[--size 0x400000] [--baud 230400]", file=sys.stderr)
        return 2
    payload = {
        "path": positional[0],
        "addr": _opt(argv, "--addr", "0x0"),
        "size": _opt(argv, "--size", "0x400000"),
        "baud": int(_opt(argv, "--baud", "230400")),
        "force": _flag(argv, "--force"),
    }
    print(f"  reading {payload['size']} from {payload['addr']} "
          f"-> {payload['path']}")
    status, body = _call("/backup", payload)
    rc = _print(status, body)
    if rc:
        return rc
    print(f"  saved {body.get('path')} in {body.get('elapsed_s')}s")
    return 0


def cmd_chip(argv: list[str]) -> int:
    status, body = _call("/chip", {"force": _flag(argv, "--force")}, timeout=180)
    rc = _print(status, body)
    if rc:
        return rc
    print(body.get("stdout", "").rstrip())
    return 0


class _TelnetFilter:
    """Strip telnet control sequences from an RFC 2217 stream.

    Monitoring is read-only, so a full RFC 2217 client is overkill -- but the
    bytes on the wire are still telnet-framed, and ignoring that would print
    the server's option negotiation as mojibake and mangle every literal 0xFF
    in the payload. The server opens with four commands (WILL ECHO, WILL
    SGA, DO BINARY, WILL COM-PORT-OPTION) and thereafter sends data plus the
    occasional modem-state notification.

    Keeping this in the stdlib is deliberate: the guest's interpreter then
    needs nothing installed for a Claude session to read the device.
    """

    IAC = 0xFF
    SB, SE = 0xFA, 0xF0
    WILL, WONT, DO, DONT = 0xFB, 0xFC, 0xFD, 0xFE

    def __init__(self) -> None:
        self._pending = b""
        self._in_subneg = False

    def feed(self, data: bytes) -> bytes:
        buf = self._pending + data
        self._pending = b""
        out = bytearray()
        i = 0
        while i < len(buf):
            byte = buf[i]
            if self._in_subneg:
                # Skip to IAC SE, keeping a trailing lone IAC for next feed.
                if byte == self.IAC:
                    if i + 1 >= len(buf):
                        self._pending = buf[i:]
                        return bytes(out)
                    if buf[i + 1] == self.SE:
                        self._in_subneg = False
                        i += 2
                        continue
                    i += 2
                    continue
                i += 1
                continue

            if byte != self.IAC:
                out.append(byte)
                i += 1
                continue

            if i + 1 >= len(buf):
                self._pending = buf[i:]
                return bytes(out)

            cmd = buf[i + 1]
            if cmd == self.IAC:
                out.append(self.IAC)  # escaped literal 0xFF
                i += 2
            elif cmd in (self.WILL, self.WONT, self.DO, self.DONT):
                if i + 2 >= len(buf):
                    self._pending = buf[i:]
                    return bytes(out)
                i += 3
            elif cmd == self.SB:
                self._in_subneg = True
                i += 2
            else:
                i += 2
        return bytes(out)


def cmd_monitor(argv: list[str]) -> int:
    """Stream the device's serial output over the RFC 2217 data plane.

    Guards against a failure shape worse than any exception: a device that
    resets itself right as the connection is made (the auto-reset at the end
    of ``orch serial flash`` is the common trigger) can leave the server's
    handle looking perfectly healthy -- ``doctor`` green, no error anywhere
    -- while it never relays another byte. That is invisible to everything
    except a caller who expected data and got none, and this process exits
    0 either way, so a caller like a provisioning script has no honest
    signal short of "I waited N minutes and saw nothing" -- which is exactly
    the heuristic that, in production, mistook a silently-wedged bridge for
    a dead device and deleted its just-created record.

    So this watches for "connected but zero bytes in the first few seconds"
    itself: on a stall (default 5s, ``--stall-timeout``) it calls
    ``POST /reopen`` -- unconditional, unlike the staleness screen ``/baud``
    goes through, because looking live is exactly the problem -- and
    reconnects, up to 3 times. ``--stall-timeout 0`` disables this entirely
    for callers that expect a legitimately quiet device. If bytes never
    arrive despite the retries (or the server hangs up having relayed
    nothing at all), this returns 1 with a message that says so plainly,
    instead of a clean exit a caller would read as "ran out of time," not
    "failed."
    """
    import socket

    baud = int(_opt(argv, "--baud", "115200"))
    seconds = _opt(argv, "--seconds")
    stall_s = float(_opt(argv, "--stall-timeout", "5"))
    max_reopens = 3

    def _connect(announce: bool) -> "socket.socket | None":
        status, body = _call("/baud", {"baud": baud}, timeout=15)
        rc = _print(status, body)
        if rc:
            return None
        # data_url() carries a pyserial query (?ign_set_control) that is
        # meaningless to a raw socket; keep only host:port.
        url = data_url()
        host = url.split("//", 1)[1].split("/")[0].split("?")[0]
        hostname, _, port = host.partition(":")
        if announce:
            print(f"  {hostname}:{port} @ {baud}  (ctrl-c to stop)")
        try:
            new_sock = socket.create_connection((hostname, int(port)), timeout=10)
        except OSError as e:
            print(f"  cannot open data plane: {e}", file=sys.stderr)
            print("  is a flash in progress? check: orch serial status",
                  file=sys.stderr)
            return None
        new_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        new_sock.settimeout(1.0)
        return new_sock

    sock = _connect(announce=True)
    if sock is None:
        return 1

    telnet = _TelnetFilter()
    deadline = time.time() + float(seconds) if seconds else None
    connected_at = time.time()
    got_any_bytes = False
    reopens = 0
    exhausted = False
    hung_up_dry = False
    try:
        while deadline is None or time.time() < deadline:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                chunk = None
            if chunk is None:
                stalled = (stall_s > 0 and not got_any_bytes
                           and time.time() - connected_at > stall_s)
                if stalled and reopens < max_reopens:
                    reopens += 1
                    print(f"  no bytes in {stall_s:.0f}s after connect -- "
                          f"forcing the server to drop and reopen the "
                          f"handle (attempt {reopens}/{max_reopens})",
                          file=sys.stderr)
                    _print(*_call("/reopen", {}, timeout=15))
                    try:
                        sock.close()
                    except Exception:
                        pass
                    sock = _connect(announce=False)
                    if sock is None:
                        return 1
                    connected_at = time.time()
                elif stalled and reopens >= max_reopens:
                    exhausted = True
                    break
                continue
            if not chunk:
                # The server hanging up on us before a single byte arrived
                # is itself part of the silent signature (see
                # ``Redirector._reader``'s now-logged exception path) --
                # without ``got_any_bytes`` this would otherwise read as a
                # clean, unremarkable end of stream rather than the bridge
                # having gone dark. A deliberately short/quiet monitor
                # (``--seconds`` shorter than the stall window, or an idle
                # device) never takes this path -- it exits via the
                # deadline below instead, which is not a failure.
                hung_up_dry = not got_any_bytes
                break
            got_any_bytes = True
            text = telnet.feed(chunk)
            if text:
                sys.stdout.write(text.decode("utf-8", "replace"))
                sys.stdout.flush()
        if exhausted or hung_up_dry:
            print(f"  no bytes relayed after {reopens} reopen attempt(s) "
                  f"-- the bridge is not relaying, not just quiet; treat "
                  f"this as a failure, not a timeout", file=sys.stderr)
            return 1
    except KeyboardInterrupt:
        print()
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return 0
