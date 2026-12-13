import unittest

from app.guide import events
from app.sports import common


class CommonTest(unittest.TestCase):
    """The old event code uses app.sports.common's own objects, never copies, until it is retired."""

    def test_events_reexports_the_same_objects(self):
        for name in ("CARD_PART", "CLOCK_NEAR", "GENERIC_HOURS", "OVERTIME", "ZONES", "_CARD_PART", "_SIDES", "_STOP",
                     "_key", "_same_team", "_zone"):
            self.assertIs(getattr(events, name), getattr(common, name), name)


if __name__ == "__main__":
    unittest.main()
