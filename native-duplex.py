#!/usr/bin/env python3
"""Continuous microphone -> GPT-Live relay candidate. No local output cancellation."""
import argparse
import base64
import importlib.util
import json
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import wave


def direct_turn_complete(spoken_at, turn_ended_at, audio_done_at=0.0):
    """A text segment alone does not establish that the Gateway turn ended."""
    return bool(spoken_at and max(turn_ended_at, audio_done_at) >= spoken_at)


DIRECT_SETTLE_SECONDS = 3.0


class GatewaySessionLost(RuntimeError):
    """The current Talk session can no longer accept microphone audio."""


def direct_reply_settled(spoken_at, turn_ended_at, audio_done_at, now):
    """Some Gateway builds omit terminal events for direct spoken replies."""
    return direct_turn_complete(spoken_at, turn_ended_at, audio_done_at) or bool(
        spoken_at and now - spoken_at >= DIRECT_SETTLE_SECONDS
    )


def close_capture_process(process):
    """Reap the microphone process and release its pipes after capture stops."""
    if process is None:
        return
    try:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    finally:
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


class DisplaySpeechSignal:
    """Optional, nonblocking notification for the independent display preview."""
    def __init__(self):
        runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        self.path = runtime + "/voice-station-display/events.sock"
        self.socket = None
        try:
            self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.socket.setblocking(False)
        except OSError:
            pass
        self.until = 0.0

    def audio(self, byte_count, rate):
        now = time.monotonic()
        self.until = max(now, self.until) + byte_count / (rate * 2)
        self.send(self.until)

    def send(self, until):
        if self.socket is None:
            return
        try:
            self.socket.sendto(json.dumps({"speakingUntil": until}).encode(), self.path)
        except OSError:
            pass  # Display availability must never affect voice.

    def stop(self):
        self.until = 0.0
        self.send(0.0)

    def close(self):
        self.stop()
        if self.socket is not None:
            self.socket.close()


def is_progress_ack(text):
    """Recognize short progress acknowledgments without storing their contents."""
    words = " ".join((text or "").lower().split())
    if not words or len(words) > 180:
        return False
    return bool(re.search(
        r"\b(thinking|let me (?:check|look|think|find)|"
        r"(?:i(?:'|’)ll|i will|i(?:'|’)m|i am) (?:check|look|search|find|research|working|looking|checking)|"
        r"(?:one|a) moment|give me (?:a |one )?moment|working on (?:it|that))\b",
        words))


def event_text(talk, payload):
    nested = talk.get("payload") if isinstance(talk.get("payload"), dict) else {}
    return next((v for v in (talk.get("text"), nested.get("text"), payload.get("text"))
                 if isinstance(v, str) and v.strip()), "")


def chat_text(message):
    if isinstance(message, str):
        return message.strip()
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return " ".join(x.get("text", "") for x in content
                        if isinstance(x, dict) and x.get("type") == "text").strip()
    return str(message.get("text") or "").strip()


def same_answer(a, b):
    def words(s):
        return set(re.findall(r"\w+", s.lower()))
    x, y = words(a), words(b)
    return bool(x and y and len(x & y) / len(x | y) >= 0.65)



def load_helper(root):
    sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location("realtime_capture", root / "realtime-capture.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def safe_startup_error(value):
    text = str(value or "unspecified")
    text = re.sub(r"(?i)(bearer\s+|(?:token|api[_-]?key|authorization)\s*[=:]\s*)\S+", r"\1[redacted]", text)
    text = re.sub(r"[A-Za-z0-9_-]{32,}", "[redacted]", text)
    text = re.sub(r"https?://\S+", "[url redacted]", text)
    return text[:240]


def open_ready_relay(h, cancelled):
    """Connect while local capture runs; stop promptly if capture fails."""
    for attempt in (1, 2):
        if cancelled.is_set():
            raise RuntimeError("Local capture stopped during Gateway startup")
        relay = None
        try:
            relay = h.PersistentTalkRelay()
            deadline = time.monotonic() + 25
            while True:
                if cancelled.is_set():
                    raise RuntimeError("Local capture stopped during Gateway startup")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Gateway did not become ready")
                try:
                    line = relay.reader.read(min(remaining, 0.25))
                except TimeoutError:
                    continue
                message = json.loads(line)
                if message.get("type") != "talk.event":
                    continue
                payload = message.get("payload") or {}
                talk = payload.get("talkEvent") or {}
                if talk.get("type") == "session.ready":
                    relay.ready = True
                    return relay
                if talk.get("type") == "session.error":
                    detail = talk.get("payload") if isinstance(talk.get("payload"), dict) else {}
                    code = payload.get("code") or detail.get("code") or talk.get("code")
                    message_text = payload.get("message") or detail.get("message") or talk.get("message")
                    phase = payload.get("phase") or detail.get("phase")
                    raise RuntimeError("code=%s phase=%s message=%s" % (
                        safe_startup_error(code), safe_startup_error(phase), safe_startup_error(message_text)))
        except (RuntimeError, TimeoutError, EOFError, OSError, ValueError) as exc:
            h.status("native_connection_start_failed", attempt=attempt,
                     errorType=type(exc).__name__, detail=safe_startup_error(exc))
            if relay is not None:
                relay.close()
            if attempt == 2:
                raise RuntimeError("Gateway voice connection failed after two attempts") from exc
            h.status("native_connection_retry", delaySeconds=1.5)
            if cancelled.wait(1.5):
                raise RuntimeError("Local capture stopped during Gateway startup") from exc


def main(reconnecting=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--device")
    source.add_argument("--input-wav", type=Path)
    parser.add_argument("--playback-device", default="default")
    parser.add_argument("--no-playback", action="store_true")
    parser.add_argument("--open-sound", type=Path)
    parser.add_argument("--cue-device")
    parser.add_argument("--idle-seconds", type=float, default=12)
    parser.add_argument("--initial-idle-seconds", type=float, default=10)
    parser.add_argument("--gain-db", type=float, default=6)
    parser.add_argument("--test-seconds", type=float, default=0)
    args = parser.parse_args()
    if reconnecting:
        args.open_sound = None
    os.environ.setdefault("OPENCLAW_SESSION_KEY", "agent:main:voice-station")
    os.environ.setdefault("OPENCLAW_TALK_VOICE", "juniper")
    h = load_helper(args.project)
    display_speech = DisplaySpeechSignal()

    class DisplayReplyPlayer(h.ReplyAudioPlayer):
        def _write_audio(self):
            # Signal only chunks actually written to the playback stream.
            # Gateway deltas can arrive early or contain buffered silence.
            try:
                while True:
                    chunk = self.chunks.get()
                    if chunk is None:
                        break
                    self.process.stdin.write(chunk)
                    self.process.stdin.flush()
                    level, _ = h.pcm_level(chunk)
                    if level > self.SILENCE_DBFS and not self.interrupted:
                        display_speech.audio(len(chunk), h.TALK_RATE)
            except (BrokenPipeError, OSError, ValueError) as exc:
                self.error = exc
            finally:
                try:
                    self.process.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
    if os.environ.get("KAIA_RELAY_PATH"):
        h.RELAY = Path(os.environ["KAIA_RELAY_PATH"])
    stop = threading.Event()
    relay = None
    events = queue.Queue()
    capture = None
    capture_thread = None
    cue_thread = None
    cue_done = threading.Event()
    audio_buffer = queue.Queue(maxsize=150)  # 15 seconds of 100 ms frames, RAM only
    capture_error = None
    player = None
    sender = None
    reader = None
    started = time.monotonic()
    last_activity = started
    last_output = 0.0
    pending = False
    pending_since = 0.0
    last_final_text_at = 0.0
    spoken_text = ""
    spoken_at = 0.0
    turn_ended_at = 0.0
    audio_done_at = 0.0
    agent_started_at = 0.0
    agent_final_at = 0.0
    final_text = ""
    turn_serial = 0
    agent_busy = False
    playback_until = 0.0
    turns = 0
    frames_sent = 0
    audio_chunks = 0
    errors = []
    def receive():
        try:
            while not stop.is_set():
                try:
                    line = relay.reader.read(0.25)
                except TimeoutError:
                    continue
                events.put(json.loads(line))
        except (EOFError, OSError, ValueError) as exc:
            events.put({"type": "readerError", "error": str(exc)})

    def capture_audio():
        nonlocal capture, last_activity, capture_error
        wav = None
        try:
            if args.device:
                capture = subprocess.Popen(
                    ["arecord", "-q", "-D", args.device, "-f", "S16_LE",
                     "-r", "16000", "-c", "1", "-t", "raw"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                stream = capture.stdout
            else:
                wav = wave.open(str(args.input_wav), "rb")
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000):
                    raise ValueError("Expected 16 kHz mono PCM16")
                stream = None
            first = True
            while not stop.is_set():
                raw = stream.read(3200) if stream else wav.readframes(1600)
                if not raw:
                    if wav:
                        break
                    raise RuntimeError("Microphone stream ended")
                if len(raw) < 3200:
                    raw += bytes(3200 - len(raw))
                if first:
                    h.status("native_capture_first_pcm", elapsedMs=round((time.monotonic()-started)*1000))
                    first = False
                level, _ = h.pcm_level(raw)
                if level + args.gain_db > -42:
                    last_activity = time.monotonic()
                try:
                    audio_buffer.put_nowait(raw)
                except queue.Full as exc:
                    raise RuntimeError("Gateway audio buffer exceeded 15 seconds") from exc
                if wav:
                    stop.wait(0.1)
        except (OSError, ValueError, RuntimeError) as exc:
            if not stop.is_set():
                capture_error = exc
                stop.set()
        finally:
            if wav:
                wav.close()
            if wav and not stop.is_set():
                try:
                    audio_buffer.put_nowait(None)
                except queue.Full:
                    capture_error = RuntimeError("Gateway audio buffer exceeded 15 seconds")
                    stop.set()

    def send():
        nonlocal frames_sent
        try:
            while not stop.is_set():
                try:
                    raw = audio_buffer.get(timeout=0.1)
                except queue.Empty:
                    continue
                if raw is None:
                    break
                pcm = h.prepare_live_pcm_frame(raw, args.gain_db)
                h.send_line(relay.process, {"type": "audio",
                    "audioBase64": base64.b64encode(pcm).decode()})
                frames_sent += 1
                # Drain backlog faster than real time without flooding the relay.
                if not audio_buffer.empty():
                    stop.wait(0.025)
        except (OSError, ValueError, RuntimeError) as exc:
            if not stop.is_set():
                events.put({"type": "senderError", "error": str(exc)})
        finally:
            events.put({"type": "senderEnded"})

    def play_cue():
        try:
            if args.open_sound and not args.no_playback:
                h.status("native_cue_started", elapsedMs=round((time.monotonic()-started)*1000))
                h.play_capture_open_sound(args.cue_device or args.playback_device, args.open_sound)
        finally:
            cue_done.set()

    try:
        # Do not wait for the network to acknowledge local wake.
        capture_thread = threading.Thread(target=capture_audio, daemon=True)
        capture_thread.start()
        cue_thread = threading.Thread(target=play_cue, daemon=True)
        cue_thread.start()
        try:
            relay = open_ready_relay(h, stop)
        except RuntimeError:
            if capture_error is not None:
                raise RuntimeError(str(capture_error)) from capture_error
            raise
        h.status("native_gateway_ready", elapsedMs=round((time.monotonic()-started)*1000))
        reader = threading.Thread(target=receive, daemon=True)
        reader.start()
        sender = threading.Thread(target=send, daemon=True)
        sender.start()
        last_activity = max(last_activity, time.monotonic())
        while not stop.is_set():
            now = time.monotonic()
            if args.test_seconds and now - started >= args.test_seconds:
                break
            # Never cancel output on local voice detection. GPT-Live owns it.
            if pending and now - pending_since > 180:
                raise TimeoutError("Gateway did not finish the pending turn")
            # A gateway completion is not proof that the answer has been spoken.
            if pending and agent_final_at:
                if spoken_at >= agent_final_at or (
                    spoken_at >= agent_started_at and same_answer(spoken_text, final_text)
                ):
                    pending = False
                    last_final_text_at = now
                    h.status("native_spoken_answer_complete", delegated=True)
            elif pending and not agent_started_at and direct_reply_settled(
                    spoken_at, turn_ended_at, audio_done_at, now):
                # Only direct, non-progress replies may use the fallback.
                pending = False
                last_final_text_at = spoken_at
                h.status("native_spoken_answer_complete", delegated=False,
                         completionSource="gateway" if direct_turn_complete(
                             spoken_at, turn_ended_at, audio_done_at) else "direct_text_fallback")
            idle_limit = args.idle_seconds if turns else args.initial_idle_seconds
            if (not args.test_seconds and not pending and not agent_busy and
                    now >= playback_until and
                    now - max(last_activity, last_output, playback_until, last_final_text_at) >= idle_limit):
                break
            try:
                message = events.get(timeout=0.1)
            except queue.Empty:
                continue
            typ = message.get("type")
            if typ in ("readerError", "senderError"):
                if player:
                    player.interrupt()
                raise GatewaySessionLost(typ)
            if typ == "gateway.event":
                payload = message.get("payload") or {}
                data = payload.get("data") or {}
                if message.get("event") == "agent" and payload.get("stream") == "lifecycle":
                    phase = data.get("phase") if isinstance(data, dict) else None
                    if phase == "start":
                        agent_busy = True
                        agent_started_at = now
                        agent_final_at = 0.0
                        final_text = ""
                        pending = True
                        pending_since = now
                    elif phase in ("end", "complete", "completed", "error"):
                        agent_busy = False
                        if phase == "error":
                            pending = False
                            pending_since = 0.0
                            agent_started_at = 0.0
                            agent_final_at = 0.0
                        if phase != "error" and agent_started_at and not agent_final_at:
                            agent_final_at = now
                    h.status("native_agent_lifecycle", phase=phase if isinstance(phase, str) else None)
                elif message.get("event") == "chat" and payload.get("state") in ("final", "error", "aborted"):
                    agent_busy = False
                    if payload.get("state") == "final":
                        final_text = chat_text(payload.get("message"))
                        agent_final_at = now
                        pending = True
                        pending_since = pending_since or now
                    else:
                        pending = False
                        pending_since = 0.0
                        agent_started_at = 0.0
                        agent_final_at = 0.0
                        h.status("native_agent_failed", state=payload.get("state"))
                    h.status("native_agent_chat_terminal", state=payload.get("state"))
                continue
            if typ != "talk.event":
                continue
            payload = message.get("payload") or {}
            talk = payload.get("talkEvent") or {}
            kind = talk.get("type")
            if kind in ("session.error", "session.closed"):
                if player:
                    player.interrupt()
                raise GatewaySessionLost(kind)
            if kind == "transcript.done":
                # A direct reply can precede the finalized input transcript.
                if now - last_final_text_at > 5 or last_final_text_at < last_activity:
                    pending = True
                    pending_since = now
                last_activity = now
                turn_serial += 1
                agent_started_at = 0.0
                agent_final_at = 0.0
                final_text = ""
                spoken_text = ""
                spoken_at = 0.0
                turn_ended_at = 0.0
                audio_done_at = 0.0
                turns += 1
                h.status("native_user_transcript_received", count=turns)
            elif kind == "output.audio.delta":
                audio_done_at = 0.0
                turn_ended_at = 0.0
                encoded = payload.get("audioBase64")
                if encoded:
                    pcm = base64.b64decode(encoded, validate=True)
                    level, _ = h.pcm_level(pcm)
                    if level > h.ReplyAudioPlayer.SILENCE_DBFS:
                        last_output = now
                        playback_until = max(now, playback_until) + len(pcm) / (h.TALK_RATE * 2)
                    if not args.no_playback:
                        if not cue_done.wait(4):
                            raise RuntimeError("Wake cue playback did not finish")
                        player = player or DisplayReplyPlayer(args.playback_device)
                        player.write(pcm)
                    audio_chunks += 1
            elif kind == "output.audio.done":
                audio_done_at = now
                h.status("native_output_audio_done")
            elif kind in ("turn.ended", "turn.cancelled"):
                h.status("native_turn_terminal", eventType=kind)
                if kind == "turn.ended":
                    turn_ended_at = now
                if kind == "turn.cancelled" and player:
                    # Follow the provider's cancellation, with no local VAD cancellation.
                    player.interrupt()
                    player.finish(3)
                    display_speech.stop()
                    player = None
                    playback_until = now
            elif kind == "output.text.done":
                text = event_text(talk, payload)
                # A later text segment invalidates completion of an earlier one,
                # even if no new audio delta has arrived yet.
                turn_ended_at = 0.0
                audio_done_at = 0.0
                if is_progress_ack(text):
                    if not pending:
                        pending_since = now
                    pending = True
                    spoken_text = ""
                    spoken_at = 0.0
                    h.status("native_progress_ack", holdingForFinal=True)
                elif text:
                    if not pending:
                        pending_since = now
                        pending = True
                    elif not agent_started_at:
                        pending_since = now
                    spoken_text = text
                    spoken_at = now
                    h.status("native_spoken_segment_complete", agentBusy=agent_busy)
            elif typ == "gateway.event":
                pass
        if capture_error is not None:
            raise RuntimeError(str(capture_error)) from capture_error
    finally:
        stop.set()
        if capture and capture.poll() is None:
            capture.terminate()
        if capture_thread:
            capture_thread.join(timeout=3)
        close_capture_process(capture)
        if cue_thread:
            cue_thread.join(timeout=4)
        if sender:
            sender.join(timeout=3)
        if reader:
            reader.join(timeout=1)
        if relay is not None:
            relay.close()
        if player:
            player.finish(10, flush_tail=True)
        display_speech.close()
        h.status("native_duplex_closed", framesSent=frames_sent, audioChunks=audio_chunks,
                 transcripts=turns)
    print(json.dumps({"ok": True, "completedTurns": turns}), flush=True)


def run_with_recovery():
    try:
        main()
    except GatewaySessionLost as exc:
        print(f"native-duplex: Talk session lost ({exc}); reconnecting once",
              file=sys.stderr, flush=True)
        time.sleep(1.5)
        # Start with a new microphone stream. Never replay buffered audio.
        main(reconnecting=True)


if __name__ == "__main__":
    run_with_recovery()
