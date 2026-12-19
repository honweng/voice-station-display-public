"""Parse normalized Gateway Talk audio events for the bounded Pi client."""
import base64
import array
import math
import sys


class TalkAudioEventStream:
    def __init__(self, max_reply_bytes):
        self.max_reply_bytes = max_reply_bytes
        self.audio = bytearray()
        self.done = False
        self.terminal_event = None
        self.text_done = False
        self.assistant_text = ""
        self.input_transcript = ""

    def feed(self, message):
        if not isinstance(message, dict) or message.get("type") != "talk.event":
            return None, b""
        payload = message.get("payload") or {}
        talk_event = payload.get("talkEvent") or {}
        event_type = talk_event.get("type")
        relay_type = payload.get("type")
        audio = b""
        nested_payload = talk_event.get("payload") if isinstance(talk_event.get("payload"), dict) else {}
        if event_type == "output.text.delta":
            delta = next((value for value in (
                talk_event.get("delta"), talk_event.get("text"),
                nested_payload.get("delta"), nested_payload.get("text"),
                payload.get("delta"), payload.get("text"),
            ) if isinstance(value, str)), None)
            if delta is not None:
                self.assistant_text += delta
        elif event_type == "output.text.done":
            final_text = next((value for value in (
                talk_event.get("text"), nested_payload.get("text"), payload.get("text"),
            ) if isinstance(value, str)), None)
            if final_text is not None:
                self.assistant_text = final_text
        elif event_type == "transcript.delta":
            delta = next((value for value in (
                talk_event.get("delta"), talk_event.get("text"),
                nested_payload.get("delta"), nested_payload.get("text"),
                nested_payload.get("transcript"), payload.get("delta"),
                payload.get("text"), payload.get("transcript"),
            ) if isinstance(value, str)), None)
            if delta is not None:
                self.input_transcript += delta
        elif event_type == "transcript.done":
            final_transcript = next((value for value in (
                talk_event.get("text"), talk_event.get("transcript"),
                nested_payload.get("text"), nested_payload.get("transcript"),
                payload.get("text"), payload.get("transcript"),
            ) if isinstance(value, str)), None)
            if final_transcript is not None:
                self.input_transcript = final_transcript
        if event_type == "output.audio.delta":
            encoded = payload.get("audioBase64")
            if isinstance(encoded, str):
                audio = base64.b64decode(encoded, validate=True)
                self.audio.extend(audio)
                if len(self.audio) > self.max_reply_bytes:
                    samples = array.array("h")
                    samples.frombytes(self.audio[:len(self.audio) - len(self.audio) % 2])
                    if sys.byteorder != "little":
                        samples.byteswap()
                    peak = max((abs(sample) for sample in samples), default=0)
                    mean_square = sum(sample * sample for sample in samples) / max(1, len(samples))
                    rms_dbfs = 20 * math.log10(max(math.sqrt(mean_square) / 32768, 1e-12))
                    raise RuntimeError(
                        f"spoken reply exceeded configured audio limit "
                        f"({len(self.audio)} of {self.max_reply_bytes} bytes; "
                        f"rmsDbfs={rms_dbfs:.1f}; peak={peak})"
                    )
        if event_type in ("output.audio.done", "turn.ended", "turn.cancelled"):
            self.done = True
            self.terminal_event = event_type
        elif event_type == "output.text.done":
            self.text_done = True
        elif relay_type == "audioDone":
            self.done = True
            self.terminal_event = relay_type
            event_type = relay_type
        return event_type, audio
