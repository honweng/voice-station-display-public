#!/usr/bin/env python3
"""Opt-in launcher using GPT-Live's own interruption handling."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
spec = importlib.util.spec_from_file_location("station_wake", root / "wake-bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)

_token = None
_refreshing = False
_last_attempt = float("-inf")
_lock = threading.Lock()
_token_pattern = re.compile(r"^[A-Za-z0-9_-]{40,}$")


def refresh_token():
    """Resolve the local credential once, retaining it only in process memory."""
    global _token, _refreshing, _last_attempt
    with _lock:
        if _refreshing or time.monotonic() - _last_attempt < 30:
            return
        _refreshing = True
        _last_attempt = time.monotonic()

    def resolve():
        global _token, _refreshing
        value = None
        try:
            env = os.environ.copy()
            env["PATH"] = str(Path.home() / ".npm-global/bin") + os.pathsep + env.get("PATH", "/usr/bin:/bin")
            result = subprocess.run(
                ["script", "-qec", "openclaw gateway auth-token --show", "/dev/null"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=30, check=False)
            text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", result.stdout.decode(errors="replace"))
            candidates = [line.strip() for line in text.splitlines() if _token_pattern.fullmatch(line.strip())]
            if result.returncode == 0 and len(candidates) == 1:
                value = candidates[0]
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            with _lock:
                if value:
                    _token = value
                _refreshing = False
            print("station-token-cache: " + ("ready" if value else "refresh failed"),
                  file=sys.stderr, flush=True)

    threading.Thread(target=resolve, daemon=True).start()


def native_conversation(args, playback_device, realtime_playback_device, open_sound=None):
    if args.save_capture or args.save_conversation_audio:
        print("native duplex does not support recording exports", file=sys.stderr, flush=True)
        return False
    cmd = [args.python, str(root / "native-duplex.py"), "--project", str(root),
           "--device", args.device, "--playback-device", realtime_playback_device,
           "--cue-device", playback_device, "--gain-db", str(args.wake_gain_db),
           "--initial-idle-seconds", str(args.capture_start_timeout),
           "--idle-seconds", str(args.followup_idle_timeout)]
    if open_sound or args.open_sound:
        cmd.extend(["--open-sound", str(open_sound or args.open_sound)])
    env = os.environ.copy()
    with _lock:
        cached = _token
    if cached:
        env["OPENCLAW_GATEWAY_TOKEN"] = cached
    result = subprocess.run(cmd, env=env, capture_output=False, stdout=subprocess.PIPE)
    if result.returncode:
        # Refresh after failures to accommodate credential rotation.
        refresh_token()
        return False
    try:
        response = json.loads(result.stdout.decode().splitlines()[-1])
    except (IndexError, ValueError, UnicodeDecodeError):
        return False
    if not response.get("ok"):
        return False
    return True if response.get("completedTurns", 0) else None


bridge.run_realtime_conversation = native_conversation
if __name__ == "__main__":
    supplied = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "")
    if _token_pattern.fullmatch(supplied):
        _token = supplied
    else:
        refresh_token()
    bridge.main()
