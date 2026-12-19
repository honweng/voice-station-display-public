import base64
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import queue
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import wave

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("native_duplex", ROOT / "native-duplex.py")
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


class NativeDuplexTests(unittest.TestCase):
    def test_failed_startup_closes_each_relay(self):
        relays = []

        def make_relay():
            relay = SimpleNamespace(reader=SimpleNamespace(read=mock.Mock(side_effect=EOFError())),
                                    close=mock.Mock())
            relays.append(relay)
            return relay

        helper = SimpleNamespace(PersistentTalkRelay=make_relay, status=mock.Mock())
        cancelled = mock.Mock()
        cancelled.is_set.return_value = False
        cancelled.wait.return_value = False
        with self.assertRaisesRegex(RuntimeError, "failed after two attempts"):
            native.open_ready_relay(helper, cancelled)
        self.assertEqual(len(relays), 2)
        for relay in relays:
            relay.close.assert_called_once()

    def test_fake_relay_reply_and_shutdown(self):
        messages = queue.Queue()
        for event in (
            {"type": "transcript.done"},
            {"type": "output.audio.delta", "audioBase64": base64.b64encode(b"\x01\x00" * 240).decode()},
            {"type": "output.text.done", "text": "Hello"},
            {"type": "turn.ended"},
        ):
            messages.put(json.dumps({"type": "talk.event", "payload": {"talkEvent": event, **event}}))

        def read(timeout):
            try:
                return messages.get(timeout=min(timeout, 0.02))
            except queue.Empty:
                raise TimeoutError

        relay = SimpleNamespace(reader=SimpleNamespace(read=read), process=object(), close=mock.Mock())
        class FakePlayer:
            SILENCE_DBFS = -55
            finish = mock.Mock()

            def __init__(self, device):
                self.interrupted = False
                self.process = SimpleNamespace(stdin=mock.Mock())
                self.chunks = queue.Queue()

            def write(self, pcm):
                self.chunks.put(pcm)
                self.chunks.put(None)
                self._write_audio()

        player = FakePlayer
        signal = mock.Mock()
        helper = SimpleNamespace(status=mock.Mock(), pcm_level=lambda pcm: (-10, 1),
                                 TALK_RATE=24000, ReplyAudioPlayer=FakePlayer,
                                 prepare_live_pcm_frame=lambda raw, gain: raw, send_line=mock.Mock())
        with tempfile.TemporaryDirectory() as directory:
            wav = Path(directory) / "input.wav"
            with wave.open(str(wav), "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                f.writeframes(bytes(3200))
            argv = ["native-duplex", "--project", directory, "--input-wav", str(wav), "--test-seconds", "0.6"]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(native, "load_helper", return_value=helper), \
                    mock.patch.object(native, "open_ready_relay", return_value=relay), \
                    mock.patch.object(native, "DisplaySpeechSignal", return_value=signal), \
                    contextlib.redirect_stdout(io.StringIO()):
                native.main()
        signal.audio.assert_called_once_with(480, helper.TALK_RATE)
        player.finish.assert_called_once()
        relay.close.assert_called_once()
        signal.close.assert_called_once()
        helper.send_line.assert_called()


if __name__ == "__main__":
    unittest.main()
