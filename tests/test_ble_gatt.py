from __future__ import annotations

import unittest

from board.src.ble_gatt import (
    ERR_UNKNOWN_METHOD,
    DBusError,
    F_INTERFACE,
    F_MEMBER,
    F_PATH,
    F_REPLY_SERIAL,
    F_SENDER,
    F_SIGNATURE,
    MSG_METHOD_CALL,
    MSG_METHOD_RETURN,
    pack_message,
    parse_signature,
    unpack_frame,
    unwrap_options,
)


class DBusWireCodecTests(unittest.TestCase):
    def roundtrip(self, sig: str, args: list):
        frame = pack_message(
            MSG_METHOD_CALL,
            42,
            {
                F_PATH: ("o", "/com/example/svc"),
                F_INTERFACE: ("s", "org.example.Iface"),
                F_MEMBER: ("s", "DoThing"),
                F_SIGNATURE: ("g", sig),
            },
            sig,
            args,
        )
        self.assertEqual(frame[0], ord("l"))
        self.assertEqual(frame[1], MSG_METHOD_CALL)
        msg = unpack_frame(frame)
        self.assertEqual(msg["serial"], 42)
        self.assertEqual(msg["body_sig"], sig)
        self.assertEqual(msg["fields"][F_INTERFACE], ("s", "org.example.Iface"))
        return msg["args"]

    def test_basic_and_string_types(self):
        sig = "y" + "b" + "u" + "d" + "s" + "o" + "g"
        got = self.roundtrip(sig, [7, True, 123456, 1.25, "hello", "/org/bluez/hci0", "uint8"])
        self.assertEqual(got, [7, True, 123456, 1.25, "hello", "/org/bluez/hci0", "uint8"])

    def test_utf8_strings_and_object_paths(self):
        got = self.roundtrip("ssoo", ["中文台标-客厅", "", "/a/b_c0", "/"])
        self.assertEqual(got, ["中文台标-客厅", "", "/a/b_c0", "/"])

    def test_arrays_and_variants(self):
        sig = "ay" + "as" + "v"
        got = self.roundtrip(sig, [b"\x01\x02\x03", ["notify", "read"], ("u", 99)])
        self.assertEqual(got[0], b"\x01\x02\x03")
        self.assertEqual(got[1], ["notify", "read"])
        self.assertEqual(got[2], ("u", 99))

    def test_empty_dict_sv_alignment(self):
        got = self.roundtrip("a{sv}a{sv}u", [{}, {}, 77])
        self.assertEqual(got[0], {})
        self.assertEqual(got[1], {})
        self.assertEqual(got[2], 77)

    def test_get_managed_objects_structure(self):
        gmo = {
            "/com/pineameter/ble_maint/service0": {
                "org.bluez.GattService1": {
                    "UUID": ("s", "6d500001-5a3c-4f8e-9b21-7c2e8a41f001"),
                    "Primary": ("b", True),
                }
            },
            "/com/pineameter/ble_maint/service0/char0": {
                "org.bluez.GattCharacteristic1": {
                    "UUID": ("s", "6d50fff1-5a3c-4f8e-9b21-7c2e8a41f001"),
                    "Service": ("o", "/com/pineameter/ble_maint/service0"),
                    "Flags": ("as", ["read", "notify"]),
                    "Value": ("ay", b'{"hello":true}'),
                    "Notifying": ("b", False),
                }
            },
        }
        got = self.roundtrip("a{oa{sa{sv}}}", [gmo])[0]
        self.assertEqual(
            got["/com/pineameter/ble_maint/service0"]["org.bluez.GattService1"]["Primary"],
            ("b", True),
        )
        self.assertEqual(
            got["/com/pineameter/ble_maint/service0/char0"]["org.bluez.GattCharacteristic1"]["Value"],
            ("ay", b'{"hello":true}'),
        )
        self.assertEqual(
            got["/com/pineameter/ble_maint/service0/char0"]["org.bluez.GattCharacteristic1"]["Flags"],
            ("as", ["read", "notify"]),
        )

    def test_properties_get_reply_and_options_unwrap(self):
        frame = pack_message(
            MSG_METHOD_RETURN,
            99,
            {F_REPLY_SERIAL: ("u", 42), F_SIGNATURE: ("g", "a{sv}")},
            "a{sv}",
            [{"offset": ("u", 12), "mtu": ("u", 185), "op": ("s", "write")}],
        )
        msg = unpack_frame(frame)
        opts = unwrap_options(msg["args"][0])
        self.assertEqual(opts, {"offset": 12, "mtu": 185, "op": "write"})

    def test_bad_signature_raises(self):
        with self.assertRaises(ValueError):
            parse_signature("(y")
        with self.assertRaises(ValueError):
            parse_signature("z")


if __name__ == "__main__":
    unittest.main()
