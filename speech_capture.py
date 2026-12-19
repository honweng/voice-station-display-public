#!/usr/bin/env python3
"""Bounded microphone capture that ends after speech plus trailing silence."""
import math
import subprocess
import time
from collections import deque

import numpy as np

RATE = 16_000
FRAME_MS = 100
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2


class SpeechEndCapture:
    def __init__(self, *, gain_db=12.0, threshold_dbfs=-42.0,
                 silence_ms=700, start_timeout=10.0, max_seconds=30.0,
                 pre_roll_ms=250, retain_tail_ms=180, on_audio_frame=None,
                 on_speech_start=None):
        self.gain = 10 ** (gain_db / 20.0)
        self.threshold = float(threshold_dbfs)
        self.silence_frames_needed = max(1, math.ceil(silence_ms / FRAME_MS))
        self.start_timeout = float(start_timeout)
        self.max_frames = max(1, math.ceil(max_seconds * 1000 / FRAME_MS))
        self.pre_roll = deque(maxlen=max(1, math.ceil(pre_roll_ms / FRAME_MS)))
        self.retain_tail_frames = max(0, math.ceil(retain_tail_ms / FRAME_MS))
        self.frames = []
        self.started = False
        self.above_frames = 0
        self.silence_frames = 0
        self.elapsed_frames = 0
        self.speech_start_elapsed = None
        self.done_reason = None
        self.level_dbfs = -240.0
        self.on_audio_frame = on_audio_frame
        self.on_speech_start = on_speech_start

    def _emit_audio_frame(self, frame):
        if self.on_audio_frame is not None:
            self.on_audio_frame(frame)

    def feed(self, frame):
        if self.done_reason:
            return True
        if len(frame) != FRAME_BYTES:
            raise ValueError("speech capture expects exact 100 ms PCM16 frames")
        self.elapsed_frames += 1
        samples = np.frombuffer(frame, dtype="<i2").astype(np.float32)
        rms = float(np.sqrt(np.mean((samples * self.gain / 32768.0) ** 2)))
        self.level_dbfs = 20 * math.log10(max(rms, 1e-12))
        is_speech = self.level_dbfs >= self.threshold
        if not self.started:
            self.pre_roll.append(frame)
            self.above_frames = self.above_frames + 1 if is_speech else 0
            if self.above_frames >= 2:
                self.started = True
                self.speech_start_elapsed = self.elapsed_frames - 2
                if self.on_speech_start is not None:
                    self.on_speech_start()
                self.frames.extend(self.pre_roll)
                for buffered_frame in self.pre_roll:
                    self._emit_audio_frame(buffered_frame)
                self.pre_roll.clear()
                self.silence_frames = 0
        else:
            self.frames.append(frame)
            self._emit_audio_frame(frame)
            self.silence_frames = 0 if is_speech else self.silence_frames + 1
            if self.silence_frames >= self.silence_frames_needed:
                keep = self.retain_tail_frames
                if keep < self.silence_frames:
                    del self.frames[-(self.silence_frames - keep):]
                self.done_reason = "speech_end"
        if self.started and len(self.frames) >= self.max_frames:
            self.done_reason = "max_duration"
        elif not self.started and self.elapsed_frames * FRAME_MS >= self.start_timeout * 1000:
            self.done_reason = "start_timeout"
        return bool(self.done_reason)

    def result(self):
        raw = b"".join(self.frames)
        return raw, {
            "captureReason": self.done_reason,
            "speechStarted": self.started,
            "capturedSeconds": round(len(raw) / (RATE * 2), 2),
            "speechStartAfterSeconds": (round((self.speech_start_elapsed or 0) * FRAME_MS / 1000, 2)
                                         if self.started else None),
            "silenceEndMs": self.silence_frames * FRAME_MS,
            "vadThresholdDbfs": self.threshold,
            "lastFrameLevelDbfs": round(self.level_dbfs, 1),
        }


def capture_from_device(device, *, gain_db=12.0, threshold_dbfs=-42.0,
                        silence_ms=700, start_timeout=10.0, max_seconds=30.0,
                        stop_event=None, on_audio_frame=None, start_gate=None,
                        capture_ready=None, on_speech_start=None):
    command = ["arecord", "-q", "-D", device, "-f", "S16_LE", "-r", str(RATE),
               "-c", "1", "-t", "raw"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    capture = SpeechEndCapture(gain_db=gain_db, threshold_dbfs=threshold_dbfs,
                               silence_ms=silence_ms, start_timeout=start_timeout,
                               max_seconds=max_seconds,
                               on_audio_frame=on_audio_frame,
                               on_speech_start=on_speech_start)
    try:
        assert process.stdout is not None
        while stop_event is None or not stop_event.is_set():
            frame = process.stdout.read(FRAME_BYTES)
            if not frame:
                raise RuntimeError("microphone stream ended during speech capture")
            if len(frame) != FRAME_BYTES:
                continue
            if capture_ready is not None and not capture_ready.is_set():
                capture_ready.set()
            if start_gate is not None and not start_gate.is_set():
                continue
            if capture.feed(frame):
                break
        if stop_event is not None and stop_event.is_set() and not capture.done_reason:
            capture.done_reason = "cancelled"
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
    raw, stats = capture.result()
    return (raw if capture.started else None), stats
