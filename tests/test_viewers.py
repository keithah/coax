"""Status viewers: the host name and, for a public address, the place behind each viewer's address."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import viewers  # noqa: E402


class ViewerTests(unittest.TestCase):
    def setUp(self):
        viewers._known.clear()
        viewers._busy.clear()

    def test_describe_never_waits_and_answers_once_resolved(self):
        started = []
        self.assertEqual(viewers.describe("192.168.1.20", start=started.append), {})
        self.assertEqual(started, ["192.168.1.20"])
        # a second poll while the lookup runs starts no second lookup
        self.assertEqual(viewers.describe("192.168.1.20", start=started.append), {})
        self.assertEqual(started, ["192.168.1.20"])
        with mock.patch.object(viewers.socket, "gethostbyaddr", return_value=("appletv.lan", [], [])), \
                mock.patch.object(viewers.egress, "locate_ip") as locate:
            viewers.resolve("192.168.1.20")
        locate.assert_not_called()          # a LAN address has no place
        self.assertEqual(viewers.describe("192.168.1.20", start=started.append),
                         {"host": "appletv.lan", "location": None})
        self.assertEqual(started, ["192.168.1.20"])

    def test_a_public_address_gets_its_place(self):
        place = {"ip": "8.8.8.8", "city": "Mountain View", "region": "California", "country": "US", "org": "AS15169"}
        with mock.patch.object(viewers.socket, "gethostbyaddr", return_value=("dns.google", [], [])), \
                mock.patch.object(viewers.egress, "locate_ip", return_value=place):
            got = viewers.resolve("8.8.8.8")
        self.assertEqual(got, {"host": "dns.google",
                               "location": {"city": "Mountain View", "region": "California", "country": "US"}})

    def test_failed_lookups_leave_blanks_and_free_the_address(self):
        with mock.patch.object(viewers.socket, "gethostbyaddr", side_effect=OSError("no PTR")), \
                mock.patch.object(viewers.egress, "locate_ip", return_value=None):
            got = viewers.resolve("8.8.4.4")
        self.assertEqual(got, {"host": None, "location": None})
        self.assertNotIn("8.8.4.4", viewers._busy)

    def test_a_mapped_ipv6_address_is_read_as_ipv4(self):
        with mock.patch.object(viewers.socket, "gethostbyaddr", side_effect=OSError), \
                mock.patch.object(viewers.egress, "locate_ip", return_value={"city": "X", "country": "US"}) as locate:
            viewers.resolve("::ffff:8.8.8.8")
        locate.assert_called_once_with("8.8.8.8")

    def test_no_address_is_no_lookup(self):
        started = []
        self.assertEqual(viewers.describe("", start=started.append), {})
        self.assertEqual(viewers.describe(None, start=started.append), {})
        self.assertEqual(started, [])


if __name__ == "__main__":
    unittest.main()
