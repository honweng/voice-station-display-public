import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("native_duplex", ROOT / "native-duplex.py")
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


class CaptureCleanupTests(unittest.TestCase):
    def test_reaps_process_and_closes_pipes(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        native.close_capture_process(process)
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdout.closed)
        self.assertTrue(process.stderr.closed)

    def test_accepts_missing_capture(self):
        native.close_capture_process(None)


if __name__ == "__main__":
    unittest.main()
