import base64
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import wave

from realtime_audio_events import TalkAudioEventStream


def event(event_type, audio=b""):
    payload = {"talkEvent": {"type": event_type}}
    if audio:
        payload["audioBase64"] = base64.b64encode(audio).decode("ascii")
    return {"type": "talk.event", "payload": payload}


def capture_module():
    project_dir = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location(
        "realtime_capture", project_dir / "realtime-capture.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TalkAudioEventStreamTests(unittest.TestCase):
    def test_audio_delta_is_available_before_completion(self):
        stream = TalkAudioEventStream(max_reply_bytes=64)
        event_type, chunk = stream.feed(event("output.audio.delta", b"pcm"))
        self.assertEqual(event_type, "output.audio.delta")
        self.assertEqual(chunk, b"pcm")
        self.assertFalse(stream.done)
        self.assertEqual(stream.audio, b"pcm")

    def test_turn_ended_finishes_after_audio_without_audio_done(self):
        stream = TalkAudioEventStream(max_reply_bytes=64)
        stream.feed(event("output.audio.delta", b"pcm"))
        event_type, chunk = stream.feed(event("turn.ended"))
        self.assertEqual(event_type, "turn.ended")
        self.assertEqual(chunk, b"")
        self.assertTrue(stream.done)
        self.assertEqual(stream.terminal_event, "turn.ended")

    def test_turn_ended_without_audio_is_still_terminal(self):
        stream = TalkAudioEventStream(max_reply_bytes=64)
        stream.feed(event("turn.ended"))
        self.assertTrue(stream.done)
        self.assertEqual(stream.audio, b"")

    def test_relay_audio_done_finishes_without_nested_talk_event(self):
        stream = TalkAudioEventStream(max_reply_bytes=64)
        stream.feed(event("output.audio.delta", b"pcm"))
        event_type, chunk = stream.feed({
            "type": "talk.event",
            "payload": {"type": "audioDone"},
        })
        self.assertEqual(event_type, "audioDone")
        self.assertEqual(chunk, b"")
        self.assertTrue(stream.done)
        self.assertEqual(stream.terminal_event, "audioDone")
        self.assertEqual(stream.audio, b"pcm")

    def test_output_text_done_marks_spoken_transcript_final(self):
        stream = TalkAudioEventStream(max_reply_bytes=64)
        stream.feed(event("output.audio.delta", b"pcm"))
        event_type, chunk = stream.feed({
            "type": "talk.event",
            "payload": {"talkEvent": {"type": "output.text.done", "text": "Hello there."}},
        })
        self.assertEqual(event_type, "output.text.done")
        self.assertEqual(chunk, b"")
        self.assertTrue(stream.text_done)
        self.assertFalse(stream.done)
        self.assertEqual(stream.audio, b"pcm")
        self.assertEqual(stream.assistant_text, "Hello there.")

    def test_output_text_deltas_accumulate_and_final_text_replaces_them(self):
        stream = TalkAudioEventStream(max_reply_bytes=64)
        stream.feed({"type": "talk.event", "payload": {
            "talkEvent": {"type": "output.text.delta", "delta": "Hello "}}})
        stream.feed({"type": "talk.event", "payload": {
            "talkEvent": {"type": "output.text.delta", "delta": "there"}}})
        stream.feed({"type": "talk.event", "payload": {
            "talkEvent": {"type": "output.text.done", "text": "Hello there."}}})
        self.assertEqual(stream.assistant_text, "Hello there.")
        self.assertTrue(stream.text_done)

    def test_input_transcript_is_counted_without_logging_text(self):
        stream = TalkAudioEventStream(max_reply_bytes=64)
        stream.feed({"type": "talk.event", "payload": {
            "talkEvent": {"type": "transcript.delta", "delta": "what is "}}})
        stream.feed({"type": "talk.event", "payload": {
            "talkEvent": {"type": "transcript.done", "text": "what is two plus two"}}})
        self.assertEqual(stream.input_transcript, "what is two plus two")

    def test_unrelated_message_does_not_add_audio_or_finish(self):
        stream = TalkAudioEventStream(max_reply_bytes=64)
        self.assertEqual(stream.feed({"type": "audioAccepted"}), (None, b""))
        self.assertFalse(stream.done)
        self.assertEqual(stream.audio, b"")


class ReplyAudioPlayerTests(unittest.TestCase):
    def test_streams_delta_before_finish_event(self):
        module = capture_module()

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_aplay = fake_bin / "aplay"
            fake_aplay.write_text("#!/bin/sh\ncat > \"$MOCK_APLAY_OUTPUT\"\n")
            fake_aplay.chmod(0o755)
            output = root / "played.pcm"
            old_path = os.environ.get("PATH", "")
            old_output = os.environ.get("MOCK_APLAY_OUTPUT")
            os.environ["PATH"] = str(fake_bin) + os.pathsep + old_path
            os.environ["MOCK_APLAY_OUTPUT"] = str(output)
            player = module.ReplyAudioPlayer("mock-device")
            try:
                chunk = b"\x01\x02" * 240
                player.write(chunk)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    if output.exists() and output.stat().st_size >= len(chunk):
                        break
                    time.sleep(0.01)
                self.assertTrue(output.exists())
                self.assertEqual(output.read_bytes(), chunk)
            finally:
                player.finish(3)
                os.environ["PATH"] = old_path
                if old_output is None:
                    os.environ.pop("MOCK_APLAY_OUTPUT", None)
                else:
                    os.environ["MOCK_APLAY_OUTPUT"] = old_output


class PcmChunkTests(unittest.TestCase):
    def test_chunks_are_bounded_and_reconstruct_exact_input(self):
        module = capture_module()
        raw = bytes(range(256)) * 189
        chunks = list(module.iter_pcm16_chunks(raw))
        max_chunk_bytes = module.TALK_RATE * 2 * module.INPUT_CHUNK_MS // 1000
        self.assertEqual(b"".join(chunks), raw)
        self.assertEqual(len(chunks), 11)
        self.assertTrue(all(0 < len(chunk) <= max_chunk_bytes for chunk in chunks))

    def test_appends_vad_tail_silence(self):
        module = capture_module()
        raw = b"\x12\x34" * module.TALK_RATE
        padded = module.append_vad_tail_silence(raw)
        expected_silence_bytes = module.TALK_RATE * 2 * module.VAD_TAIL_SILENCE_MS // 1000
        self.assertEqual(padded[:len(raw)], raw)
        self.assertEqual(len(padded) - len(raw), expected_silence_bytes)
        self.assertEqual(padded[-expected_silence_bytes:], bytes(expected_silence_bytes))

    def test_rejects_partial_pcm16_sample(self):
        module = capture_module()
        with self.assertRaisesRegex(ValueError, "complete samples"):
            list(module.iter_pcm16_chunks(b"\x00"))
        with self.assertRaisesRegex(ValueError, "complete samples"):
            module.append_vad_tail_silence(b"\x00")

    def test_converts_post_wake_pcm_to_gateway_rate(self):
        module = capture_module()
        pcm24, stats = module.load_pcm(b"\x10\x00" * module.INPUT_RATE, 0)
        self.assertEqual(len(pcm24), module.TALK_RATE * 2)
        self.assertEqual(stats["capturedSeconds"], 1.0)
        self.assertEqual(stats["inputGainDb"], 0)


class FakeGatewayRunTests(unittest.TestCase):
    def test_waits_for_provider_ready_and_sends_paced_padded_frames(self):
        module = capture_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            wav_path = root / "input.wav"
            with wave.open(str(wav_path), "wb") as wav_file:
                wav_file.setnchannels(1)
                wav_file.setsampwidth(2)
                wav_file.setframerate(module.INPUT_RATE)
                wav_file.writeframes(b"\x34\x12" * module.INPUT_RATE)

            result_path = root / "relay-result.json"
            fake_node = fake_bin / "node"
            fake_node.write_text(
                "#!/usr/bin/env python3\n"
                "import base64, json, os, select, sys, time\n"
                "def emit(value):\n"
                " print(json.dumps(value, separators=(',', ':')), flush=True)\n"
                "emit({'type':'ready','audio':{'inputEncoding':'pcm16','inputSampleRateHz':24000,'outputEncoding':'pcm16','outputSampleRateHz':24000}})\n"
                "time.sleep(.25)\n"
                "if select.select([sys.stdin], [], [], 0)[0]: emit({'type':'talk.event','payload':{'talkEvent':{'type':'session.error'}}})\n"
                "emit({'type':'talk.event','payload':{'talkEvent':{'type':'session.ready'}}})\n"
                "chunks=[]; times=[]; started=time.monotonic(); emitted=False\n"
                "for line in sys.stdin:\n"
                " frame=json.loads(line)\n"
                " if frame.get('type')=='audio':\n"
                "  chunks.append(base64.b64decode(frame['audioBase64'])); times.append(time.monotonic()); emit({'type':'audioAccepted'})\n"
                "  if len(chunks)==18 and not emitted:\n"
                "   emitted=True; emit({'type':'talk.event','payload':{'audioBase64':base64.b64encode(b'\\x01\\x02'*240).decode(),'talkEvent':{'type':'output.audio.delta'}}}); emit({'type':'talk.event','payload':{'talkEvent':{'type':'turn.ended'}}})\n"
                " elif frame.get('type')=='close':\n"
                "  audio=b''.join(chunks); tail=len(audio)-len(audio.rstrip(b'\\x00'))\n"
                "  elapsed=(times[-1]-times[0]) if len(times)>1 else 0\n"
                "  with open(os.environ['MOCK_RELAY_RESULT'],'w') as out: json.dump({'chunks':len(chunks),'bytes':len(audio),'tailZeroBytes':tail,'elapsed':elapsed},out)\n"
                "  emit({'type':'closed'}); break\n"
            )
            fake_node.chmod(0o755)
            fake_aplay = fake_bin / "aplay"
            fake_aplay.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "with open(os.environ['MOCK_APLAY_OUTPUT'],'wb') as out: out.write(sys.stdin.buffer.read())\n"
            )
            fake_aplay.chmod(0o755)

            played_path = root / "played.pcm"
            old_path = os.environ.get("PATH", "")
            old_output = os.environ.get("MOCK_APLAY_OUTPUT")
            old_result = os.environ.get("MOCK_RELAY_RESULT")
            os.environ["PATH"] = str(fake_bin) + os.pathsep + old_path
            os.environ["MOCK_APLAY_OUTPUT"] = str(played_path)
            os.environ["MOCK_RELAY_RESULT"] = str(result_path)
            stdout = io.StringIO()
            try:
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                    module.run(None, "mock-device", 5, 0, 5, 3, input_wav=wav_path)
            finally:
                os.environ["PATH"] = old_path
                if old_output is None:
                    os.environ.pop("MOCK_APLAY_OUTPUT", None)
                else:
                    os.environ["MOCK_APLAY_OUTPUT"] = old_output
                if old_result is None:
                    os.environ.pop("MOCK_RELAY_RESULT", None)
                else:
                    os.environ["MOCK_RELAY_RESULT"] = old_result

            sent = json.loads(result_path.read_text())
            completed = json.loads(stdout.getvalue())
            self.assertEqual(sent["chunks"], 25)
            self.assertEqual(sent["bytes"], 120_000)
            self.assertEqual(sent["tailZeroBytes"], 72_000)
            self.assertGreaterEqual(sent["elapsed"], 2.3)
            self.assertTrue(completed["ok"])
            self.assertEqual(completed["replyTerminalEvent"], "turn.ended")
            self.assertEqual(played_path.read_bytes(), b"\x01\x02" * 240)


if __name__ == "__main__":
    unittest.main()
