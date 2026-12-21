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

    def test_service_enumeration_and_instance_queries(self):
        # _services._dns-sd._udp.local PTR lists the service type.
        packet = mdns.reply(self.cfg, _query("_services._dns-sd._udp.local"), "192.168.1.5")
        self.assertIsNotNone(packet)
        _, _, qd, an, _, _ = struct.unpack(">HHHHHH", packet[:12])
        self.assertEqual((qd, an), (0, 1))
        self.assertIn(b"_coax\x04_tcp", packet)

        # The instance answers SRV queries (and its host answers A queries).
        instance = "Coax %s._coax._tcp.local" % mdns._label(mdns.socket.gethostname())
        packet = mdns.reply(self.cfg, _query(instance, mdns.TYPE_SRV), "192.168.1.5")
        self.assertIsNotNone(packet)
        _, _, _, an, _, _ = struct.unpack(">HHHHHH", packet[:12])
        self.assertEqual(an, 2)   # SRV + TXT
        self.assertIn(struct.pack(">H", mdns.TYPE_SRV), packet)
        host = "coax-%08x.local" % (mdns.zlib.crc32(instance.encode("utf-8")) & 0xFFFFFFFF)
        packet = mdns.reply(self.cfg, _query(host, mdns.TYPE_A), "192.168.1.5")
        self.assertIsNotNone(packet)
        _, _, _, an, _, _ = struct.unpack(">HHHHHH", packet[:12])
        self.assertEqual(an, 1)

    def test_ipv6_address_gets_aaaa_and_bracketed_url(self):
        packet = mdns.reply(self.cfg, _query("_coax._tcp.local"), "fd00::5")
        self.assertIsNotNone(packet)
        self.assertIn(b"url=http://[fd00::5]:7780", packet)
        self.assertIn(struct.pack(">H", mdns.TYPE_AAAA), packet)
        self.assertIsNone(mdns.reply(self.cfg, _query("_coax._tcp.local"), "not-an-ip"))

    def test_compression_pointer_loop_is_rejected(self):
        # A question name made of a compression pointer to itself must not recurse or hang.
        loop = struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0) + b"\xc0\x0c" + struct.pack(">HH", mdns.TYPE_PTR, 1)
        self.assertIsNone(mdns.reply(self.cfg, loop, "192.168.1.5"))
        self.assertEqual(mdns.query_names(loop), [])
        # A pointer beyond the packet is rejected too.
        bad = struct.pack(">HHHHHH", 0, 0, 1, 0, 0, 0) + b"\xc0\xff" + struct.pack(">HH", mdns.TYPE_PTR, 1)
        self.assertEqual(mdns.query_names(bad), [])

    def test_port_from_server_or_base_url(self):
        cfg = {"server": {"base_url": "", "port": 9000}}
        self.assertIn(b"url=http://10.0.0.2:9000", mdns.reply(cfg, _query("_coax._tcp.local"), "10.0.0.2"))


if __name__ == "__main__":
    unittest.main()
