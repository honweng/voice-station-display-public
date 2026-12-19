import unittest
from display_service import BootLifecycle


class BootLifecycleTests(unittest.TestCase):
    def test_waits_for_ready(self):
        life = BootLifecycle()
        self.assertEqual(life.update("starting", 0)[0], "starting")
        self.assertEqual(life.update("starting", 600)[0], "starting")
        self.assertEqual(life.update("ready", 601)[0], "awake")
        self.assertEqual(life.update("ready", 630)[0], "awake")
        self.assertEqual(life.update("ready", 631)[0], "sleep")
        self.assertEqual(life.update("ready", 901)[0], "deep_sleep")

    def test_conversation_resets_idle(self):
        life = BootLifecycle()
        life.update("ready", 0)
        self.assertEqual(life.update("ready", 301)[0], "deep_sleep")
        self.assertEqual(life.update("conversation", 302)[0], "awake")
        self.assertEqual(life.update("ready", 350)[0], "awake")
        self.assertEqual(life.update("ready", 380)[0], "sleep")

    def test_loss_of_listener_returns_to_starting(self):
        life = BootLifecycle()
        life.update("ready", 0)
        self.assertEqual(life.update("starting", 400)[0], "starting")
        self.assertEqual(life.update("ready", 500)[0], "awake")


if __name__ == "__main__":
    unittest.main()
