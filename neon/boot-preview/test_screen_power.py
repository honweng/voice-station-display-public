import unittest
from display_service import ScreenPowerPolicy


class ScreenPowerTests(unittest.TestCase):
    def test_off_after_thirty_minutes_of_deep_sleep(self):
        power = ScreenPowerPolicy()
        self.assertIsNone(power.update("sleep", 0))
        self.assertIsNone(power.update("deep_sleep", 300))
        self.assertIsNone(power.update("deep_sleep", 2099))
        self.assertEqual(power.update("deep_sleep", 2100), "off")
        self.assertTrue(power.off)
        self.assertIsNone(power.update("deep_sleep", 2200))
        self.assertIsNone(power.update("starting", 2201))
        self.assertEqual(power.update("awake", 2202), "on")
        self.assertFalse(power.off)

    def test_interaction_resets_timeout(self):
        power = ScreenPowerPolicy(10)
        power.update("deep_sleep", 0)
        power.update("thinking", 9)
        power.update("deep_sleep", 20)
        self.assertIsNone(power.update("deep_sleep", 29))
        self.assertEqual(power.update("deep_sleep", 30), "off")
        self.assertEqual(power.update("speaking", 31), "on")


if __name__ == "__main__":
    unittest.main()
