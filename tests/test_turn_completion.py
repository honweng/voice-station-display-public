import importlib.util
import contextlib
import io
import json
from pathlib import Path
import queue
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import wave

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("native_duplex", ROOT / "native-duplex.py")
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


class TurnCompletionTests(unittest.TestCase):
    def test_text_alone_does_not_complete_turn(self):
        self.assertFalse(native.direct_turn_complete(10, 0))

    def test_previous_turn_end_does_not_complete_new_segment(self):
        self.assertFalse(native.direct_turn_complete(20, 10))

    def test_gateway_end_after_text_completes_turn(self):
        self.assertTrue(native.direct_turn_complete(10, 11))
        self.assertFalse(native.direct_turn_complete(0, 11))

    def test_gateway_audio_done_after_text_completes_direct_reply(self):
        self.assertTrue(native.direct_turn_complete(10, 0, 11))
        self.assertFalse(native.direct_turn_complete(20, 0, 11))

    def test_direct_fallback_requires_settled_nonempty_text(self):
        self.assertFalse(native.direct_reply_settled(0, 0, 0, 100))
        self.assertFalse(native.direct_reply_settled(10, 0, 0, 12.9))
        self.assertTrue(native.direct_reply_settled(10, 0, 0, 13))

    def test_later_text_segment_requires_its_own_completion(self):
        events = queue.Queue()
        for event in (
            {"type": "transcript.done"},
            {"type": "output.text.done", "text": "First answer"},
            {"type": "output.audio.done"},
            {"type": "output.text.done", "text": "More information"},
        ):
            events.put(json.dumps({"type": "talk.event", "payload": {"talkEvent": event, **event}}))

        def read(timeout):
            try:
                return events.get(timeout=min(timeout, 0.02))
            except queue.Empty:
                raise TimeoutError

        relay = SimpleNamespace(reader=SimpleNamespace(read=read), process=object(), close=mock.Mock())
        helper = SimpleNamespace(status=mock.Mock(), ReplyAudioPlayer=type("Player", (), {}),
                                 pcm_level=lambda raw: (-60, 0),
                                 prepare_live_pcm_frame=lambda raw, gain: raw, send_line=mock.Mock())
        with tempfile.TemporaryDirectory() as directory:
            wav = Path(directory) / "input.wav"
            with wave.open(str(wav), "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                f.writeframes(bytes(3200))
            argv = ["native", "--project", directory, "--input-wav", str(wav),
                    "--no-playback", "--test-seconds", "0.6"]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(native, "load_helper", return_value=helper), \
                    mock.patch.object(native, "open_ready_relay", return_value=relay), \
                    mock.patch.object(native, "DIRECT_SETTLE_SECONDS", 0.05), \
                    contextlib.redirect_stdout(io.StringIO()):
                native.main()
        stages = [call.args[0] for call in helper.status.call_args_list]
        self.assertEqual(stages.count("native_spoken_segment_complete"), 2)
        completions = [call.kwargs["completionSource"] for call in helper.status.call_args_list
                       if call.args[0] == "native_spoken_answer_complete"]
        self.assertEqual(completions, ["gateway", "direct_text_fallback"])


if __name__ == "__main__":
    unittest.main()
