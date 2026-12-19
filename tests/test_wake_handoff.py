import base64
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parent.parent


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class WakeBridgeHandoffTests(unittest.TestCase):
    def test_legacy_capture_is_ignored_and_not_printed_as_state(self):
        bridge = load_module("wake_bridge", "wake-bridge.py")
        pcm = b"\x02\x03" * 1600
        wake = {"version": 1, "seq": 1, "state": "listening", "source": "voice-wake"}
        capture = {"type": "wakeCapture", "sampleRateHz": 16000,
                   "audioBase64": base64.b64encode(pcm).decode("ascii")}
        output = io.StringIO()
        with mock.patch.object(bridge, "play_sound") as play, contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()):
            woke, seq = bridge.forward(
                io.StringIO(json.dumps(capture) + "\n" + json.dumps(wake) + "\n"),
                "mock-device", None, 0, play_open_sound=False,
            )
        self.assertTrue(woke)
        self.assertEqual(seq, 1)
        play.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["state"], "listening")
        self.assertNotIn("audioBase64", output.getvalue())
        self.assertNotIn(base64.b64encode(pcm).decode("ascii"), output.getvalue())


class WakeDetectorCaptureTests(unittest.TestCase):
    def test_spotter_receives_configurable_threshold(self):
        detector = load_module("wake_station_threshold", "wake-word-detector.py")
        with mock.patch.object(detector.sherpa_onnx, "KeywordSpotter", return_value=object()) as factory:
            detector.spotter(0.25, 1.50)
        self.assertEqual(factory.call_args.kwargs["keywords_threshold"], 0.25)
        self.assertEqual(factory.call_args.kwargs["keywords_score"], 1.50)

    def test_captures_only_frames_after_wake_event(self):
        detector = load_module("wake_station", "wake-word-detector.py")
        wake_frame = b"\x01\x00" * (detector.CHUNK_BYTES // 2)
        post_frames = [bytes([i, 0]) * (detector.CHUNK_BYTES // 2) for i in range(1, 11)]

        class Stream:
            def accept_waveform(self, rate, samples):
                self.ready = True
                self.result = ""

        class Kws:
            def create_stream(self):
                return Stream()

            def is_ready(self, stream):
                return stream.ready

            def decode_stream(self, stream):
                stream.ready = False
                if not wake_sent:
                    stream.result = "wake"

            def get_result(self, stream):
                nonlocal wake_sent
                if stream.result:
                    wake_sent = True
                result = stream.result
                stream.result = ""
                return result

            def reset_stream(self, stream):
                pass

        class Process:
            def __init__(self):
                self.stdout = io.BytesIO(wake_frame + b"".join(post_frames))

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.stdout.close()

            def terminate(self):
                pass

            def poll(self):
                return None

            def wait(self, timeout):
                return -15

        wake_sent = False
        output = io.StringIO()
        with mock.patch.object(detector.subprocess, "Popen", return_value=Process()), \
                contextlib.redirect_stdout(output):
            detector.from_device(Kws(), "mock-device", capture_seconds=1.0)

        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(rows[0]["state"], "listening")
        self.assertEqual(rows[1]["type"], "wakeCapture")
        self.assertEqual(base64.b64decode(rows[1]["audioBase64"]), b"".join(post_frames))


if __name__ == "__main__":
    unittest.main()
