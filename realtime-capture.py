#!/usr/bin/env python3
"""Capture one bounded post-wake clip for Gateway Talk or a local-only WAV diagnostic."""
import argparse
import base64
import datetime as dt
import json
import math
import os
import queue
import selectors
import subprocess
import sys
import threading
import time
import uuid
import wave
from pathlib import Path

import numpy as np
from realtime_audio_events import TalkAudioEventStream
from speech_capture import capture_from_device

ROOT = Path(__file__).resolve().parent
TURN_STARTED_AT = time.monotonic()
RELAY = ROOT / "realtime-gateway-relay.mjs"
INPUT_RATE = 16_000
TALK_RATE = 24_000
INPUT_CHUNK_MS = 100
VAD_TAIL_SILENCE_MS = 1500
OUTPUT_AUDIO_DRAIN_MS = 1500
GATEWAY_EVENT_SETTLE_MS = 5000
MAX_INPUT_BASE64_BYTES = 524_288
MAX_CAPTURE_SECONDS = 30
LOCAL_TTS_RATE = 22_050


class JsonLineReader:
    def __init__(self, stream):
        self.stream = stream
        self.selector = selectors.DefaultSelector()
        self.selector.register(stream, selectors.EVENT_READ)
        self.buffer = bytearray()

    def read(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self.buffer[:newline])
                del self.buffer[:newline + 1]
                return line.decode("utf-8")
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise TimeoutError("timed out waiting for the Gateway Talk relay")
            chunk = os.read(self.stream.fileno(), 65536)
            if not chunk:
                raise EOFError("Gateway Talk relay closed its event stream")
            self.buffer.extend(chunk)


class ReplyAudioPlayer:
    """Stream audio while dropping leading and trailing near-silence."""
    SILENCE_DBFS = -55.0
    LEAD_BYTES = TALK_RATE * 2 // 10
    TAIL_BYTES = TALK_RATE * 2 // 4

    def __init__(self, device):
        self.device=device; self.process=None; self.chunks=queue.Queue(); self.thread=None
        self.error=None; self.finished=False; self.voice_started=False
        self.interrupted=False
        self.leading=[]; self.leading_bytes=0; self.trailing=[]; self.trailing_bytes=0

    def _write_audio(self):
        try:
            while True:
                chunk=self.chunks.get()
                if chunk is None: break
                self.process.stdin.write(chunk); self.process.stdin.flush()
        except (BrokenPipeError,OSError,ValueError) as exc: self.error=exc
        finally:
            try: self.process.stdin.close()
            except (BrokenPipeError,OSError,ValueError): pass

    def _submit(self, chunk):
        if self.process is None:
            self.process=subprocess.Popen(["aplay","-q","-D",self.device,"-f","S16_LE","-r",str(TALK_RATE),"-c","1","-t","raw","-"],stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,bufsize=0)
            self.thread=threading.Thread(target=self._write_audio,daemon=True); self.thread.start()
        if self.error: raise RuntimeError("headset reply playback failed while streaming") from self.error
        self.chunks.put(bytes(chunk))

    def write(self, chunk):
        if self.interrupted: return
        if self.finished: raise RuntimeError("reply audio player is already closed")
        chunk=bytes(chunk); level,_=pcm_level(chunk)
        if level <= self.SILENCE_DBFS:
            if self.voice_started:
                self.trailing.append(chunk); self.trailing_bytes+=len(chunk)
                while self.trailing_bytes > self.TAIL_BYTES and self.trailing:
                    excess = self.trailing_bytes - self.TAIL_BYTES
                    excess += excess % 2
                    oldest = self.trailing[0]
                    if len(oldest) <= excess:
                        self.trailing.pop(0); self.trailing_bytes-=len(oldest)
                    else:
                        self.trailing[0] = oldest[excess:]
                        self.trailing_bytes-=excess
            else:
                self.leading.append(chunk); self.leading_bytes+=len(chunk)
                while self.leading_bytes > self.LEAD_BYTES and self.leading:
                    old=self.leading.pop(0); self.leading_bytes-=len(old)
            return
        if not self.voice_started:
            self.voice_started=True
            for held in self.leading: self._submit(held)
            self.leading.clear(); self.leading_bytes=0
        else:
            for held in self.trailing: self._submit(held)
            self.trailing.clear(); self.trailing_bytes=0
        self._submit(chunk)

    def finish(self, timeout, *, flush_tail=False):
        if self.finished: return
        self.finished=True; self.leading.clear()
        if self.process is None: return
        if flush_tail and self.trailing and not self.interrupted:
            trailing = b"".join(self.trailing)
            self._submit(trailing[-self.TAIL_BYTES:])
        self.trailing.clear(); self.trailing_bytes=0
        self.chunks.put(None); self.thread.join(timeout=timeout)
        if self.thread.is_alive(): self.process.terminate(); self.thread.join(timeout=3)
        try: self.process.wait(timeout=3)
        except subprocess.TimeoutExpired: self.process.kill(); self.process.wait(timeout=3)
        if self.error and not self.interrupted: raise RuntimeError("headset reply playback failed while streaming") from self.error
        if self.process.returncode != 0 and not self.interrupted:
            raise RuntimeError(f"headset reply playback failed with status {self.process.returncode}")

    def interrupt(self):
        if self.finished or self.interrupted:
            return
        self.interrupted=True
        if self.process is None:
            return
        try:
            self.process.terminate()
        except OSError:
            pass

def pcm_level(raw):
    samples = np.frombuffer(raw[:len(raw) - len(raw) % 2], dtype="<i2")
    if not samples.size:
        return -240.0, 0
    peak = int(np.max(np.abs(samples.astype(np.int32))))
    rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
    rms_dbfs = 20 * math.log10(max(rms / 32768.0, 1e-12))
    return rms_dbfs, peak


def trim_silence(raw, threshold_dbfs=-55.0, lead_ms=100, tail_ms=250):
    if len(raw) < 2 or len(raw) % 2: return raw
    samples=np.frombuffer(raw,dtype="<i2"); frame=TALK_RATE//100
    usable=len(samples)//frame*frame
    if not usable: return raw
    blocks=samples[:usable].astype(np.float64).reshape(-1,frame)
    rms=np.sqrt(np.mean(blocks*blocks,axis=1)); dbfs=20*np.log10(np.maximum(rms/32768.0,1e-12))
    active=np.flatnonzero(dbfs>threshold_dbfs)
    if not active.size: return raw
    start=max(0,int(active[0])*frame-lead_ms*TALK_RATE//1000)
    end=min(len(samples),(int(active[-1])+1)*frame+tail_ms*TALK_RATE//1000)
    return samples[start:end].astype("<i2").tobytes()


def speak_local_reply(text, device):
    """Use the project-local offline eSpeak runtime when Gateway PCM is silent."""
    clean_text = " ".join(text.split())[:4000]
    if not clean_text:
        raise RuntimeError("OpenClaw returned no finalized reply text for local speech")
    runtime = ROOT / ".runtime" / "espeak-ng"
    binary = runtime / "usr" / "bin" / "espeak-ng"
    library_dir = runtime / "usr" / "lib" / "aarch64-linux-gnu"
    data_dir = library_dir / "espeak-ng-data"
    if not binary.is_file() or not data_dir.is_dir():
        raise RuntimeError("Gateway audio was silent and project-local eSpeak NG is unavailable")
    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = str(library_dir) + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    env["ESPEAK_DATA_PATH"] = str(data_dir)
    try:
        generated = subprocess.run(
            [str(binary), "--stdout", "--stdin"], input=clean_text.encode("utf-8"),
            capture_output=True, check=True, timeout=30, env=env,
        )
        played = subprocess.run(
            ["aplay", "-q", "-D", device, "-t", "wav", "-"],
            input=generated.stdout, capture_output=True, check=True, timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("project-local offline speech generation or playback failed") from exc
    status("local_tts_reply_played", textChars=len(clean_text), audioBytes=len(generated.stdout))


def save_reply_wav(raw, path):
    path = Path(path)
    if not path.is_absolute():
        path = ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        with wave.open(stream, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(TALK_RATE)
            wav.writeframes(raw)
    os.chmod(path, 0o600)
    return path


def save_local_wav(raw):
    parent = ROOT / "diagnostics"
    parent.mkdir(exist_ok=True, mode=0o700)
    os.chmod(parent, 0o700)
    directory = parent / "captures"
    directory.mkdir(exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"hey-station-{stamp}.wav"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        with wave.open(stream, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(INPUT_RATE)
            wav.writeframes(raw)
    os.chmod(path, 0o600)
    return path


def create_conversation_recording_dir():
    parent = ROOT / "diagnostics" / "conversations"
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(parent, 0o700)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = parent / f"conversation-{stamp}-{uuid.uuid4().hex[:8]}"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def write_conversation_manifest(path, conversation_id, started_at, turns):
    payload = {
        "conversationId": conversation_id,
        "startedAt": started_at,
        "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
        "turns": turns,
    }
    temporary = path.with_suffix(".json.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2)
        stream.write("\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def manifest_audio_path(value):
    if not value:
        return None
    path = Path(value)
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def capture(device, seconds, gain_db, record_local=False):
    frames = round(INPUT_RATE * seconds)
    command = [
        "arecord", "-q", "-D", device, "-f", "S16_LE", "-r", str(INPUT_RATE),
        "-c", "1", "-t", "raw", "-d", str(math.ceil(seconds)),
    ]
    result = subprocess.run(command, check=False, capture_output=True, timeout=seconds + 5)
    if result.returncode != 0:
        raise RuntimeError(f"capture failed: {result.stderr.decode(errors='replace').strip()}")
    raw = result.stdout[:frames * 2]
    if len(raw) < frames * 2:
        raise RuntimeError("capture was empty or shorter than requested")
    recording_path = save_local_wav(raw) if record_local else None

    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    gain = 10 ** (gain_db / 20)
    rms = float(np.sqrt(np.mean((samples / 32768.0) ** 2)))
    peak = float(np.max(np.abs(samples)) / 32768.0)
    scaled = np.clip(samples * gain, -32768, 32767).astype("<i2")
    pcm16 = scaled.tobytes()
    pcm24 = resample_16_to_24(pcm16)
    stats = {
        "capturedSeconds": round(len(raw) / (2 * INPUT_RATE), 3),
        "inputRmsDbfs": round(20 * math.log10(max(rms, 1e-10)), 1),
        "inputPeakDbfs": round(20 * math.log10(max(peak, 1e-10)), 1),
        "inputGainDb": gain_db,
    }
    if recording_path:
        stats["recordingPath"] = str(recording_path)
    return pcm24, stats


def load_wav(path, gain_db):
    path = Path(path)
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (1, 2, INPUT_RATE, "NONE"):
            raise ValueError("input WAV must be uncompressed 16 kHz mono 16-bit PCM")
        frames = wav.getnframes()
        if not 1 <= frames <= INPUT_RATE * MAX_CAPTURE_SECONDS:
            raise ValueError("input WAV must be between 1 and 30 seconds")
        raw = wav.readframes(frames)
    if len(raw) != frames * 2:
        raise ValueError("input WAV is incomplete")

    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    gain = 10 ** (gain_db / 20)
    rms = float(np.sqrt(np.mean((samples / 32768.0) ** 2)))
    peak = float(np.max(np.abs(samples)) / 32768.0)
    pcm16 = np.clip(samples * gain, -32768, 32767).astype("<i2").tobytes()
    stats = {
        "capturedSeconds": round(frames / INPUT_RATE, 3),
        "inputRmsDbfs": round(20 * math.log10(max(rms, 1e-10)), 1),
        "inputPeakDbfs": round(20 * math.log10(max(peak, 1e-10)), 1),
        "inputGainDb": gain_db,
        "recordingPath": str(path),
    }
    return resample_16_to_24(pcm16), stats


def load_pcm(raw, gain_db, *, min_seconds=1.0, max_seconds=5.0):
    if len(raw) % 2:
        raise ValueError("wake capture PCM16 must contain complete samples")
    frames = len(raw) // 2
    min_frames = max(1, math.ceil(INPUT_RATE * min_seconds))
    max_frames = math.floor(INPUT_RATE * max_seconds)
    if not min_frames <= frames <= max_frames:
        raise ValueError(
            f"wake capture PCM must be between {min_seconds:g} and {max_seconds:g} seconds"
        )
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    gain = 10 ** (gain_db / 20)
    rms = float(np.sqrt(np.mean((samples / 32768.0) ** 2)))
    peak = float(np.max(np.abs(samples)) / 32768.0)
    pcm16 = np.clip(samples * gain, -32768, 32767).astype("<i2").tobytes()
    stats = {
        "capturedSeconds": round(frames / INPUT_RATE, 3),
        "inputRmsDbfs": round(20 * math.log10(max(rms, 1e-10)), 1),
        "inputPeakDbfs": round(20 * math.log10(max(peak, 1e-10)), 1),
        "inputGainDb": gain_db,
    }
    return resample_16_to_24(pcm16), stats


def prepare_live_pcm_frame(raw, gain_db):
    if len(raw) % 2:
        raise ValueError("live microphone PCM16 frame must contain complete samples")
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    gain = 10 ** (gain_db / 20)
    pcm16 = np.clip(samples * gain, -32768, 32767).astype("<i2").tobytes()
    return resample_16_to_24(pcm16)


def resample_16_to_24(raw):
    values = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    if not values.size:
        return b""
    count = round(values.size * TALK_RATE / INPUT_RATE)
    source = np.linspace(0, values.size - 1, num=count, dtype=np.float64)
    left = source.astype(np.int64)
    frac = source - left
    right = np.minimum(left + 1, values.size - 1)
    output = values[left] * (1.0 - frac) + values[right] * frac
    return np.clip(np.rint(output), -32768, 32767).astype("<i2").tobytes()


def resample_24_to_16(raw):
    values = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    if not values.size:
        return b""
    count = round(values.size * INPUT_RATE / TALK_RATE)
    source = np.linspace(0, values.size - 1, num=count, dtype=np.float64)
    left = source.astype(np.int64)
    frac = source - left
    right = np.minimum(left + 1, values.size - 1)
    output = values[left] * (1.0 - frac) + values[right] * frac
    return np.clip(np.rint(output), -32768, 32767).astype("<i2").tobytes()


def iter_pcm16_chunks(raw, chunk_ms=INPUT_CHUNK_MS):
    if len(raw) % 2:
        raise ValueError("PCM16 audio must contain complete samples")
    frames_per_chunk = TALK_RATE * chunk_ms // 1000
    if frames_per_chunk < 1:
        raise ValueError("audio chunk duration is too short")
    bytes_per_chunk = frames_per_chunk * 2
    for offset in range(0, len(raw), bytes_per_chunk):
        yield raw[offset:offset + bytes_per_chunk]


def append_vad_tail_silence(raw, tail_ms=VAD_TAIL_SILENCE_MS):
    if len(raw) % 2:
        raise ValueError("PCM16 audio must contain complete samples")
    silence_bytes = TALK_RATE * 2 * tail_ms // 1000
    return raw + bytes(silence_bytes)


def status(stage, **fields):
    elapsed_ms = round((time.monotonic() - TURN_STARTED_AT) * 1000)
    print(json.dumps({"stage": stage, "elapsedMs": elapsed_ms, **fields}, separators=(",", ":")), file=sys.stderr, flush=True)


def output_result(result, enabled=True):
    if enabled:
        print(json.dumps(result), flush=True)
    return result


def play_capture_close_sound(device, sound):
    if not sound:
        return
    try:
        subprocess.run(["aplay", "-q", "-D", device, str(sound)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=3)
        status("capture_closed_cue_played")
    except (OSError, subprocess.SubprocessError) as exc:
        status("capture_closed_cue_failed", error=str(exc))


def play_capture_open_sound(device, sound):
    if not sound:
        return
    try:
        with wave.open(str(sound), "rb") as cue:
            pcm_compatible = (
                cue.getnchannels(), cue.getsampwidth(), cue.getframerate()
            ) == (1, 2, TALK_RATE)
            raw = cue.readframes(cue.getnframes())
        if pcm_compatible:
            player = ReplyAudioPlayer(device)
            # Wake acknowledgments are being tested without added pre-roll.
            # Keep the existing priming for other capture cues.
            preroll_ms = 0 if Path(sound).name in (
                "wake-ack-yes--24k.wav", "wake-ack-hey--24k.wav"
            ) else 750
            if preroll_ms:
                player._submit(bytes(TALK_RATE * 2 * preroll_ms // 1000))
                time.sleep(0.25)
            player.write(raw)
            # Keep the PCM stream open briefly after the cue so the final
            # samples drain through the headset before aplay closes.
            player._submit(bytes(TALK_RATE * 2 // 2))
            player.finish(timeout=max(3.0, len(raw) / (TALK_RATE * 2) + 2.0))
            status(
                "capture_open_cue_played",
                playback="reply_pcm_stream",
                bytes=len(raw),
                durationSeconds=round(len(raw) / (TALK_RATE * 2), 3),
                prerollSilenceMs=preroll_ms,
                postrollSilenceMs=500,
            )
        else:
            # Preserve legacy cues (for example the follow-up listening ping)
            # with WAV formats that are valid for aplay but not raw PCM streaming.
            result = subprocess.run(
                ["aplay", "-q", "-D", device, str(sound)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                timeout=5,
            )
            status("capture_open_cue_played", playback="alsa_wav_fallback")
    except (OSError, subprocess.SubprocessError) as exc:
        status("capture_open_cue_failed", error=str(exc))
    except Exception as exc:
        status("capture_open_cue_failed", error=str(exc))


def send_line(process, message):
    process.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"))
    process.stdin.flush()


def stop_relay(process, reader):
    try:
        _stop_relay(process, reader)
    finally:
        reader.selector.close()
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()


def _stop_relay(process, reader):
    if process.poll() is not None:
        return
    try:
        send_line(process, {"type": "close"})
        deadline = time.monotonic() + 12
        while process.poll() is None and time.monotonic() < deadline:
            try:
                line = reader.read(max(0.05, deadline - time.monotonic()))
            except (TimeoutError, EOFError):
                break
            if json.loads(line).get("type") == "closed":
                break
    except (BrokenPipeError, OSError, ValueError, TimeoutError, EOFError):
        pass
    try:
        process.stdin.close()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


class PersistentTalkRelay:
    """One Gateway Talk session shared by all turns in a conversation."""
    def __init__(self):
        self.process = subprocess.Popen(
            ["node", str(RELAY)], cwd=str(ROOT), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=None,
        )
        self.reader = JsonLineReader(self.process.stdout)
        self.ready = False

    def close(self):
        stop_relay(self.process, self.reader)


def run(device, playback_device, seconds, gain_db, response_timeout, max_reply_seconds,
        record_only=False, save_capture=False, close_sound=None, cue_playback_device=None,
        input_wav=None, input_pcm=None, no_playback=False, save_reply=None,
        speech_end_capture=False, capture_start_timeout=10.0,
        capture_silence_ms=700, vad_threshold_dbfs=-42.0, max_capture_seconds=30.0,
        capture_open_sound=None, stream_catch_up_rate=4.0, relay_session=None,
        emit_result=True, include_reply_text=False, barge_in_enabled=False,
        barge_in_threshold_dbfs=-35.0):
    if speech_end_capture:
        if not device or input_wav or input_pcm is not None or record_only:
            raise ValueError("speech-end capture requires only a live device and Gateway mode")
        pcm24, capture_stats = None, {}
        status("speech_capture_armed", maxSeconds=max_capture_seconds,
               startTimeoutSeconds=capture_start_timeout, trailingSilenceMs=capture_silence_ms,
               streamCatchUpRate=stream_catch_up_rate)
    elif input_wav:
        if input_pcm is not None or record_only or save_capture:
            raise ValueError("--input-wav cannot be combined with a stdin clip or local-save mode")
        pcm24, capture_stats = load_wav(input_wav, gain_db)
        status("loaded_saved_capture", **capture_stats)
    elif input_pcm is not None:
        # A short barge-in can be a complete spoken interjection such as “yes”.
        # Accept 500 ms here; the stricter clip bounds remain for the standalone stdin mode.
        pcm24, capture_stats = load_pcm(
            input_pcm, gain_db, min_seconds=0.5, max_seconds=max_capture_seconds
        )
        if record_only or save_capture:
            capture_stats["recordingPath"] = str(save_local_wav(input_pcm))
        status("loaded_post_wake_capture", **capture_stats)
        play_capture_close_sound(cue_playback_device or playback_device, close_sound)
    else:
        try:
            pcm24, capture_stats = capture(device, seconds, gain_db,
                                           record_local=record_only or save_capture)
        except Exception:
            play_capture_close_sound(cue_playback_device or playback_device, close_sound)
            raise
        status("captured_locally", **capture_stats)
        play_capture_close_sound(cue_playback_device or playback_device, close_sound)
    if record_only:
        return output_result({"ok": True, "localOnly": True, **capture_stats}, emit_result)
    if not speech_end_capture:
        if len(pcm24) // 2 < 2400:
            raise RuntimeError("capture was too short")
        pcm24 = append_vad_tail_silence(pcm24)
    if relay_session is None:
        process = subprocess.Popen(
            ["node", str(RELAY)],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
        )
        reader = JsonLineReader(process.stdout)
    else:
        process = relay_session.process
        reader = relay_session.reader
    reply_stream = TalkAudioEventStream(max_reply_seconds * TALK_RATE * 2)
    reply_player = None
    first_reply_audio_logged = False
    first_audible_reply_audio_logged = False
    reply_completion_timed_out = False
    sender_thread = None
    sender_cancel = threading.Event()
    sender_done = threading.Event()
    sender_error = []
    provider_ready = bool(relay_session is not None and relay_session.ready)
    capture_thread = None
    barge_thread = None
    capture_stop = threading.Event()
    barge_stop = threading.Event()
    barge_in_started = threading.Event()
    barge_capture_ready = threading.Event()
    barge_capture_done = threading.Event()
    barge_capture_result = {}
    barge_cancel_requested = False
    barge_cancel_applied = False
    barge_player_stopped = False
    capture_result = {}
    capture_ready = threading.Event()
    capture_gate = threading.Event()
    if not capture_open_sound:
        capture_gate.set()
    live_queue_frames = math.ceil(
        (max_capture_seconds * 1000 + VAD_TAIL_SILENCE_MS) / INPUT_CHUNK_MS
    ) + 16
    live_audio_queue = queue.Queue(maxsize=live_queue_frames)
    live_capture_done = threading.Event()
    capture_finalized = False
    live_send_stats = {"encodedBytes": 0, "chunkCount": 0}
    seen_event_types = set()
    text_done_deadline = None
    gateway_agent_seen = False
    gateway_final_seen = False
    final_talk_text_done = False

    def finalize_live_capture():
        nonlocal capture_stats, capture_finalized
        if capture_finalized or not live_capture_done.is_set():
            return
        capture_finalized = True
        if "error" in capture_result:
            raise RuntimeError("live microphone speech capture failed") from capture_result["error"]
        raw, speech_stats = capture_result["value"]
        if not raw:
            capture_stats = speech_stats
            status("speech_capture_no_voice", **speech_stats)
            return
        _, input_stats = load_pcm(
            raw, gain_db, min_seconds=0.1, max_seconds=max_capture_seconds
        )
        capture_stats = {**input_stats, **speech_stats}
        if save_capture:
            capture_stats["recordingPath"] = str(save_local_wav(raw))
        status("captured_speech_end", **capture_stats)
        play_capture_close_sound(cue_playback_device or playback_device, close_sound)

    try:
        if speech_end_capture:
            def capture_live_speech():
                callback_frame_count = 0

                def queue_capture_frame(frame):
                    nonlocal callback_frame_count
                    callback_frame_count += 1
                    live_audio_queue.put(frame)

                try:
                    capture_result["value"] = capture_from_device(
                        device, gain_db=gain_db, threshold_dbfs=vad_threshold_dbfs,
                        silence_ms=capture_silence_ms, start_timeout=capture_start_timeout,
                        max_seconds=max_capture_seconds, stop_event=capture_stop,
                        on_audio_frame=queue_capture_frame, start_gate=capture_gate,
                        capture_ready=capture_ready,
                    )
                    raw, speech_stats = capture_result["value"]
                    if raw:
                        frame_bytes = INPUT_RATE * 2 * INPUT_CHUNK_MS // 1000
                        raw_frame_count = len(raw) // frame_bytes
                        vad_trimmed_frames = max(0, callback_frame_count - raw_frame_count)
                        target_tail_frames = math.ceil(VAD_TAIL_SILENCE_MS / INPUT_CHUNK_MS)
                        tail_padding_frames = max(0, target_tail_frames - vad_trimmed_frames)
                        speech_stats.update({
                            "streamCallbackFrames": callback_frame_count,
                            "streamRawFrames": raw_frame_count,
                            "streamVadTrimmedFrames": vad_trimmed_frames,
                            "streamTailPaddingMs": tail_padding_frames * INPUT_CHUNK_MS,
                        })
                        live_send_stats["tailPaddingFrames"] = tail_padding_frames
                        for _ in range(tail_padding_frames):
                            live_audio_queue.put(bytes(frame_bytes))
                except Exception as exc:
                    capture_result["error"] = exc
                finally:
                    live_audio_queue.put(None)
                    live_capture_done.set()
            capture_thread = threading.Thread(target=capture_live_speech, daemon=True)
            capture_thread.start()
            if capture_open_sound:
                if not capture_ready.wait(timeout=3):
                    if "error" in capture_result:
                        raise RuntimeError("microphone failed before the listening cue") from capture_result["error"]
                    raise TimeoutError("microphone did not become active before the listening cue")
                time.sleep(0.25)
                status("capture_device_settled")
                capture_gate.set()
                status("capture_and_cue_start")
                play_capture_open_sound(cue_playback_device or playback_device, capture_open_sound)
        if not provider_ready:
            deadline = time.monotonic() + 15
            while True:
                line = reader.read(max(0.05, deadline - time.monotonic()))
                message = json.loads(line)
                if message.get("type") == "ready":
                    audio = message.get("audio") or {}
                    if (audio.get("inputEncoding"), audio.get("inputSampleRateHz"),
                        audio.get("outputEncoding"), audio.get("outputSampleRateHz")) != (
                            "pcm16", TALK_RATE, "pcm16", TALK_RATE):
                        raise RuntimeError("Gateway Talk returned an unsupported audio format")
                    status("gateway_voice_selected", voice=message.get("resolvedVoice"))
                    break
                if message.get("type") == "talk.event":
                    event_type, _ = reply_stream.feed(message)
                    if isinstance(event_type, str) and event_type not in seen_event_types:
                        seen_event_types.add(event_type)
                        status("talk_event", eventType=event_type)
                    if event_type == "session.error":
                        raise RuntimeError("Gateway Talk session reported an error before input")
                    if event_type == "session.ready":
                        provider_ready = True
                        status("gateway_provider_ready")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Gateway Talk session did not become ready")

            ready_deadline = time.monotonic() + 15
            while not provider_ready:
                try:
                    line = reader.read(max(0.05, ready_deadline - time.monotonic()))
                except TimeoutError as exc:
                    raise TimeoutError("OpenAI Realtime session did not become ready") from exc
                message = json.loads(line)
                if message.get("type") == "talk.event":
                    event_type, _ = reply_stream.feed(message)
                    if isinstance(event_type, str) and event_type not in seen_event_types:
                        seen_event_types.add(event_type)
                        status("talk_event", eventType=event_type)
                    if event_type == "session.error":
                        raise RuntimeError("Gateway Talk session reported an error before input")
                    if event_type == "session.ready":
                        provider_ready = True
                        status("gateway_provider_ready")
                if time.monotonic() >= ready_deadline and not provider_ready:
                    raise TimeoutError("OpenAI Realtime session did not become ready")
            if relay_session is not None:
                relay_session.ready = True

        if speech_end_capture:
            audio_chunk_count = None
            encoded_bytes = 0

            def submit_live_audio_chunks():
                chunk_count = 0
                total_encoded_bytes = 0
                catch_up_chunk_count = 0
                next_send_at = time.monotonic()
                try:
                    while not sender_cancel.is_set():
                        try:
                            pcm16_frame = live_audio_queue.get(timeout=0.1)
                        except queue.Empty:
                            if live_capture_done.is_set():
                                break
                            continue
                        if pcm16_frame is None:
                            break
                        pcm_chunk = prepare_live_pcm_frame(pcm16_frame, gain_db)
                        audio_b64 = base64.b64encode(pcm_chunk).decode("ascii")
                        if len(audio_b64) > MAX_INPUT_BASE64_BYTES:
                            raise RuntimeError("live audio chunk exceeds Gateway Talk's accepted size")
                        catching_up = live_audio_queue.qsize() > 5
                        pacing_rate = stream_catch_up_rate if catching_up else 1.0
                        delay = next_send_at - time.monotonic()
                        if delay > 0 and sender_cancel.wait(delay):
                            break
                        send_line(process, {"type": "audio", "audioBase64": audio_b64})
                        total_encoded_bytes += len(audio_b64)
                        chunk_count += 1
                        if chunk_count == 1:
                            status("first_live_audio_chunk_sent", bytes=len(pcm_chunk))
                        if catching_up:
                            catch_up_chunk_count += 1
                        next_send_at = (max(time.monotonic(), next_send_at)
                                        + len(pcm_chunk) / (TALK_RATE * 2 * pacing_rate))
                except Exception as exc:
                    sender_error.append(exc)
                finally:
                    live_send_stats["encodedBytes"] = total_encoded_bytes
                    live_send_stats["chunkCount"] = chunk_count
                    live_send_stats["catchUpChunkCount"] = catch_up_chunk_count
                    sender_done.set()

            sender_thread = threading.Thread(target=submit_live_audio_chunks, daemon=True)
            sender_thread.start()
            send_deadline = time.monotonic() + capture_start_timeout + max_capture_seconds + VAD_TAIL_SILENCE_MS / 1000 + 15
        else:
            audio_chunks = list(iter_pcm16_chunks(pcm24))
            encoded_bytes = sum(len(base64.b64encode(chunk)) for chunk in audio_chunks)
            for pcm_chunk in audio_chunks:
                if len(base64.b64encode(pcm_chunk)) > MAX_INPUT_BASE64_BYTES:
                    raise RuntimeError("bounded input audio chunk exceeds Gateway Talk's accepted size")
            audio_chunk_count = len(audio_chunks)

            def submit_audio_chunks():
                try:
                    for pcm_chunk in audio_chunks:
                        if sender_cancel.is_set():
                            break
                        audio_b64 = base64.b64encode(pcm_chunk).decode("ascii")
                        send_line(process, {"type": "audio", "audioBase64": audio_b64})
                        if sender_cancel.wait(len(pcm_chunk) / (TALK_RATE * 2)):
                            break
                except Exception as exc:
                    sender_error.append(exc)
                finally:
                    sender_done.set()

            sender_thread = threading.Thread(target=submit_audio_chunks, daemon=True)
            sender_thread.start()
            send_deadline = time.monotonic() + len(pcm24) / (TALK_RATE * 2) + 15
        response_deadline = None
        audio_chunks_accepted = 0
        audio_accepted = False
        while not reply_stream.done or (speech_end_capture and not sender_done.is_set()):
            if speech_end_capture and not capture_finalized and live_capture_done.is_set():
                finalize_live_capture()
                raw = capture_result["value"][0]
                if not raw and sender_done.is_set():
                    return output_result({"ok": True, "captured": False, **capture_stats}, emit_result)
            if speech_end_capture and capture_finalized and not capture_result["value"][0] and sender_done.is_set():
                return output_result({"ok": True, "captured": False, **capture_stats}, emit_result)
            if (barge_in_enabled and device and not no_playback and
                    sender_done.is_set() and barge_thread is None):
                def monitor_barge_in():
                    try:
                        barge_capture_result["value"] = capture_from_device(
                            device, gain_db=gain_db, threshold_dbfs=barge_in_threshold_dbfs,
                            silence_ms=capture_silence_ms,
                            start_timeout=response_timeout + max_reply_seconds + 2,
                            max_seconds=max_capture_seconds, stop_event=barge_stop,
                            capture_ready=barge_capture_ready,
                            on_speech_start=barge_in_started.set,
                        )
                    except Exception as exc:
                        barge_capture_result["error"] = exc
                    finally:
                        barge_capture_done.set()
                barge_thread = threading.Thread(target=monitor_barge_in, daemon=True)
                barge_thread.start()
                status("barge_in_microphone_armed", thresholdDbfs=barge_in_threshold_dbfs)
            if barge_capture_ready.is_set():
                barge_capture_ready.clear()
                status("barge_in_microphone_open")
            if barge_in_started.is_set() and not barge_player_stopped:
                if reply_player:
                    reply_player.interrupt()
                barge_player_stopped = True
                status("barge_in_speech_detected")
            if barge_in_started.is_set() and not barge_cancel_requested and not barge_cancel_applied:
                send_line(process, {"type": "cancelOutput"})
                barge_cancel_requested = True
                status("barge_in_output_cancel_requested")
            now = time.monotonic()
            if reply_stream.text_done and sender_done.is_set():
                if gateway_agent_seen:
                    if gateway_final_seen and final_talk_text_done:
                        if text_done_deadline is None:
                            text_done_deadline = now + OUTPUT_AUDIO_DRAIN_MS / 1000
                    else:
                        text_done_deadline = None
                elif text_done_deadline is None:
                    # Allow delayed Gateway agent events to identify an interim Talk acknowledgement.
                    text_done_deadline = now + GATEWAY_EVENT_SETTLE_MS / 1000
                elif now >= text_done_deadline:
                    reply_stream.done = True
                    reply_stream.terminal_event = "output.text.done+audio-drain"
                    status("reply_audio_drain_complete", bytes=len(reply_stream.audio),
                           drainMs=GATEWAY_EVENT_SETTLE_MS,
                           gatewayFinalSeen=gateway_final_seen)
                    break
            if sender_error:
                raise RuntimeError("failed while submitting audio chunks") from sender_error[0]
            if sender_done.is_set() and response_deadline is None:
                if speech_end_capture:
                    encoded_bytes = live_send_stats["encodedBytes"]
                    audio_chunk_count = live_send_stats["chunkCount"]
                status("audio_submitted_to_relay", encodedBytes=encoded_bytes,
                       chunkCount=audio_chunk_count, chunkDurationMs=INPUT_CHUNK_MS,
                       tailSilenceMs=(live_send_stats.get("tailPaddingFrames", 0) * INPUT_CHUNK_MS
                                      if speech_end_capture else VAD_TAIL_SILENCE_MS),
                       catchUpChunks=live_send_stats.get("catchUpChunkCount", 0),
                       targetTailSilenceMs=VAD_TAIL_SILENCE_MS)
                if audio_chunk_count is not None and not audio_accepted and audio_chunks_accepted >= audio_chunk_count:
                    audio_accepted = True
                    status("gateway_accepted_audio", chunkCount=audio_chunks_accepted)
                response_deadline = time.monotonic() + response_timeout
            if not sender_done.is_set() and time.monotonic() >= send_deadline:
                raise TimeoutError("timed out while submitting paced input audio")
            deadline = response_deadline if response_deadline is not None else send_deadline
            if text_done_deadline is not None:
                deadline = min(deadline, text_done_deadline)
            read_timeout = max(0.05, deadline - time.monotonic())
            if speech_end_capture and not capture_finalized:
                read_timeout = min(read_timeout, 0.1)
            if barge_thread is not None and not barge_capture_done.is_set():
                read_timeout = min(read_timeout, 0.1)
            try:
                line = reader.read(read_timeout)
            except TimeoutError as exc:
                if speech_end_capture and not sender_done.is_set() and time.monotonic() < send_deadline:
                    continue
                if text_done_deadline is not None:
                    reply_stream.done = True
                    reply_stream.terminal_event = "output.text.done+audio-drain"
                    status("reply_audio_drain_complete", bytes=len(reply_stream.audio),
                           drainMs=OUTPUT_AUDIO_DRAIN_MS)
                    break
                if not sender_done.is_set():
                    raise TimeoutError("timed out while submitting paced input audio") from exc
                if gateway_agent_seen and (not gateway_final_seen or not final_talk_text_done):
                    raise TimeoutError("Gateway agent turn did not complete its final spoken reply") from exc
                if reply_stream.audio:
                    reply_completion_timed_out = True
                    status("reply_audio_stream_timeout", bytes=len(reply_stream.audio))
                    break
                if audio_chunks_accepted == 0:
                    raise TimeoutError("no Gateway audio-accepted acknowledgement before timeout") from exc
                if audio_chunks_accepted < audio_chunk_count:
                    raise TimeoutError(
                        f"Gateway accepted {audio_chunks_accepted} of {audio_chunk_count} audio chunks but returned no Talk response in time"
                    ) from exc
                if audio_accepted:
                    raise TimeoutError("Gateway accepted the bounded clip but returned no Talk response in time") from exc
                raise TimeoutError("Gateway did not acknowledge all input audio chunks") from exc
            message = json.loads(line)
            if message.get("type") == "audioAccepted":
                audio_chunks_accepted += 1
                if audio_chunk_count is not None and not audio_accepted and audio_chunks_accepted >= audio_chunk_count:
                    audio_accepted = True
                    status("gateway_accepted_audio", chunkCount=audio_chunks_accepted)
                continue
            if message.get("type") == "outputCancelResult":
                outcome = message.get("result")
                status("barge_in_output_cancel_result", result=outcome)
                if outcome == "applied":
                    barge_cancel_applied = True
                else:
                    barge_cancel_requested = False
                continue
            if message.get("type") == "gateway.event":
                gateway_event = message.get("event")
                payload = message.get("payload") or {}
                if gateway_event == "agent":
                    gateway_agent_seen = True
                    stream_name = payload.get("stream")
                    data = payload.get("data") or {}
                    phase = data.get("phase") if isinstance(data, dict) else None
                    if stream_name == "lifecycle" and phase in ("end", "complete", "completed"):
                        gateway_final_seen = True
                        status("gateway_agent_lifecycle_complete", phase=phase)
                    else:
                        status("gateway_agent_event", stream=stream_name if isinstance(stream_name, str) else None,
                               phase=phase if isinstance(phase, str) else None)
                    if text_done_deadline is not None and not gateway_final_seen:
                        text_done_deadline = None
                        status("gateway_agent_still_running")
                elif gateway_event == "chat":
                    gateway_agent_seen = True
                    if payload.get("state") == "final":
                        gateway_final_seen = True
                        status("gateway_final_answer_received")
                    elif text_done_deadline is not None:
                        text_done_deadline = None
                        status("gateway_chat_still_running", state=payload.get("state"))
                continue
            if message.get("type") == "talk.event":
                event_type, decoded = reply_stream.feed(message)
                if (event_type in ("output.audio.done", "turn.ended") and gateway_agent_seen and
                        not (gateway_final_seen and final_talk_text_done)):
                    reply_stream.done = False
                    reply_stream.terminal_event = None
                if isinstance(event_type, str) and event_type not in seen_event_types:
                    seen_event_types.add(event_type)
                    status("talk_event", eventType=event_type)
                if event_type == "session.error":
                    raise RuntimeError("Gateway Talk session reported an error")
                if event_type == "session.ready" and not provider_ready:
                    provider_ready = True
                    status("gateway_provider_ready")
                if event_type == "output.text.done":
                    status("assistant_reply_text_received", chars=len(reply_stream.assistant_text))
                    if gateway_final_seen:
                        final_talk_text_done = True
                        text_done_deadline = time.monotonic() + OUTPUT_AUDIO_DRAIN_MS / 1000
                        status("final_spoken_text_completed", chars=len(reply_stream.assistant_text))
                if event_type == "transcript.done":
                    status("user_transcript_received", chars=len(reply_stream.input_transcript))
                if decoded:
                    chunk_rms_dbfs, _ = pcm_level(decoded)
                    if chunk_rms_dbfs > ReplyAudioPlayer.SILENCE_DBFS and not first_audible_reply_audio_logged:
                        first_audible_reply_audio_logged = True
                        status("first_audible_reply_audio", bytes=len(decoded), chunkRmsDbfs=round(chunk_rms_dbfs, 1))
                    if not no_playback and not barge_in_started.is_set():
                        reply_player = reply_player or ReplyAudioPlayer(playback_device)
                        reply_player.write(decoded)
                    if not first_reply_audio_logged:
                        first_reply_audio_logged = True
                        status("first_reply_audio_chunk", bytes=len(decoded), playback=not no_playback)

        reply_audio = reply_stream.audio
        if not reply_audio and not reply_stream.assistant_text.strip() and not barge_in_started.is_set():
            raise RuntimeError("Talk completed without reply audio or finalized assistant text")
        if sender_thread:
            sender_thread.join(timeout=3)
            if sender_thread.is_alive():
                raise TimeoutError("paced audio sender did not finish after the Talk turn ended")
        if sender_error:
            raise RuntimeError("failed while submitting audio chunks") from sender_error[0]
        status("reply_audio_received", bytes=len(reply_audio), streamed=True,
               terminalEvent=reply_stream.terminal_event,
               completionTimedOut=reply_completion_timed_out)
        if len(reply_audio) % 2:
            raise RuntimeError("Gateway returned an incomplete PCM16 audio frame")
        playable_audio = trim_silence(reply_audio)
        if save_reply:
            if not reply_audio and not barge_in_started.is_set():
                raise RuntimeError("Gateway returned no reply audio to save")
            if reply_audio:
                reply_path = save_reply_wav(playable_audio, save_reply)
                status("reply_audio_saved", path=str(reply_path), sampleRateHz=TALK_RATE,
                       durationSeconds=round(len(playable_audio) / (TALK_RATE * 2), 2),
                       streamDurationSeconds=round(len(reply_audio) / (TALK_RATE * 2), 2))

        if relay_session is None:
            send_line(process, {"type": "close"})
            deadline = time.monotonic() + 12
            while process.poll() is None:
                try:
                    line = reader.read(max(0.05, deadline - time.monotonic()))
                except (TimeoutError, EOFError):
                    break
                if json.loads(line).get("type") == "closed":
                    break
                if time.monotonic() >= deadline:
                    break
            try:
                process.stdin.close()
            except OSError:
                pass
            process.wait(timeout=10)

        if barge_thread:
            if not barge_in_started.is_set():
                barge_stop.set()
            barge_thread.join(timeout=max_capture_seconds + 3 if barge_in_started.is_set() else 3)
            if barge_thread.is_alive():
                barge_stop.set()
                barge_thread.join(timeout=3)
            if "error" in barge_capture_result:
                status("barge_in_capture_failed", error=str(barge_capture_result["error"]))
        barge_pcm = (barge_capture_result.get("value") or (None, {}))[0] if barge_in_started.is_set() else None
        if barge_pcm:
            status("barge_in_capture_complete", bytes=len(barge_pcm))
        if reply_player:
            reply_player.finish(max_reply_seconds + 10, flush_tail=True)
            status("reply_playback_finished", bytes=len(reply_audio))
        reply_rms_dbfs, reply_peak = pcm_level(reply_audio)
        local_tts_used = reply_peak < 3 or reply_rms_dbfs < -55.0
        if local_tts_used and not barge_pcm:
            status("gateway_reply_pcm_silent", rmsDbfs=round(reply_rms_dbfs, 1), peak=reply_peak,
                   textChars=len(reply_stream.assistant_text))
            if not no_playback:
                speak_local_reply(reply_stream.assistant_text, playback_device)
            else:
                status("local_tts_suppressed", reason="no_playback_requested")
        result = {
            "ok": True,
            "submitted": True,
            "captured": True,
            "spokenReplySeconds": round(len(playable_audio) / (TALK_RATE * 2), 2),
            "replyStreamSeconds": round(len(reply_audio) / (TALK_RATE * 2), 2),
            "replyTerminalEvent": reply_stream.terminal_event,
            "replyCompletionTimedOut": reply_completion_timed_out,
            "localTtsFallback": local_tts_used,
            "assistantTextChars": len(reply_stream.assistant_text),
            "assistantReplyText": reply_stream.assistant_text if (save_reply or include_reply_text) else None,
            "replyAudioPath": str(reply_path) if save_reply else None,
            "interrupted": bool(barge_pcm),
            "bargeInPcm": barge_pcm,
            "inputTranscriptChars": len(reply_stream.input_transcript),
            "inputTranscript": reply_stream.input_transcript if include_reply_text else None,
            "replyAudioRmsDbfs": round(reply_rms_dbfs, 1),
            "replyAudioPeak": reply_peak,
            **capture_stats,
        }
        return output_result(result, emit_result)
    finally:
        if capture_thread and capture_thread.is_alive():
            capture_stop.set()
            capture_thread.join(timeout=3)
        if barge_thread and barge_thread.is_alive():
            barge_stop.set()
            barge_thread.join(timeout=3)
        if sender_thread and sender_thread.is_alive():
            sender_cancel.set()
            sender_thread.join(timeout=3)
            if sender_thread.is_alive() and process.poll() is None:
                process.terminate()
                sender_thread.join(timeout=3)
        try:
            if relay_session is None:
                stop_relay(process, reader)
        finally:
            if reply_player:
                try:
                    reply_player.finish(max_reply_seconds + 10, flush_tail=True)
                except Exception as exc:
                    status("reply_playback_cleanup_failed", error=str(exc))


def run_conversation(args):
    """Run the wake turn and follow-ups through one persistent Talk session."""
    relay_session = PersistentTalkRelay()
    turn_results = []
    started_at = time.monotonic()
    wav_turns = args.input_wav_turn or []
    pending_pcm = None
    total_turn_limit = len(wav_turns) if wav_turns else args.max_followup_turns + 1
    recording_dir = create_conversation_recording_dir() if args.save_conversation_audio else None
    recording_manifest = recording_dir / "manifest.json" if recording_dir else None
    conversation_id = recording_dir.name if recording_dir else None
    started_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    recording_turns = []
    if recording_manifest:
        write_conversation_manifest(recording_manifest, conversation_id, started_iso, recording_turns)
    try:
        for turn_index in range(total_turn_limit):
            elapsed = time.monotonic() - started_at
            remaining = args.conversation_window_seconds - elapsed
            if remaining <= 0:
                break
            use_wav = bool(wav_turns)
            input_wav = wav_turns[turn_index] if use_wav else None
            input_pcm = pending_pcm
            pending_pcm = None
            start_timeout = args.capture_start_timeout if turn_index == 0 else min(args.followup_idle_timeout, remaining)
            capture_cue = None if use_wav or input_pcm is not None else (
                args.capture_open_sound if turn_index == 0 else args.followup_open_sound
            )
            turn_result = run(
                args.device, args.playback_device, args.seconds, args.gain_db,
                args.response_timeout, args.max_reply_seconds,
                record_only=False, save_capture=(args.save_capture or args.save_conversation_audio),
                close_sound=args.capture_close_sound,
                cue_playback_device=args.cue_playback_device,
                input_wav=input_wav, input_pcm=input_pcm, no_playback=args.no_playback,
                speech_end_capture=(not use_wav and input_pcm is None),
                capture_start_timeout=start_timeout,
                capture_silence_ms=args.capture_silence_ms,
                vad_threshold_dbfs=args.vad_threshold_dbfs,
                max_capture_seconds=args.max_capture_seconds,
                capture_open_sound=capture_cue,
                stream_catch_up_rate=args.stream_catch_up_rate,
                relay_session=relay_session, emit_result=False,
                include_reply_text=args.include_reply_text,
                save_reply=(recording_dir / f"turn-{turn_index + 1:02d}-reply.wav") if recording_dir else None,
                barge_in_enabled=(args.barge_in and not use_wav),
                barge_in_threshold_dbfs=args.barge_in_threshold_dbfs,
            )
            barge_pcm = turn_result.pop("bargeInPcm", None)
            turn_result["interruptedBySpeech"] = bool(barge_pcm)
            turn_results.append(turn_result)
            if recording_manifest:
                input_path = turn_result.get("recordingPath")
                recording_turns.append({
                    "turn": turn_index + 1,
                    "inputAudio": manifest_audio_path(input_path),
                    "replyAudio": f"{recording_dir.relative_to(ROOT)}/turn-{turn_index + 1:02d}-reply.wav"
                    if turn_result.get("replyAudioPath") else None,
                    "ok": bool(turn_result.get("ok")),
                    "captured": bool(turn_result.get("captured")),
                    "interruptedBySpeech": bool(barge_pcm),
                })
                write_conversation_manifest(recording_manifest, conversation_id, started_iso, recording_turns)
            if barge_pcm:
                relay_session.close()
                relay_session = PersistentTalkRelay()
                pending_pcm = barge_pcm
                continue
            if not turn_result.get("ok") or turn_result.get("captured") is False:
                break
            if turn_index + 1 < total_turn_limit and args.inter_turn_gap_ms:
                time.sleep(args.inter_turn_gap_ms / 1000)
    finally:
        relay_session.close()

    completed_turns = sum(1 for result in turn_results if result.get("submitted") and result.get("captured"))
    result = {
        "ok": bool(turn_results) and all(result.get("ok") for result in turn_results),
        "persistentTalkSession": True,
        "completedTurns": completed_turns,
        "turnCount": len(turn_results),
        "turns": turn_results,
    }
    if recording_manifest:
        result["recordingManifest"] = str(recording_manifest)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="ALSA capture device for live microphone capture")
    parser.add_argument("--input-wav", type=Path,
                        help="send an existing 16 kHz mono 16-bit WAV without opening the microphone")
    parser.add_argument("--conversation", action="store_true",
                        help="keep one Gateway Talk session open across the wake turn and follow-ups")
    parser.add_argument("--input-wav-turn", type=Path, action="append", default=[],
                        help="synthetic/test turn WAV; repeat with --conversation to exercise session carryover")
    parser.add_argument("--input-pcm-stdin", action="store_true",
                        help="read a bounded post-wake 16 kHz mono PCM clip from stdin")
    parser.add_argument("--speech-end-capture", action="store_true",
                        help="capture from the live mic until speech ends while the Gateway session starts")
    parser.add_argument("--capture-start-timeout", type=float, default=10.0)
    parser.add_argument("--capture-silence-ms", type=int, default=700)
    parser.add_argument("--vad-threshold-dbfs", type=float, default=-42.0)
    parser.add_argument("--max-capture-seconds", type=float, default=30.0)
    parser.add_argument("--no-playback", action="store_true",
                        help="receive and measure reply audio without playing it")
    parser.add_argument("--save-reply", type=Path,
                        help="save Gateway reply PCM as a 24 kHz mono WAV")
    parser.add_argument("--playback-device", default="plughw:2,0")
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--gain-db", type=float, default=6.0,
                        help="software input gain applied to the bounded clip before upload (0 to 12 dB)")
    parser.add_argument("--response-timeout", type=float, default=180.0)
    parser.add_argument("--max-reply-seconds", type=int, default=180)
    parser.add_argument("--record-only", action="store_true",
                        help="save this post-wake clip privately on the Pi and do not contact Gateway")
    parser.add_argument("--save-capture", action="store_true",
                        help="also save a private local WAV copy while sending the clip to Gateway")
    parser.add_argument("--save-conversation-audio", action="store_true",
                        help="save each microphone question and Gateway audio reply in a private conversation folder")
    parser.add_argument("--capture-close-sound", type=Path,
                        help="play this sound immediately when the bounded microphone capture ends")
    parser.add_argument("--capture-open-sound", type=Path,
                        help="arm microphone capture before playing the listening cue")
    parser.add_argument("--followup-open-sound", type=Path,
                        help="cue played after the microphone is armed for each follow-up turn")
    parser.add_argument("--followup-idle-timeout", type=float, default=12.0)
    parser.add_argument("--conversation-window-seconds", type=float, default=300.0)
    parser.add_argument("--max-followup-turns", type=int, default=12)
    parser.add_argument("--inter-turn-gap-ms", type=int, default=0,
                        help="test-only wait after a reply before the next synthetic/live turn")
    parser.add_argument("--include-reply-text", action="store_true",
                        help="include transcript/reply text in output; restrict to synthetic test WAVs")
    parser.add_argument("--stream-catch-up-rate", type=float, default=4.0,
                        help="test-only pace multiplier while streamed audio backlog exceeds 500 ms")
    parser.add_argument("--barge-in", action="store_true",
                        help="keep the microphone open during replies and interrupt on user speech")
    parser.add_argument("--barge-in-threshold-dbfs", type=float, default=-35.0,
                        help="speech threshold for interrupting a spoken reply")
    parser.add_argument("--cue-playback-device",
                        help="ALSA output device for the capture-end cue")
    args = parser.parse_args()
    if not 1.0 <= args.seconds <= MAX_CAPTURE_SECONDS:
        parser.error("--seconds must be between 1 and 30")
    if args.input_wav and args.input_pcm_stdin:
        parser.error("--input-wav and --input-pcm-stdin are mutually exclusive")
    if args.conversation:
        if args.input_wav or args.input_pcm_stdin or args.record_only:
            parser.error("--conversation cannot be combined with single-turn clip or local-only modes")
        if args.input_wav_turn and args.device:
            parser.error("--conversation accepts either --device or --input-wav-turn inputs, not both")
        if not args.device and not args.input_wav_turn:
            parser.error("--conversation requires --device or at least one --input-wav-turn")
        if args.include_reply_text and not args.input_wav_turn:
            parser.error("--include-reply-text is restricted to synthetic --input-wav-turn tests")
        if args.barge_in and (not args.device or args.input_wav_turn):
            parser.error("--barge-in requires live microphone input, not synthetic WAV turns")
        if not -60.0 <= args.barge_in_threshold_dbfs <= -20.0:
            parser.error("--barge-in-threshold-dbfs must be between -60 and -20")
        if not 1.0 <= args.followup_idle_timeout <= 120.0:
            parser.error("--followup-idle-timeout must be between 1 and 120")
        if not 30.0 <= args.conversation_window_seconds <= 1800.0:
            parser.error("--conversation-window-seconds must be between 30 and 1800")
        if not 1 <= args.max_followup_turns <= 100:
            parser.error("--max-followup-turns must be between 1 and 100")
        if not 0 <= args.inter_turn_gap_ms <= 60_000:
            parser.error("--inter-turn-gap-ms must be between 0 and 60000")
    elif (args.input_wav_turn or args.followup_open_sound or args.include_reply_text or
          args.save_conversation_audio or args.barge_in):
        parser.error("conversation-only options require --conversation")
    if not args.device and not args.input_wav and not args.input_pcm_stdin and not args.conversation:
        parser.error("--device is required unless an input clip is provided")
    if args.speech_end_capture and (args.input_wav or args.input_pcm_stdin):
        parser.error("--speech-end-capture requires a live microphone")
    if args.speech_end_capture and (not 1 <= args.capture_start_timeout <= 60 or not 200 <= args.capture_silence_ms <= 3000 or not 1 <= args.max_capture_seconds <= 30 or not -70 <= args.vad_threshold_dbfs <= -15):
        parser.error("speech-end capture values are out of range")
    if not 0.0 <= args.gain_db <= 12.0:
        parser.error("--gain-db must be between 0 and 12")
    if not 5.0 <= args.response_timeout <= 180.0:
        parser.error("--response-timeout must be between 5 and 180")
    if not 1 <= args.max_reply_seconds <= 180:
        parser.error("--max-reply-seconds must be between 1 and 180")
    if args.record_only and args.save_capture:
        parser.error("--record-only and --save-capture are mutually exclusive")
    if args.capture_close_sound and not args.cue_playback_device:
        parser.error("--capture-close-sound requires --cue-playback-device")
    if args.capture_open_sound and not (args.speech_end_capture or args.conversation):
        parser.error("--capture-open-sound requires --speech-end-capture")
    if args.capture_open_sound and not args.cue_playback_device:
        parser.error("--capture-open-sound requires --cue-playback-device")
    if not 1.0 <= args.stream_catch_up_rate <= 4.0:
        parser.error("--stream-catch-up-rate must be between 1 and 4")
    input_pcm = None
    if args.input_pcm_stdin:
        input_pcm = sys.stdin.buffer.read(INPUT_RATE * 2 * MAX_CAPTURE_SECONDS + 1)
        if len(input_pcm) > INPUT_RATE * 2 * MAX_CAPTURE_SECONDS:
            parser.error("stdin wake capture exceeds the 30-second limit")
    try:
        if args.conversation:
            result = run_conversation(args)
            print(json.dumps(result), flush=True)
        else:
            run(args.device, args.playback_device, args.seconds, args.gain_db,
                args.response_timeout, args.max_reply_seconds,
                record_only=args.record_only, save_capture=args.save_capture,
                close_sound=args.capture_close_sound,
                cue_playback_device=args.cue_playback_device,
                input_wav=args.input_wav, input_pcm=input_pcm,
                no_playback=args.no_playback, save_reply=args.save_reply,
                speech_end_capture=args.speech_end_capture,
                capture_start_timeout=args.capture_start_timeout,
                capture_silence_ms=args.capture_silence_ms,
                vad_threshold_dbfs=args.vad_threshold_dbfs,
                max_capture_seconds=args.max_capture_seconds,
                capture_open_sound=args.capture_open_sound,
                stream_catch_up_rate=args.stream_catch_up_rate)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
