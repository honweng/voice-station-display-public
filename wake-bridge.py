#!/usr/bin/env python3
"""Connect Hey Assistant to cue playback, speech-ended capture, and Gateway Talk."""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from speech_capture import capture_from_device

ALLOWED = {"idle", "listening", "thinking", "speaking", "error", "sleep"}
ROOT = Path(__file__).resolve().parent
DEFAULT_OPEN = None
DEFAULT_ALTERNATE_OPEN = None
DEFAULT_CLOSE = None
DEFAULT_FOLLOWUP = None
DEFAULT_ERROR = None
GATEWAY_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{40,}$")


def cache_gateway_auth_token():
    supplied = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
    if GATEWAY_TOKEN_RE.fullmatch(supplied):
        print("wake-bridge: using the supplied Gateway auth token", file=sys.stderr, flush=True)
        return
    started = time.perf_counter()
    result = subprocess.run(
        ["script", "-qec", "openclaw gateway auth-token --show", "/dev/null"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", result.stdout or "")
    lines = [line.strip() for line in clean.splitlines()]
    tokens = [line for line in lines if GATEWAY_TOKEN_RE.fullmatch(line)]
    if result.returncode != 0 or len(tokens) != 1:
        raise RuntimeError("local Gateway token lookup failed")
    os.environ["OPENCLAW_GATEWAY_TOKEN"] = tokens[0]
    elapsed_ms = round((time.perf_counter() - started) * 1000)
    print(f"wake-bridge: cached Gateway auth once at startup ({elapsed_ms} ms)",
          file=sys.stderr, flush=True)


def play_sound(device, sound):
    if not sound:
        return
    try:
        subprocess.run(["aplay", "-q", "-D", device, str(sound)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"wake-bridge: sound playback failed: {exc}", file=sys.stderr)


def emit_state(seq, state):
    if state not in ALLOWED:
        return seq
    seq += 1
    event = {
        "version": 1,
        "seq": seq,
        "ts": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": "voice-bridge",
        "state": state,
        "correlationId": str(uuid.uuid4()),
    }
    print(json.dumps(event, separators=(",", ":")), flush=True)
    return seq


def forward(stream, playback_device, open_sound, bridge_seq, *, play_open_sound=True):
    detector_seq = 0
    for line in stream:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            print(f"wake-bridge: ignored invalid detector JSON: {exc}", file=sys.stderr)
            continue
        if event.get("version") != 1 or event.get("state") not in ALLOWED:
            if event.get("type") == "wakeCapture":
                print("wake-bridge: ignored legacy fixed-duration capture frame", file=sys.stderr)
                continue
            print("wake-bridge: ignored event outside state contract", file=sys.stderr)
            continue
        try:
            seq = int(event.get("seq", 0))
        except (TypeError, ValueError):
            print("wake-bridge: ignored invalid sequence", file=sys.stderr)
            continue
        if seq <= detector_seq:
            print("wake-bridge: ignored non-increasing sequence", file=sys.stderr)
            continue
        detector_seq = seq
        bridge_seq += 1
        event["seq"] = bridge_seq
        event["source"] = "voice-bridge"
        print(json.dumps(event, separators=(",", ":")), flush=True)
        if event.get("state") == "listening":
            if play_open_sound:
                play_sound(playback_device, open_sound)
            return True, bridge_seq
    return False, bridge_seq


def capture_speech(device, args, *, start_timeout, label):
    pcm, stats = capture_from_device(
        device, gain_db=args.wake_gain_db,
        threshold_dbfs=args.vad_threshold_dbfs,
        silence_ms=args.capture_silence_ms,
        start_timeout=start_timeout,
        max_seconds=args.capture_seconds,
    )
    print("wake-bridge: speech capture " + json.dumps({"turn": label, **stats}, separators=(",", ":")),
          file=sys.stderr, flush=True)
    return pcm


def run_turn(args, pcm, playback_device, realtime_playback_device, *, start_timeout=10.0,
             open_sound=None):
    helper = str(ROOT / "realtime-capture.py")
    if args.realtime:
        helper_command = [
            args.python, helper, "--device", args.device, "--speech-end-capture",
            "--capture-start-timeout", str(start_timeout),
            "--capture-silence-ms", str(args.capture_silence_ms),
            "--vad-threshold-dbfs", str(args.vad_threshold_dbfs),
            "--max-capture-seconds", str(args.capture_seconds),
            "--playback-device", realtime_playback_device,
            "--gain-db", str(args.wake_gain_db),
            "--cue-playback-device", playback_device,
        ]
        if not args.no_close_sound:
            helper_command.extend(["--capture-close-sound", str(args.close_sound)])
        if open_sound:
            helper_command.extend(["--capture-open-sound", str(open_sound)])
        if args.save_capture or args.save_conversation_audio:
            helper_command.append("--save-capture")
        input_data = None
    else:
        if pcm is None:
            raise ValueError("record-only turn needs captured PCM")
        helper_command = [
            args.python, helper, "--input-pcm-stdin", "--record-only",
            "--gain-db", str(args.wake_gain_db),
            "--cue-playback-device", playback_device,
        ]
        if not args.no_close_sound:
            helper_command.extend(["--capture-close-sound", str(args.close_sound)])
        input_data = pcm
    result = subprocess.run(helper_command, input=input_data, stdout=subprocess.PIPE, check=False)
    if result.returncode:
        print("wake-bridge: Talk turn failed", file=sys.stderr, flush=True)
        return False
    try:
        response = json.loads(result.stdout.decode("utf-8").splitlines()[-1])
    except (IndexError, UnicodeDecodeError, json.JSONDecodeError):
        print("wake-bridge: Talk helper returned no result", file=sys.stderr, flush=True)
        return False
    if args.realtime and response.get("captured") is False:
        print("wake-bridge: no speech before capture timeout", file=sys.stderr, flush=True)
        return None
    if not response.get("ok"):
        print("wake-bridge: Talk helper reported a failed turn", file=sys.stderr, flush=True)
        return False
    return True


def run_realtime_conversation(args, playback_device, realtime_playback_device, open_sound=None):
    """Delegate one whole wake/follow-up conversation to one persistent Talk session."""
    helper = str(ROOT / "realtime-capture.py")
    helper_command = [
        args.python, helper, "--conversation", "--device", args.device,
        "--capture-start-timeout", str(args.capture_start_timeout),
        "--followup-idle-timeout", str(args.followup_idle_timeout),
        "--conversation-window-seconds", str(args.conversation_window_seconds),
        "--max-followup-turns", str(args.max_followup_turns),
        "--capture-silence-ms", str(args.capture_silence_ms),
        "--vad-threshold-dbfs", str(args.vad_threshold_dbfs),
        "--max-capture-seconds", str(args.capture_seconds),
        "--playback-device", realtime_playback_device,
        "--gain-db", str(args.wake_gain_db),
        "--capture-open-sound", str(open_sound or args.open_sound),
        "--followup-open-sound", str(args.followup_open_sound),
        "--cue-playback-device", playback_device,
    ]
    if args.barge_in:
        helper_command.append("--barge-in")
    if not args.no_close_sound:
        helper_command.extend(["--capture-close-sound", str(args.close_sound)])
    if args.save_capture:
        helper_command.append("--save-capture")
    if args.save_conversation_audio:
        helper_command.append("--save-conversation-audio")
    result = subprocess.run(helper_command, stdout=subprocess.PIPE, check=False)
    if result.returncode:
        print("wake-bridge: persistent Talk conversation failed", file=sys.stderr, flush=True)
        return False
    try:
        response = json.loads(result.stdout.decode("utf-8").splitlines()[-1])
    except (IndexError, UnicodeDecodeError, json.JSONDecodeError):
        print("wake-bridge: persistent Talk helper returned no result", file=sys.stderr, flush=True)
        return False
    if not response.get("ok"):
        print("wake-bridge: persistent Talk helper reported a failed conversation", file=sys.stderr, flush=True)
        return False
    if response.get("completedTurns", 0) == 0:
        print("wake-bridge: no speech before capture timeout", file=sys.stderr, flush=True)
        return None
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", required=True)
    parser.add_argument("--playback-device")
    parser.add_argument("--open-sound", type=Path, default=DEFAULT_OPEN)
    parser.add_argument("--alternate-open-sound", type=Path, default=DEFAULT_ALTERNATE_OPEN,
                        help="optional second wake acknowledgement, alternated with --open-sound")
    parser.add_argument("--close-sound", type=Path, default=DEFAULT_CLOSE)
    parser.add_argument("--no-close-sound", action="store_true",
                        help="disable the listening-close cue after microphone capture")
    parser.add_argument("--followup-open-sound", type=Path, default=DEFAULT_FOLLOWUP)
    parser.add_argument("--sleep-sound", type=Path)
    parser.add_argument("--error-sound", type=Path, default=DEFAULT_ERROR,
                        help="sound played when a voice or Gateway error is detected")
    parser.add_argument("--realtime", action="store_true", help="submit speech-ended post-wake turns to OpenAI Gateway Realtime")
    parser.add_argument("--save-capture", action="store_true", help="save private WAV copies of Gateway-bound clips")
    parser.add_argument("--save-conversation-audio", action="store_true",
                        help="save each microphone question and Gateway audio reply privately")
    parser.add_argument("--barge-in", action="store_true",
                        help="allow user speech to interrupt assistant audio playback")
    parser.add_argument("--record-only", action="store_true", help="save speech-ended clips privately without contacting Gateway")
    parser.add_argument("--continuous", action="store_true", help="re-arm the local wake detector after each conversation")
    parser.add_argument("--wake-gain-db", type=float, default=0.0, help="software gain for wake detection and Gateway input (0 to 12 dB)")
    parser.add_argument("--wake-threshold", type=float, default=0.25,
                        help="wake trigger probability threshold (lower values are more sensitive)")
    parser.add_argument("--wake-keyword-score", type=float, default=1.0,
                        help="wake phrase boost score (higher values make it easier to trigger)")
    parser.add_argument("--capture-seconds", type=float, default=30.0, help="maximum speech capture duration before a turn is submitted")
    parser.add_argument("--capture-start-timeout", type=float, default=10.0, help="seconds to wait for speech after the wake cue")
    parser.add_argument("--capture-silence-ms", type=int, default=700, help="trailing silence that closes a spoken turn")
    parser.add_argument("--vad-threshold-dbfs", type=float, default=-42.0, help="speech threshold after microphone gain")
    parser.add_argument("--followup-idle-timeout", type=float, default=12.0, help="seconds of silence before the conversation sleeps")
    parser.add_argument("--conversation-window-seconds", type=float, default=300.0, help="maximum continuous conversation window")
    parser.add_argument("--max-followup-turns", type=int, default=12, help="maximum follow-up turns before returning to wake mode")
    parser.add_argument("--wake-script", default="wake-word-detector.py")
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args()
    if not 0.0 <= args.wake_gain_db <= 12.0:
        parser.error("--wake-gain-db must be between 0 and 12")
    if not 0.05 <= args.wake_threshold <= 0.95:
        parser.error("--wake-threshold must be between 0.05 and 0.95")
    if not 0.5 <= args.wake_keyword_score <= 4.0:
        parser.error("--wake-keyword-score must be between 0.5 and 4.0")
    if not 1.0 <= args.capture_seconds <= 30.0:
        parser.error("--capture-seconds must be between 1 and 30")
    if not 1.0 <= args.capture_start_timeout <= 60.0 or not 1.0 <= args.followup_idle_timeout <= 120.0:
        parser.error("capture start and follow-up idle timeouts are out of range")
    if not 200 <= args.capture_silence_ms <= 3000:
        parser.error("--capture-silence-ms must be between 200 and 3000")
    if not -70.0 <= args.vad_threshold_dbfs <= -15.0:
        parser.error("--vad-threshold-dbfs must be between -70 and -15")
    if not 30.0 <= args.conversation_window_seconds <= 1800.0:
        parser.error("--conversation-window-seconds must be between 30 and 1800")
    if not 1 <= args.max_followup_turns <= 100:
        parser.error("--max-followup-turns must be between 1 and 100")
    if args.record_only and (args.realtime or args.save_capture):
        parser.error("--record-only cannot be combined with --realtime or --save-capture")
    if args.save_capture and not args.realtime:
        parser.error("--save-capture requires --realtime")
    if args.save_conversation_audio and not args.realtime:
        parser.error("--save-conversation-audio requires --realtime")
    if not args.realtime and not args.record_only:
        parser.error("choose --realtime or --record-only")

    playback_device = args.playback_device or args.device
    realtime_playback_device = playback_device
    if realtime_playback_device.startswith("hw:"):
        realtime_playback_device = "plughw:" + realtime_playback_device[3:]
    if args.realtime:
        try:
            cache_gateway_auth_token()
        except Exception:
            print("wake-bridge: Gateway token prefetch failed; relay will use its fallback path",
                  file=sys.stderr, flush=True)

    command = [args.python, args.wake_script, "--device", args.device,
               "--gain-db", str(args.wake_gain_db),
               "--keywords-threshold", str(args.wake_threshold),
               "--keywords-score", str(args.wake_keyword_score)]
    bridge_seq = 0
    wake_count = 0
    while True:
        wake_open_sound = (args.open_sound if wake_count % 2 == 0 or not args.alternate_open_sound
                           else args.alternate_open_sound)
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=None, text=True) as child:
            assert child.stdout is not None
            try:
                woke, bridge_seq = forward(
                    child.stdout, playback_device, wake_open_sound, bridge_seq,
                    play_open_sound=not args.realtime,
                )
            finally:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)
        if not woke:
            if child.returncode != 0:
                raise RuntimeError(f"wake detector exited with status {child.returncode}")
            break

        wake_count += 1
        if args.realtime:
            turn_ok = run_realtime_conversation(args, playback_device, realtime_playback_device,
                                                open_sound=wake_open_sound)
        else:
            pcm = capture_speech(args.device, args, start_timeout=args.capture_start_timeout, label="wake")
            if pcm is None:
                bridge_seq = emit_state(bridge_seq, "sleep")
                play_sound(playback_device, args.sleep_sound)
                if not args.continuous:
                    break
                continue
            turn_ok = run_turn(args, pcm, playback_device, realtime_playback_device)
        if turn_ok is False:
            bridge_seq = emit_state(bridge_seq, "error")
            play_sound(playback_device, args.error_sound)
            if args.continuous:
                print("wake-bridge: error cue played; returning to wake listening without entering sleep",
                      file=sys.stderr, flush=True)
                continue
            break
        bridge_seq = emit_state(bridge_seq, "sleep")
        play_sound(playback_device, args.sleep_sound)
        if not args.continuous:
            break


if __name__ == "__main__":
    main()
