import json
from pathlib import Path
import tempfile
import unittest

from display_service import BridgeDisplayLifecycle, BridgeStateTail


class BridgeSleepTests(unittest.TestCase):
    def test_thinking_then_answer_then_sleep(self):
        state = BridgeDisplayLifecycle()
        state.consume(["listening", "thinking"], 10)
        self.assertEqual(state.override("conversation", 12, 300), ("thinking", 2))
        state.consume(["answer_ready"], 20)
        self.assertIsNone(state.override("conversation", 20, 300))
        state.consume(["sleep"], 21)
        self.assertEqual(state.override("ready", 21, 300)[0], "sleep")

    def test_sleep_is_immediate_even_while_cue_runs(self):
        state = BridgeDisplayLifecycle()
        state.consume(["listening"], 10)
        self.assertEqual(state.override("starting", 11, 300)[0], "awake")
        state.consume(["sleep"], 20)
        self.assertEqual(state.override("starting", 20, 300), ("sleep", 0))
        self.assertEqual(state.override("ready", 319, 300)[0], "sleep")
        self.assertEqual(state.override("ready", 320, 300)[0], "deep_sleep")
        state.consume(["listening"], 321)
        self.assertEqual(state.override("ready", 321, 300)[0], "awake")

    def test_tail_ignores_old_and_partial_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bridge.log"
            event = json.dumps({"version": 1, "source": "voice-bridge", "state": "sleep"}).encode()
            path.write_bytes(event + b"\n")
            tail = BridgeStateTail(path)
            try:
                self.assertEqual(tail.poll(), [])
                with path.open("ab") as out:
                    out.write(event[:12])
                self.assertEqual(tail.poll(), [])
                with path.open("ab") as out:
                    out.write(event[12:] + b"\n")
                self.assertEqual(tail.poll(), ["sleep"])
            finally:
                tail.close()


if __name__ == "__main__":
    unittest.main()
