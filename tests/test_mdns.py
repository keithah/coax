"""app.mdns: the _coax._tcp.local mDNS responder packet (no network)."""
import struct
import unittest

from app import mdns


def _name(text):
    out = b""
    for label in text.split("."):
        out += bytes([len(label)]) + label.encode()
    return out + b"\0"


def _query(name, qtype=mdns.TYPE_PTR):
    return struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0) + _name(name) + struct.pack(">HH", qtype, 1)


class MdnsTest(unittest.TestCase):
    def setUp(self):
        self.cfg = {"server": {"base_url": "http://192.168.1.5:7780", "port": 7780}}

    def test_answers_coax_service(self):
        packet = mdns.reply(self.cfg, _query("_coax._tcp.local"), "192.168.1.5")
        self.assertIsNotNone(packet)
        _, flags, qd, an, _, _ = struct.unpack(">HHHHHH", packet[:12])
        self.assertEqual((flags, qd, an), (0x8400, 0, 4))
        self.assertIn(b"\x05_coax\x04_tcp\x05local", packet)
        self.assertIn(b"url=http://192.168.1.5:7780", packet)
        self.assertIn(b"path=/pvr/v1", packet)
        self.assertIn(b"\xc0\xa8\x01\x05", packet)   # A record 192.168.1.5

    def test_any_query_and_wrong_queries(self):
        self.assertIsNotNone(mdns.reply(self.cfg, _query("_coax._tcp.local", mdns.TYPE_ANY), "10.0.0.2"))
        self.assertIsNone(mdns.reply(self.cfg, _query("_other._tcp.local"), "192.168.1.5"))
        self.assertIsNone(mdns.reply(self.cfg, _query("_coax._tcp.local", mdns.TYPE_SRV), "192.168.1.5"))
        self.assertIsNone(mdns.reply(self.cfg, b"short", "192.168.1.5"))

    def test_port_from_server_or_base_url(self):
        cfg = {"server": {"base_url": "", "port": 9000}}
        self.assertIn(b"url=http://10.0.0.2:9000", mdns.reply(cfg, _query("_coax._tcp.local"), "10.0.0.2"))


if __name__ == "__main__":
    unittest.main()
