#!/usr/bin/env python3
"""Offline Hey Assistant detector. It emits state events; it never uploads audio."""

import argparse
import base64
import datetime as dt
import json
import subprocess
import sys
import uuid
import wave
from pathlib import Path

import numpy as np
import sherpa_onnx


ROOT = Path(__file__).resolve().parent
MODEL = ROOT / "models" / "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
STEM = "epoch-12-avg-2-chunk-16-left-64.int8.onnx"
RATE = 16_000
CHUNK_BYTES = 3_200  # 100 ms, 16-bit mono PCM


def spotter(keywords_threshold=0.25, keywords_score=1.0):
    return sherpa_onnx.KeywordSpotter(
        tokens=str(MODEL / "tokens.txt"),
        encoder=str(MODEL / f"encoder-{STEM}"),
        decoder=str(MODEL / f"decoder-{STEM}"),
        joiner=str(MODEL / f"joiner-{STEM}"),
        keywords_file=str(ROOT / "keywords.txt"),
        num_threads=1,
        keywords_score=keywords_score,
        keywords_threshold=keywords_threshold,
        provider="cpu",
    )


def emit_wake(seq):
    event = {
        "version": 1,
        "seq": seq,
        "ts": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": "voice-wake",
        "state": "listening",
        "correlationId": str(uuid.uuid4()),
        "wakePhrase": "Hey Assistant",
    }
    print(json.dumps(event, separators=(",", ":")), flush=True)


def emit_capture(pcm):
    """Pass post-wake PCM to the local bridge over its pipe, never through logs."""
    event = {
        "type": "wakeCapture",
        "sampleRateHz": RATE,
        "audioBase64": base64.b64encode(pcm).decode("ascii"),
    }
    print(json.dumps(event, separators=(",", ":")), flush=True)


def feed(kws, stream, pcm, seq, gain_db=0.0):
    if not pcm:
        return seq, False
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    if gain_db:
        samples = np.clip(samples * (10 ** (gain_db / 20)), -1.0, 1.0)
    stream.accept_waveform(RATE, samples)
    while kws.is_ready(stream):
        kws.decode_stream(stream)
        result = kws.get_result(stream)
        if result:
            seq += 1
            emit_wake(seq)
            kws.reset_stream(stream)
            return seq, True
    return seq, False


def from_wav(kws, path, gain_db=0.0):
    with wave.open(str(path), "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, RATE):
            raise ValueError("WAV must be mono, 16-bit PCM, 16000 Hz")
        stream = kws.create_stream()
        seq = 0
        while chunk := wav.readframes(CHUNK_BYTES // 2):
            seq, _ = feed(kws, stream, chunk, seq, gain_db)
        seq, _ = feed(kws, stream, bytes(int(0.7 * RATE) * 2), seq, gain_db)
        return seq


def from_device(kws, device, gain_db=0.0, capture_seconds=0.0):
    command = [
        "arecord", "-q", "-D", device, "-f", "S16_LE",
        "-r", str(RATE), "-c", "1", "-t", "raw",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        stream = kws.create_stream()
        seq = 0
        capture_bytes = round(RATE * 2 * capture_seconds)
        captured = bytearray()
        woke = False
        intentional_stop = False
        try:
            while chunk := process.stdout.read(CHUNK_BYTES):
                if woke:
                    take = min(len(chunk), capture_bytes - len(captured))
                    captured.extend(chunk[:take])
                    if len(captured) >= capture_bytes:
                        emit_capture(bytes(captured))
                        intentional_stop = True
                        break
                    continue
                seq, woke = feed(kws, stream, chunk, seq, gain_db)
                if woke and not capture_bytes:
                    intentional_stop = True
                    break
        except KeyboardInterrupt:
            intentional_stop = True
        finally:
            if process.poll() is None:
                process.terminate()
            return_code = process.wait(timeout=5)
            if return_code not in (0, -15) and not intentional_stop:
                raise RuntimeError(f"arecord exited with status {return_code}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="load model and process silence")
    mode.add_argument("--wav", type=Path, help="read a local 16 kHz mono PCM WAV")
    mode.add_argument("--device", help="capture from an explicit ALSA device")
    parser.add_argument("--gain-db", type=float, default=0.0, help="software boost for local wake detection (0 to 12 dB)")
    parser.add_argument("--capture-seconds", type=float, default=0.0,
                        help="capture a bounded post-wake PCM clip for the local bridge")
    parser.add_argument("--keywords-threshold", type=float, default=0.25,
                        help="wake trigger probability threshold (lower values are more sensitive)")
    parser.add_argument("--keywords-score", type=float, default=1.0,
                        help="wake phrase boost score (higher values make it easier to trigger)")
    args = parser.parse_args()
    if not 0.0 <= args.gain_db <= 12.0:
        parser.error("--gain-db must be between 0 and 12")
    if not 0.0 <= args.capture_seconds <= 5.0:
        parser.error("--capture-seconds must be between 0 and 5")
    if not 0.05 <= args.keywords_threshold <= 0.95:
        parser.error("--keywords-threshold must be between 0.05 and 0.95")
    if not 0.5 <= args.keywords_score <= 4.0:
        parser.error("--keywords-score must be between 0.5 and 4.0")

    kws = spotter(args.keywords_threshold, args.keywords_score)
    if args.check:
        stream = kws.create_stream()
        _, triggered = feed(kws, stream, bytes(RATE * 2), 0)
        if triggered:
            raise RuntimeError("wake model triggered on silence")
        print("Hey Assistant model loaded; one second of silence processed locally.", file=sys.stderr)
    elif args.wav:
        from_wav(kws, args.wav, args.gain_db)
    else:
        from_device(kws, args.device, args.gain_db, args.capture_seconds)


if __name__ == "__main__":
    main()
