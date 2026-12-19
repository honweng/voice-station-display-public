import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest import mock

from display_service import SpeechReceiver


class SpeechReceiverTests(unittest.TestCase):
    def test_private_socket_expiry_and_invalid_messages(self):
        with tempfile.TemporaryDirectory() as runtime:
            (Path(runtime) / "voice-station-display").mkdir(mode=0o700)
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime}):
                receiver = SpeechReceiver()
            try:
                self.assertEqual(receiver.path.stat().st_mode & 0o777, 0o600)
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                    for message in (b"bad json", b"{}", b'{"speakingUntil":9999}',
                                    json.dumps({"speakingUntil": 110}).encode()):
                        sender.sendto(message, str(receiver.path))
                    self.assertTrue(receiver.speaking(100))
                    self.assertFalse(receiver.speaking(110))
                    sender.sendto(b'{"speakingUntil":120}', str(receiver.path))
                    sender.sendto(b'{"speakingUntil":0}', str(receiver.path))
                    self.assertFalse(receiver.speaking(111))
            finally:
                receiver.close()
            self.assertFalse(receiver.path.exists())


if __name__ == "__main__":
    unittest.main()
