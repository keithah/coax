"""app.mdns: the _coax._tcp.local mDNS responder packet (no network)."""
import struct
import unittest
from unittest import mock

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
        self.assertEqual((flags, qd, an), (0x8400, 1, 4))     # the question comes back with the answers
        self.assertIn(b"\x05_coax\x04_tcp\x05local", packet)
        self.assertIn(b"url=http://192.168.1.5:7780", packet)
        self.assertIn(b"path=/pvr/v1", packet)
        self.assertIn(b"\xc0\xa8\x01\x05", packet)   # A record 192.168.1.5

    def test_txt_carries_the_client_api_and_server_id(self):
        sid = "0b7a3c1e-5d2f-4a8b-9c6d-1e2f3a4b5c6d"
        packet = mdns.reply(self.cfg, _query("_coax._tcp.local"), "192.168.1.5", server_id=sid)
        for entry in ("url=http://192.168.1.5:7780", "path=/pvr/v1", "client=/client/v1", "id=" + sid,
                      "name=" + mdns._instance(), "version=1"):
            self.assertIn(bytes([len(entry)]) + entry.encode(), packet)

    def test_the_longest_answer_fits_one_frame(self):
        cfg = {"server": {"base_url": "http://" + "a" * 239 + ":7780"}}   # the longest url TXT can carry
        with mock.patch.object(mdns.socket, "gethostname", return_value="h" * 63):
            packet = mdns.reply(cfg, _query("_coax._tcp.local"), "192.168.1.5", server_id="x" * 36)
        self.assertIn(b"url=http://aaa", packet)
        self.assertLessEqual(len(packet), 1472)   # one Ethernet frame of UDP, no fragments

    def test_the_responder_sends_the_server_id(self):
        sock = mock.Mock()
        sock.recvfrom.side_effect = [(_query("_coax._tcp.local"), ("192.168.1.9", 40000)), KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            mdns.serve(sock, lambda: self.cfg, server_id="the-id")
        self.assertIn(b"id=the-id", sock.sendto.call_args[0][0])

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
        self.assertEqual((qd, an), (1, 1))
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

    def test_base_url_is_what_is_advertised(self):
        # coax always has a Base URL, and it is the address that reaches it: a Docker bridge card's own address
        # (172.17.0.2) is not. The A record and the TXT url both name the Base URL's host.
        packet = mdns.reply(self.cfg, _query("_coax._tcp.local"), "172.17.0.2")
        self.assertIsNotNone(packet)
        self.assertIn(b"url=http://192.168.1.5:7780", packet)
        self.assertIn(b"\xc0\xa8\x01\x05", packet)          # A record 192.168.1.5
        self.assertIn(struct.pack(">H", mdns.TYPE_A), packet)
        self.assertNotIn(struct.pack(">H", 28), packet)        # never AAAA: coax serves HTTP on IPv4
        # A Base URL that is a name still goes in the url; the address record falls back to the querying card.
        named = {"server": {"base_url": "https://coax.example.com", "port": 7780}}
        packet = mdns.reply(named, _query("_coax._tcp.local"), "10.0.0.9")
        self.assertIn(b"url=https://coax.example.com", packet)
        self.assertIn(b"\x0a\x00\x00\x09", packet)
        # An address coax cannot put in a record at all leaves no answer rather than a broken one.
        self.assertIsNone(mdns.reply(self.cfg, _query("_coax._tcp.local"), ""))
        self.assertIsNone(mdns.reply({"server": {}}, _query("_coax._tcp.local"), "not-an-ip"))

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

    def test_a_legacy_query_gets_its_id_and_question_back_plain(self):
        # RFC 6762 6.7: a query from another port is answered to that port with its own id, its question, and no
        # cache-flush bits. A query from the mDNS port keeps id 0 and may replace a cached copy.
        legacy = struct.pack(">HHHHHH", 0x1234, 0, 1, 0, 0, 0) + _name("_coax._tcp.local") + struct.pack(">HH", mdns.TYPE_PTR, 1)
        packet = mdns.reply(self.cfg, legacy, "192.168.1.5", cache_flush=False)
        qid, _flags, qd, an, _, _ = struct.unpack(">HHHHHH", packet[:12])
        self.assertEqual((qid, qd, an), (0x1234, 1, 4))
        self.assertIn(packet[12:12 + len(_name("_coax._tcp.local")) + 4], packet)
        self.assertNotIn(struct.pack(">H", mdns.CACHE_FLUSH), packet)
        # A query from the mDNS port keeps id 0 (mDNS never sets one): the records may replace a cached copy.
        packet = mdns.reply(self.cfg, _query("_coax._tcp.local"), "192.168.1.5")
        self.assertEqual(struct.unpack(">H", packet[:2])[0], 0)
        self.assertIn(struct.pack(">H", mdns.CACHE_FLUSH), packet)


if __name__ == "__main__":
    unittest.main()
