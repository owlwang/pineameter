"""Pure-stdlib D-Bus wire protocol and minimal BlueZ GATT / LEAdvertisement server.

Written for boards where BlueZ (bluetoothd) is running but python-dbus / pydbus / gi are absent.
No third-party dependencies and no `maix` imports; safe to import anywhere.

Variant convention on the wire:
- incoming variants are unpacked to `(sig_str, value)` tuples;
- `to_variant(sig, val)` is just `(sig, val)`; `unwrap_variants` strips them recursively for handlers;
- outgoing `a{sv}` dict values must be `(sig_str, value)` tuples so exact BlueZ property types are preserved.
"""

from __future__ import annotations

import os
import select
import socket
import struct
import threading
import time
from typing import Any, Callable

# D-Bus message types
MSG_METHOD_CALL = 1
MSG_METHOD_RETURN = 2
MSG_ERROR = 3
MSG_SIGNAL = 4

FLAG_NO_REPLY_EXPECTED = 0x01

# Header field codes
F_PATH = 1
F_INTERFACE = 2
F_MEMBER = 3
F_ERROR_NAME = 4
F_REPLY_SERIAL = 5
F_DESTINATION = 6
F_SENDER = 7
F_SIGNATURE = 8

# D-Bus error names
ERR_FAILED = "org.freedesktop.DBus.Error.Failed"
ERR_UNKNOWN_OBJECT = "org.freedesktop.DBus.Error.UnknownObject"
ERR_UNKNOWN_METHOD = "org.freedesktop.DBus.Error.UnknownMethod"
ERR_UNKNOWN_INTERFACE = "org.freedesktop.DBus.Error.UnknownInterface"
ERR_INVALID_ARGS = "org.freedesktop.DBus.Error.InvalidArgs"
ERR_UNKNOWN_PROPERTY = "org.freedesktop.DBus.Error.UnknownProperty"
BLUEZ_ERR_FAILED = "org.bluez.Error.Failed"
BLUEZ_ERR_NOT_SUPPORTED = "org.bluez.Error.NotSupported"


class DBusError(Exception):
    def __init__(self, error_name: str, message: str = ""):
        super().__init__(f"{error_name}: {message}" if message else error_name)
        self.error_name = str(error_name)
        self.message = str(message)


def _align(pos: int, boundary: int) -> int:
    return (pos + boundary - 1) & ~(boundary - 1)


def _align_type(node: tuple) -> int:
    kind = node[0]
    if kind == "struct" or kind == "dict_entry":
        return 8
    if kind == "array":
        return 4
    if kind == "variant":
        return 1
    ch = node[1]
    if ch in ("y", "g"):
        return 1
    if ch in ("n", "q", "b", "i", "u", "s", "o"):
        return 4
    if ch in ("x", "t", "d"):
        return 8
    raise ValueError(f"unsupported type for alignment: {node}")


def parse_signature(sig: str) -> list[tuple]:
    pos = 0

    def parse_one(p: int) -> tuple[int, tuple]:
        if p >= len(sig):
            raise ValueError(f"unexpected end of signature: {sig!r}")
        ch = sig[p]
        if ch == "a":
            inner_p, inner = parse_one(p + 1)
            return inner_p, ("array", inner)
        if ch == "v":
            return p + 1, ("variant",)
        if ch == "(":
            fields = []
            p2 = p + 1
            while p2 < len(sig) and sig[p2] != ")":
                p2, sub = parse_one(p2)
                fields.append(sub)
            if p2 >= len(sig):
                raise ValueError(f"unclosed struct in signature: {sig!r}")
            return p2 + 1, ("struct", tuple(fields))
        if ch == "{":
            kp, knode = parse_one(p + 1)
            vp, vnode = parse_one(kp)
            if vp >= len(sig) or sig[vp] != "}":
                raise ValueError(f"unclosed dict entry in signature: {sig!r}")
            return vp + 1, ("dict_entry", knode, vnode)
        if ch in ("y", "b", "n", "q", "i", "u", "x", "t", "d", "s", "o", "g"):
            return p + 1, ("basic", ch)
        raise ValueError(f"unsupported signature char {ch!r} in {sig!r}")

    out = []
    while pos < len(sig):
        pos, node = parse_one(pos)
        out.append(node)
    return out


def _extend_zeros(buf: bytearray, target_len: int) -> None:
    if len(buf) < target_len:
        buf.extend(b"\x00" * (target_len - len(buf)))


def pack_value(buf: bytearray, node: tuple, value: Any, pos: int) -> int:
    kind = node[0]
    al = _align_type(node)
    pos = _align(pos, al)
    _extend_zeros(buf, pos)

    if kind == "variant":
        sig_s, inner_val = value
        nodes = parse_signature(str(sig_s))
        if len(nodes) != 1:
            raise ValueError(f"variant signature must have exactly 1 type: {sig_s!r}")
        pos = pack_basic(buf, ("basic", "g"), str(sig_s), pos)
        return pack_value(buf, nodes[0], inner_val, pos)

    if kind in ("struct", "dict_entry"):
        vals = list(value)
        expected = list(node[1]) if kind == "struct" else [node[1], node[2]]
        if len(vals) != len(expected):
            raise ValueError(f"struct length mismatch: expected {len(expected)}, got {len(vals)}")
        p = pos
        for sub_node, sub_val in zip(expected, vals):
            p = pack_value(buf, sub_node, sub_val, p)
        return p

    if kind == "array":
        elem_node = node[1]
        elem_al = _align_type(elem_node)
        p = pos
        # u32 byte length placeholder at p (4-aligned)
        _extend_zeros(buf, p + 4)
        len_off = p
        p += 4
        data_start = _align(p, elem_al)
        _extend_zeros(buf, data_start)
        p = data_start

        items = list(value.items()) if isinstance(value, dict) else list(value)
        for item in items:
            if elem_node[0] == "dict_entry":
                k, v = item
                item_val = (k, v)
            else:
                item_val = item
            p = pack_value(buf, elem_node, item_val, p)
        byte_len = p - data_start
        struct.pack_into("<I", buf, len_off, byte_len)
        return p

    ch = node[1]
    _extend_zeros(buf, pos + 8)
    if ch == "y":
        buf[pos] = int(value) & 0xFF
        return pos + 1
    if ch == "b":
        struct.pack_into("<I", buf, pos, 1 if value else 0)
        return pos + 4
    if ch in ("q", "u"):
        struct.pack_into("<H" if ch == "q" else "<I", buf, pos, int(value))
        return pos + (2 if ch == "q" else 4)
    if ch in ("n", "i"):
        struct.pack_into("<h" if ch == "n" else "<i", buf, pos, int(value))
        return pos + (2 if ch == "n" else 4)
    if ch in ("x", "t"):
        struct.pack_into("<q" if ch == "x" else "<Q", buf, pos, int(value))
        return pos + 8
    if ch == "d":
        struct.pack_into("<d", buf, pos, float(value))
        return pos + 8
    if ch in ("s", "o"):
        raw = str(value).encode("utf-8")
        struct.pack_into("<I", buf, pos, len(raw))
        buf[pos + 4 : pos + 4 + len(raw)] = raw
        _extend_zeros(buf, pos + 4 + len(raw) + 1)
        return pos + 4 + len(raw) + 1
    if ch == "g":
        raw = str(value).encode("ascii")
        if len(raw) > 255:
            raise ValueError("D-Bus signature too long")
        buf[pos] = len(raw)
        _extend_zeros(buf, pos + 1 + len(raw) + 1)
        buf[pos + 1 : pos + 1 + len(raw)] = raw
        return pos + 1 + len(raw) + 1
    raise ValueError(f"unsupported basic type {ch!r}")


def pack_basic(buf: bytearray, node: tuple, value: Any, pos: int) -> int:
    return pack_value(buf, node, value, pos)


def unpack_value(data: bytes | memoryview, node: tuple, pos: int) -> tuple[Any, int]:
    kind = node[0]
    al = _align_type(node)
    pos = _align(pos, al)
    if pos > len(data):
        raise DBusError(ERR_INVALID_ARGS, "value offset past end of message")

    if kind == "variant":
        sig_s, p2 = unpack_value(data, ("basic", "g"), pos)
        nodes = parse_signature(sig_s)
        if len(nodes) != 1:
            raise DBusError(ERR_INVALID_ARGS, f"bad variant signature {sig_s!r}")
        val, p3 = unpack_value(data, nodes[0], p2)
        return (sig_s, val), p3

    if kind in ("struct", "dict_entry"):
        fields = node[1] if kind == "struct" else (node[1], node[2])
        out = []
        p = pos
        for sub_node in fields:
            v, p = unpack_value(data, sub_node, p)
            out.append(v)
        return (tuple(out) if kind == "struct" else tuple(out)), p

    if kind == "array":
        elem_node = node[1]
        elem_al = _align_type(elem_node)
        nbytes = struct.unpack_from("<I", data, pos)[0]
        data_start = _align(pos + 4, elem_al)
        end = data_start + nbytes
        if end > len(data):
            raise DBusError(ERR_INVALID_ARGS, "array length past end of message")
        items = []
        p = data_start
        while p < end:
            v, p = unpack_value(data, elem_node, p)
            if elem_node[0] == "dict_entry":
                items.append((v[0], v[1]))
            else:
                items.append(v)
        if elem_node[0] == "dict_entry":
            return {k: v for k, v in items}, end
        if elem_node[0] == "basic" and elem_node[1] == "y":
            return bytes(data[data_start:end]), end
        return items, end

    ch = node[1]
    if ch == "y":
        if pos >= len(data):
            raise DBusError(ERR_INVALID_ARGS, "byte past end")
        return data[pos], pos + 1
    if ch == "b":
        v = struct.unpack_from("<I", data, pos)[0]
        return bool(v), pos + 4
    if ch in ("q", "u"):
        sz = 2 if ch == "q" else 4
        return struct.unpack_from("<H" if ch == "q" else "<I", data, pos)[0], pos + sz
    if ch in ("n", "i"):
        sz = 2 if ch == "n" else 4
        return struct.unpack_from("<h" if ch == "n" else "<i", data, pos)[0], pos + sz
    if ch in ("x", "t"):
        return struct.unpack_from("<q" if ch == "x" else "<Q", data, pos)[0], pos + 8
    if ch == "d":
        return struct.unpack_from("<d", data, pos)[0], pos + 8
    if ch in ("s", "o"):
        nbytes = struct.unpack_from("<I", data, pos)[0]
        start = pos + 4
        end = start + nbytes
        if end >= len(data):
            raise DBusError(ERR_INVALID_ARGS, "string past end")
        s = bytes(data[start:end]).decode("utf-8", errors="strict")
        return s, end + 1  # skip NUL terminator
    if ch == "g":
        nbytes = data[pos]
        start = pos + 1
        end = start + nbytes
        if end > len(data):
            raise DBusError(ERR_INVALID_ARGS, "signature past end")
        s = bytes(data[start:end]).decode("ascii", errors="strict")
        return s, end + 1  # skip NUL terminator
    raise DBusError(ERR_INVALID_ARGS, f"unsupported type {node!r}")


def unwrap_variants(val: Any) -> Any:
    """Recursively unwrap (sig, value) variant tuples into plain Python values."""
    if isinstance(val, tuple) and len(val) == 2 and isinstance(val[0], str):
        # Distinguish (sig, val) from a 2-tuple struct where first field happens to be a string:
        # struct args come as tuple too; callers use unwrap on a{sv} dict values explicitly.
        return unwrap_variants(val[1])
    if isinstance(val, dict):
        return {k: unwrap_variants(v) for k, v in val.items()}
    if isinstance(val, list):
        return [unwrap_variants(v) for v in val]
    return val


def unwrap_options(d: Any) -> dict:
    if not isinstance(d, dict):
        return {}
    out = {}
    for k, v in d.items():
        if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], str):
            out[k] = unwrap_variants(v[1])
        else:
            out[k] = unwrap_variants(v)
    return out


def pack_message(
    msg_type: int,
    serial: int,
    fields: dict[int, tuple[str, Any]],
    body_sig: str = "",
    body_args: list | tuple = (),
    flags: int = 0,
) -> bytes:
    buf = bytearray(16)
    buf[0] = ord("l")
    buf[1] = int(msg_type)
    buf[2] = int(flags)
    buf[3] = 1

    header_nodes = parse_signature("a(yv)")
    field_items = [(code, (fsig, fval)) for code, (fsig, fval) in sorted(fields.items())]
    pos_after_fields = pack_value(buf, header_nodes[0], field_items, 12)
    body_start = _align(pos_after_fields, 8)
    _extend_zeros(buf, body_start)
    pos = body_start

    nodes = parse_signature(body_sig) if body_sig else []
    args = list(body_args)
    if len(nodes) != len(args):
        raise ValueError(f"body signature count {len(nodes)} != args count {len(args)}")
    for node, arg in zip(nodes, args):
        pos = pack_value(buf, node, arg, pos)

    body_len = pos - body_start
    struct.pack_into("<I", buf, 4, body_len)
    struct.pack_into("<I", buf, 8, int(serial) & 0xFFFFFFFF)
    return bytes(buf[:pos])


def unpack_frame(frame: bytes) -> dict[str, Any]:
    if len(frame) < 16:
        raise DBusError(ERR_INVALID_ARGS, "frame shorter than fixed header")
    if frame[0] != ord("l"):
        raise DBusError(ERR_INVALID_ARGS, "only little-endian D-Bus frames supported")
    msg_type = frame[1]
    flags = frame[2]
    body_len, serial, fields_len = struct.unpack_from("<III", frame, 4)
    body_start = _align(16 + fields_len, 8)
    if len(frame) < body_start + body_len:
        raise DBusError(ERR_INVALID_ARGS, "frame truncated")

    fnodes = parse_signature("a(yv)")
    flist, _ = unpack_value(frame, fnodes[0], 12)
    fields = {}
    for item in flist:
        code, var = item
        if isinstance(var, tuple) and len(var) == 2:
            fields[code] = (var[0], var[1])
        else:
            fields[code] = ("?", var)

    body_sig = fields.get(F_SIGNATURE, ("g", ""))[1]
    bnodes = parse_signature(body_sig) if body_sig else []
    pos = body_start
    args = []
    for bn in bnodes:
        v, pos = unpack_value(frame, bn, pos)
        args.append(v)

    return {
        "type": msg_type,
        "flags": flags,
        "serial": serial,
        "fields": fields,
        "body_sig": body_sig,
        "args": args,
    }


def frame_total_length(header_first16: bytes) -> int:
    if len(header_first16) < 16:
        return -1
    body_len = struct.unpack_from("<I", header_first16, 4)[0]
    fields_len = struct.unpack_from("<I", header_first16, 12)[0]
    return _align(16 + fields_len, 8) + body_len


def _default_system_bus_address() -> str:
    raw = os.environ.get("DBUS_SYSTEM_BUS_ADDRESS", "").strip()
    if raw:
        for part in raw.split(";"):
            if part.startswith("unix:path="):
                return part[len("unix:path=") :]
    return "/run/dbus/system_bus_socket"


class DBusConnection:
    """Minimal D-Bus connection supporting server-side object hosting and outgoing calls."""

    def __init__(self, address: str | None = None, name_hint: str = "maint"):
        self.address = address or _default_system_bus_address()
        self.name_hint = name_hint
        self.sock: socket.socket | None = None
        self.unique_name = ""
        self._next_serial = 1
        self._serial_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._cv = threading.Condition()
        self._pending: dict[int, dict[str, Any]] = {}
        self._closed = False
        self._reader_thread: threading.Thread | None = None
        # method_handler(msg_dict) -> (out_sig, out_args_list) ; raise DBusError for D-Bus error replies
        self.method_handler: Callable[[dict[str, Any]], tuple[str, list]] | None = None
        self._signal_handlers: list[Callable[[dict], None]] = []

    def connect(self, timeout: float = 10.0) -> str:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(self.address)

        uid_hex = str(os.geteuid()).encode("ascii").hex().upper()
        sock.sendall(b"\x00AUTH EXTERNAL " + uid_hex.encode("ascii") + b"\r\n")
        line = self._read_auth_line(sock)
        if not line.startswith(b"OK"):
            sock.close()
            raise DBusError(ERR_FAILED, f"D-Bus EXTERNAL auth failed: {line!r}")
        sock.sendall(b"BEGIN\r\n")
        sock.settimeout(None)
        self.sock = sock

        # Start reader thread before calling Hello so replies are pumped.
        self._closed = False
        self._reader_thread = threading.Thread(target=self._reader_loop, name=f"dbus-reader-{self.name_hint}", daemon=True)
        self._reader_thread.start()

        out_sig, out_args = self.call(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "Hello", "", [], timeout=timeout
        )
        self.unique_name = str(out_args[0]) if out_args else ""
        return self.unique_name

    @staticmethod
    def _read_auth_line(sock: socket.socket) -> bytes:
        buf = bytearray()
        while True:
            ch = sock.recv(1)
            if not ch:
                raise DBusError(ERR_FAILED, "D-Bus socket closed during auth")
            buf.extend(ch)
            if len(buf) >= 2 and buf[-2:] == b"\r\n":
                return bytes(buf[:-2])
            if len(buf) > 4096:
                raise DBusError(ERR_FAILED, "D-Bus auth response too long")

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        s = self.sock
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass
        if self._reader_thread is not None and self._reader_thread is not threading.current_thread():
            self._reader_thread.join(timeout=2.0)

    def _next_serial_locked(self) -> int:
        with self._serial_lock:
            s = self._next_serial
            self._next_serial += 1
            if self._next_serial >= 0x7FFFFFFF:
                self._next_serial = 1
            return s

    def _send_frame(self, frame: bytes) -> None:
        if self.sock is None or self._closed:
            raise DBusError(ERR_FAILED, "D-Bus connection is closed")
        with self._send_lock:
            self.sock.sendall(frame)

    def add_signal_handler(self, fn: Callable[[dict], None]) -> None:
        self._signal_handlers.append(fn)

    def call(
        self,
        dest: str,
        path: str,
        iface: str,
        member: str,
        sig: str = "",
        args: list | tuple = (),
        timeout: float = 15.0,
    ) -> tuple[str, list]:
        serial = self._next_serial_locked()
        entry = {"done": False, "sig": "", "args": [], "error": None}
        with self._cv:
            if self._closed:
                raise DBusError(ERR_FAILED, "D-Bus connection closed")
            self._pending[serial] = entry

        fields = {
            F_PATH: ("o", path),
            F_INTERFACE: ("s", iface),
            F_MEMBER: ("s", member),
            F_DESTINATION: ("s", dest),
        }
        if sig:
            fields[F_SIGNATURE] = ("g", sig)
        frame = pack_message(MSG_METHOD_CALL, serial, fields, sig, args, flags=0)
        try:
            self._send_frame(frame)
        except Exception as exc:
            with self._cv:
                self._pending.pop(serial, None)
            raise DBusError(ERR_FAILED, f"send failed: {exc}") from exc

        deadline = time.monotonic() + float(timeout)
        with self._cv:
            while not entry["done"]:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._pending.pop(serial, None)
                    raise TimeoutError(f"D-Bus call timed out: {iface}.{member} on {dest}{path}")
                self._cv.wait(min(remaining, 0.5))
        if entry["error"] is not None:
            err = entry["error"]
            raise DBusError(err.get("name", ERR_FAILED), err.get("msg", ""))
        return entry["sig"], entry["args"]

    def reply_method_return(self, dest: str, reply_serial: int, out_sig: str = "", out_args: list | tuple = ()) -> None:
        fields = {
            F_REPLY_SERIAL: ("u", int(reply_serial)),
            F_DESTINATION: ("s", dest),
        }
        if out_sig:
            fields[F_SIGNATURE] = ("g", out_sig)
        serial = self._next_serial_locked()
        self._send_frame(pack_message(MSG_METHOD_RETURN, serial, fields, out_sig, out_args, flags=0))

    def reply_error(self, dest: str, reply_serial: int, error_name: str, message: str = "") -> None:
        fields = {
            F_ERROR_NAME: ("s", error_name),
            F_REPLY_SERIAL: ("u", int(reply_serial)),
            F_DESTINATION: ("s", dest),
            F_SIGNATURE: ("g", "s"),
        }
        serial = self._next_serial_locked()
        self._send_frame(pack_message(MSG_ERROR, serial, fields, "s", [message], flags=0))

    def emit_signal(self, path: str, iface: str, member: str, sig: str = "", args: list | tuple = ()) -> None:
        fields = {
            F_PATH: ("o", path),
            F_INTERFACE: ("s", iface),
            F_MEMBER: ("s", member),
        }
        if sig:
            fields[F_SIGNATURE] = ("g", sig)
        serial = self._next_serial_locked()
        self._send_frame(pack_message(MSG_SIGNAL, serial, fields, sig, args, flags=0))

    def _handle_frame(self, msg: dict[str, Any]) -> None:
        mtype = msg["type"]
        if mtype in (MSG_METHOD_RETURN, MSG_ERROR):
            reply_serial = msg["fields"].get(F_REPLY_SERIAL, ("u", 0))[1]
            with self._cv:
                entry = self._pending.pop(int(reply_serial), None)
                if entry is not None:
                    entry["done"] = True
                    if mtype == MSG_ERROR:
                        ename = str(msg["fields"].get(F_ERROR_NAME, ("s", ERR_FAILED))[1])
                        emsg = str(msg["args"][0]) if msg["args"] else ""
                        entry["error"] = {"name": ename, "msg": emsg}
                    else:
                        entry["sig"] = msg["body_sig"]
                        entry["args"] = msg["args"]
                    self._cv.notify_all()
            return

        if mtype == MSG_SIGNAL:
            for fn in list(self._signal_handlers):
                try:
                    fn(msg)
                except Exception:
                    pass
            return

        if mtype == MSG_METHOD_CALL:
            fields = msg["fields"]
            sender = str(fields.get(F_SENDER, ("s", ""))[1] or "")
            serial = int(msg["serial"])
            no_reply = bool(msg["flags"] & FLAG_NO_REPLY_EXPECTED)
            try:
                if self.method_handler is None:
                    raise DBusError(ERR_FAILED, "no method handler registered")
                out_sig, out_args = self.method_handler(msg)
                if not no_reply and sender:
                    self.reply_method_return(sender, serial, out_sig or "", out_args or [])
            except DBusError as exc:
                if not no_reply and sender:
                    try:
                        self.reply_error(sender, serial, exc.error_name, exc.message)
                    except Exception:
                        pass
            except Exception as exc:
                if not no_reply and sender:
                    try:
                        self.reply_error(sender, serial, ERR_FAILED, f"{type(exc).__name__}: {exc}")
                    except Exception:
                        pass


    def _reader_loop(self) -> None:
        buf = bytearray()
        try:
            while not self._closed:
                s = self.sock
                if s is None:
                    break
                try:
                    rlist, _, _ = select.select([s], [], [], 0.3)
                except Exception:
                    break
                if not rlist:
                    continue
                try:
                    chunk = s.recv(65536)
                except Exception:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= 16:
                    total = frame_total_length(bytes(buf[:16]))
                    if total < 16 or total > 32 * 1024 * 1024:
                        raise DBusError(ERR_INVALID_ARGS, f"implausible frame size {total}")
                    if len(buf) < total:
                        break
                    frame = bytes(buf[:total])
                    del buf[:total]
                    msg = unpack_frame(frame)
                    self._handle_frame(msg)
        finally:
            with self._cv:
                self._closed = True
                self._cv.notify_all()


class _InterfaceDef:
    def __init__(self):
        self.properties: dict[str, tuple[str, Callable[[], Any], Callable[[Any], None] | None]] = {}
        self.methods: dict[str, tuple[str, str, Callable[..., tuple | Any]]] = {}


class MiniObjectServer:
    """Hosts local D-Bus objects with Properties / ObjectManager / Introspectable support."""

    def __init__(self, root_path: str = "/"):
        self.root_path = root_path
        self.conn: DBusConnection | None = None
        self.objects: dict[str, dict[str, _InterfaceDef]] = {}

    def add_interface(self, path: str, iface: str) -> _InterfaceDef:
        ifaces = self.objects.setdefault(path, {})
        d = ifaces.get(iface)
        if d is None:
            d = _InterfaceDef()
            ifaces[iface] = d
        return d

    def get_interface(self, path: str, iface: str) -> _InterfaceDef | None:
        return self.objects.get(path, {}).get(iface)

    def attach(self, conn: DBusConnection) -> None:
        self.conn = conn
        conn.method_handler = self.handle_method
        conn.add_signal_handler(self._on_signal)

    def _on_signal(self, msg: dict) -> None:
        # Re-emit method_call style dict for internal hooks if needed (kept minimal).
        return None

    def _props_dict(self, path: str, iface: str) -> dict[str, tuple[str, Any]]:
        idef = self.get_interface(path, iface)
        if idef is None:
            raise DBusError(ERR_UNKNOWN_INTERFACE, f"{iface} on {path}")
        out = {}
        for name, (sig, getter, _setter) in idef.properties.items():
            out[name] = (sig, getter())
        return out

    def get_managed_objects(self) -> dict:
        root = self.root_path.rstrip("/") or ""
        out = {}
        for path, ifaces in sorted(self.objects.items()):
            if path != root and not path.startswith((root + "/") if root else "/"):
                continue
            if not ifaces:
                continue
            idict = {}
            for iname, idef in sorted(ifaces.items()):
                idict[iname] = {
                    pname: (psig, pdef[1]())
                    for pname, pdef in sorted(idef.properties.items())
                    for psig in [pdef[0]]
                }
            out[path] = idict
        return out

    def _introspect_xml(self, path: str) -> str:
        children = set()
        for p in self.objects:
            if p == path:
                continue
            prefix = path.rstrip("/") + "/"
            if p.startswith(prefix):
                rest = p[len(prefix) :]
                if rest and "/" not in rest:
                    children.add(rest)
        lines = ['<node xmlns:dbus="http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">']
        for iname, idef in sorted(self.objects.get(path, {}).items()):
            lines.append(f'  <interface name="{iname}">')
            for mname, (insig, outsig, _fn) in sorted(idef.methods.items()):
                lines.append(f'    <method name="{mname}">')
                if insig:
                    lines.append(f'      <arg direction="in" type="{insig}"/>')
                if outsig:
                    lines.append(f'      <arg direction="out" type="{outsig}"/>')
                lines.append("    </method>")
            for pname, (psig, _g, setter) in sorted(idef.properties.items()):
                access = "readwrite" if setter is not None else "read"
                lines.append(f'    <property name="{pname}" type="{psig}" access="{access}"/>')
            if any(n in ("StartNotify", "StopNotify") for n in idef.methods):
                pass
            lines.append("  </interface>")
        lines.append('  <interface name="org.freedesktop.DBus.Introspectable"><method name="Introspect"><arg direction="out" type="s"/></method></interface>')
        for ch in sorted(children):
            lines.append(f'  <node name="{ch}"/>')
        lines.append("</node>")
        return "\n".join(lines)

    def handle_method(self, msg: dict) -> tuple[str, list]:
        fields = msg["fields"]
        path = str(fields.get(F_PATH, ("o", "/"))[1])
        iface = str(fields.get(F_INTERFACE, ("s", ""))[1] or "")
        member = str(fields.get(F_MEMBER, ("s", ""))[1] or "")

        # Ignore bus-driver signals/calls that we never handle as methods
        if iface == "org.freedesktop.DBus" and path == "/org/freedesktop/DBus":
            raise DBusError(ERR_UNKNOWN_METHOD, f"unexpected bus method {member}")

        if iface == "org.freedesktop.DBus.Introspectable" and member == "Introspect":
            return "s", [self._introspect_xml(path)]

        if iface == "org.freedesktop.DBus.ObjectManager" and member == "GetManagedObjects":
            return "a{oa{sa{sv}}}", [self.get_managed_objects()]

        if iface == "org.freedesktop.DBus.Properties":
            if member == "Get":
                p_iface = str(msg["args"][0])
                pname = str(msg["args"][1])
                idef = self.get_interface(path, p_iface)
                if idef is None:
                    raise DBusError(ERR_UNKNOWN_INTERFACE, p_iface)
                pdef = idef.properties.get(pname)
                if pdef is None:
                    raise DBusError(ERR_UNKNOWN_PROPERTY, pname)
                psig, getter, _s = pdef
                return "v", [(psig, getter())]
            if member == "GetAll":
                p_iface = str(msg["args"][0])
                return "a{sv}", [self._props_dict(path, p_iface)]
            if member == "Set":
                p_iface = str(msg["args"][0])
                pname = str(msg["args"][1])
                val = msg["args"][2]  # (sig, value) tuple from variant unpack
                idef = self.get_interface(path, p_iface)
                if idef is None:
                    raise DBusError(ERR_UNKNOWN_INTERFACE, p_iface)
                pdef = idef.properties.get(pname)
                if pdef is None:
                    raise DBusError(ERR_UNKNOWN_PROPERTY, pname)
                setter = pdef[2]
                if setter is None:
                    raise DBusError("org.freedesktop.DBus.Error.PropertyReadOnly", f"{pname} is read-only")
                setter(unwrap_variants(val))
                return "", []

        ifaces = self.objects.get(path)
        if ifaces is None:
            raise DBusError(ERR_UNKNOWN_OBJECT, path)
        idef = ifaces.get(iface)
        if idef is None:
            raise DBusError(ERR_UNKNOWN_INTERFACE, iface)
        mdef = idef.methods.get(member)
        if mdef is None:
            raise DBusError(ERR_UNKNOWN_METHOD, f"{iface}.{member}")
        insig, outsig, fn = mdef
        args = list(msg["args"])
        res = fn(*args)
        if not outsig:
            return "", []
        if len(parse_signature(outsig)) > 1 and isinstance(res, (list, tuple)):
            out_list = list(res)
        else:
            out_list = [res]
        return outsig, out_list

    def set_property_value(self, path: str, iface: str, name: str, value: Any) -> None:
        idef = self.get_interface(path, iface)
        if idef is None or name not in idef.properties:
            return
        _sig, getter, setter = idef.properties[name]
        if setter is not None:
            setter(value)
        else:
            # Update stored backing via getter closure is not possible; use setter slot trick below
            pass

    def emit_properties_changed(
        self,
        path: str,
        iface: str,
        changed_variants: dict[str, tuple[str, Any]],
        invalidated: list[str] | None = None,
    ) -> None:
        if self.conn is None or self.conn._closed:
            return
        try:
            self.conn.emit_signal(
                path,
                "org.freedesktop.DBus.Properties",
                "PropertiesChanged",
                "sa{sv}as",
                [iface, changed_variants, list(invalidated or [])],
            )
        except Exception:
            pass


def _single_out(sig: str) -> bool:
    nodes = parse_signature(sig)
    return len(nodes) == 1


# ---------------------------------------------------------------------------
# BlueZ GATT server + LEAdvertisement builder on top of MiniObjectServer
# ---------------------------------------------------------------------------

GATT_MANAGER_IFACE = "org.bluez.GattManager1"
LE_ADVERTISING_MANAGER_IFACE = "org.bluez.LEAdvertisingManager1"
GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHAR_IFACE = "org.bluez.GattCharacteristic1"
LE_AD_IFACE = "org.bluez.LEAdvertisement1"
PROPS_IFACE = "org.freedesktop.DBus.Properties"


class BluezGattServer:
    """Runs a single GATT service with characteristics and LE advertisement via BlueZ."""

    def __init__(
        self,
        service_uuid: str,
        local_name: str,
        chars: list[dict[str, Any]],
        adapter: str = "/org/bluez/hci0",
        app_root: str = "/com/pineameter/ble_maint",
    ):
        """
        chars: list of dicts with keys:
          key: str (short name for notify_value lookup)
          uuid: str
          flags: list[str] (subset of read, write, write-without-response, notify)
          read_cb: Callable[[dict], bytes] | None
          write_cb: Callable[[bytes, dict], None] | None
          value: bytes (initial Value)
        """
        self.service_uuid = str(service_uuid).lower()
        self.local_name = str(local_name)[:28]
        self.char_specs = chars
        self.adapter = adapter
        self.app_root = app_root
        self.service_path = f"{app_root}/service0"
        self.adv_path = f"{app_root}/adv0"
        self.obj_server = MiniObjectServer(app_root)
        self.conn: DBusConnection | None = None
        self._char_paths: dict[str, str] = {}
        self._char_state: dict[str, dict[str, Any]] = {}
        self._values: dict[str, bytes] = {}
        self._notifying: dict[str, bool] = {}
        self._registered = False

    def _build_objects(self) -> None:
        char_paths = []
        for idx, spec in enumerate(self.char_specs):
            key = str(spec["key"])
            cpath = f"{self.service_path}/char{idx}"
            self._char_paths[key] = cpath
            char_paths.append(cpath)
            self._values[key] = bytes(spec.get("value", b""))
            self._notifying[key] = False

            flags = list(spec.get("flags", []))
            idef = self.obj_server.add_interface(cpath, GATT_CHAR_IFACE)
            uuid_v = str(spec["uuid"]).lower()
            idef.properties["UUID"] = ("s", lambda uv=uuid_v: uv, None)
            spath = self.service_path
            idef.properties["Service"] = ("o", lambda sp=spath: sp, None)
            fl = list(flags)
            idef.properties["Flags"] = ("as", lambda fl=fl: list(fl), None)
            idef.properties["Value"] = ("ay", lambda k=key: bytes(self._values[k]), None)
            if "notify" in flags or "indicate" in flags:
                idef.properties["Notifying"] = ("b", lambda k=key: bool(self._notifying[k]), None)

            read_cb = spec.get("read_cb")

            def _make_read(rcb, k):
                def _read_value(options):
                    opts = unwrap_options(options)
                    raw = bytes(rcb(opts) if rcb is not None else self._values[k])
                    off = int(opts.get("offset", 0))
                    return raw[max(0, off) :]
                return _read_value

            write_cb = spec.get("write_cb")

            def _make_write(wcb, k):
                def _write_value(val, options):
                    data = bytes(val)
                    self._values[k] = data
                    opts = unwrap_options(options)
                    if wcb is not None:
                        wcb(data, opts)
                    return None
                return _write_value

            def _make_start_notify(k):
                def _start_notify():
                    self._notifying[k] = True
                    self.obj_server.emit_properties_changed(
                        self._char_paths[k], GATT_CHAR_IFACE, {"Notifying": ("b", True)}
                    )
                    return None
                return _start_notify

            def _make_stop_notify(k):
                def _stop_notify():
                    self._notifying[k] = False
                    self.obj_server.emit_properties_changed(
                        self._char_paths[k], GATT_CHAR_IFACE, {"Notifying": ("b", False)}
                    )
                    return None
                return _stop_notify

            if "read" in flags:
                idef.methods["ReadValue"] = ("a{sv}", "ay", _make_read(read_cb, key))
            if "write" in flags or "write-without-response" in flags:
                idef.methods["WriteValue"] = ("aya{sv}", "", _make_write(write_cb, key))
            if "notify" in flags or "indicate" in flags:
                idef.methods["StartNotify"] = ("", "", _make_start_notify(key))
                idef.methods["StopNotify"] = ("", "", _make_stop_notify(key))

        sprops = self.obj_server.add_interface(self.service_path, GATT_SERVICE_IFACE)
        su = self.service_uuid
        sprops.properties["UUID"] = ("s", lambda: su, None)
        sprops.properties["Primary"] = ("b", lambda: True, None)
        cpaths = list(char_paths)
        sprops.properties["Characteristics"] = ("ao", lambda cpaths=cpaths: list(cpaths), None)

        adv = self.obj_server.add_interface(self.adv_path, LE_AD_IFACE)
        adv.properties["Type"] = ("s", lambda: "peripheral", None)
        adv.properties["ServiceUUIDs"] = ("as", lambda su=su: [su], None)
        lname = self.local_name
        adv.properties["LocalName"] = ("s", lambda lname=lname: lname, None)
        adv.properties["Discoverable"] = ("b", lambda: True, None)
        adv.methods["Release"] = ("", "", lambda: None)

    def start(self) -> None:
        self._build_objects()
        conn = DBusConnection(name_hint="ble-gatt")
        self.obj_server.attach(conn)
        self.conn = conn
        conn.connect(timeout=10.0)

        # Ensure adapter powered (do not touch discoverable adapter setting permanently).
        try:
            conn.call(
                "org.bluez",
                self.adapter,
                PROPS_IFACE,
                "Set",
                "ssv",
                ["org.bluez.Adapter1", "Powered", ("b", True)],
                timeout=5.0,
            )
        except Exception:
            pass

        conn.call(
            "org.bluez",
            self.adapter,
            LE_ADVERTISING_MANAGER_IFACE,
            "RegisterAdvertisement",
            "oa{sv}",
            [self.adv_path, {}],
            timeout=15.0,
        )
        try:
            conn.call(
                "org.bluez",
                self.adapter,
                GATT_MANAGER_IFACE,
                "RegisterApplication",
                "oa{sv}",
                [self.app_root, {}],
                timeout=15.0,
            )
        except Exception:
            try:
                conn.call(
                    "org.bluez",
                    self.adapter,
                    LE_ADVERTISING_MANAGER_IFACE,
                    "UnregisterAdvertisement",
                    "o",
                    [self.adv_path],
                    timeout=5.0,
                )
            except Exception:
                pass
            raise
        self._registered = True

    def notify(self, key: str, data: bytes) -> None:
        if not self._registered or self.conn is None:
            return
        raw = bytes(data)
        self._values[key] = raw
        cpath = self._char_paths.get(key)
        if not cpath:
            return
        try:
            self.obj_server.emit_properties_changed(
                cpath,
                GATT_CHAR_IFACE,
                {"Value": ("ay", raw)},
            )
        except Exception:
            pass

    def set_cached_value(self, key: str, data: bytes) -> None:
        self._values[key] = bytes(data)

    def stop(self) -> None:
        if self.conn is not None:
            if self._registered:
                try:
                    self.conn.call(
                        "org.bluez",
                        self.adapter,
                        GATT_MANAGER_IFACE,
                        "UnregisterApplication",
                        "o",
                        [self.app_root],
                        timeout=5.0,
                    )
                except Exception:
                    pass
                try:
                    self.conn.call(
                        "org.bluez",
                        self.adapter,
                        LE_ADVERTISING_MANAGER_IFACE,
                        "UnregisterAdvertisement",
                        "o",
                        [self.adv_path],
                        timeout=5.0,
                    )
                except Exception:
                    pass
            self.conn.close()
        self._registered = False
