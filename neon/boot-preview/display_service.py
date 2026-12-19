"""Independent boot splash and sleep preview for the Rev A USB display."""
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time

from PIL import Image
from low_refresh import AlignedSerialTransport, LowRefresh, aligned_box
from display_engine.turzx import RevADisplay


class SpeechReceiver:
    def __init__(self):
        runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        self.path = Path(runtime) / "voice-station-display" / "events.sock"
        self.path.unlink(missing_ok=True)
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.socket.bind(str(self.path))
        self.path.chmod(0o600)
        self.socket.setblocking(False)
        self.until = 0.0

    def speaking(self, now):
        for _ in range(128):
            try:
                message = self.socket.recv(256)
            except BlockingIOError:
                break
            try:
                value = float(json.loads(message)["speakingUntil"])
                if value == 0 or now < value < now + 300:
                    self.until = value
            except (ValueError, TypeError, KeyError):
                continue
        return now < self.until

    def close(self):
        self.socket.close()
        self.path.unlink(missing_ok=True)


class BridgeStateTail:
    """Follow only lifecycle fields in the bridge's existing output."""
    def __init__(self, path=None):
        self.path = path or Path.home() / ".local/state/voice-station/bridge.log"
        self.stream = None
        self.pending = b""
        self._open()

    def _open(self):
        try:
            self.stream = self.path.open("rb")
            self.stream.seek(0, 2)  # Never replay an old conversation.
            self.pending = b""
        except OSError:
            self.stream = None

    def poll(self):
        if self.stream is None:
            self._open()
            return []
        try:
            current = self.path.stat()
            opened = os.fstat(self.stream.fileno())
            if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                self.close()
                self._open()
                return []
            if current.st_size < self.stream.tell():
                self.stream.seek(0)
                self.pending = b""
            data = self.stream.read(65536)
        except OSError:
            self.close()
            return []
        lines = (self.pending + data).split(b"\n")
        self.pending = lines.pop()[-65536:]
        states = []
        for line in lines:
            if not line.startswith(b"{"):
                continue
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            if (event.get("version") == 1
                    and event.get("source") == "voice-bridge"
                    and event.get("state") in ("listening", "sleep", "error", "idle")):
                states.append(event["state"])
            elif (event.get("stage") in ("native_user_transcript_received", "native_progress_ack")
                  or (event.get("stage") == "native_agent_lifecycle" and event.get("phase") == "start")):
                states.append("thinking")
            elif (event.get("stage") == "native_spoken_answer_complete"
                  or (event.get("stage") == "native_spoken_segment_complete" and not event.get("agentBusy"))):
                states.append("answer_ready")
        return states

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


class BridgeDisplayLifecycle:
    """An explicit bridge sleep event takes precedence over the boot timer."""
    def __init__(self):
        self.sleep_at = None
        self.turn_active = False
        self.thinking = False
        self.thinking_at = 0

    def consume(self, states, now):
        for state in states:
            if state == "sleep":
                self.sleep_at, self.turn_active = now, False
                self.thinking = False
            elif state == "listening":
                self.sleep_at, self.turn_active = None, True
                self.thinking = False
            elif state in ("error", "idle"):
                self.sleep_at, self.turn_active = None, False
                self.thinking = False
            elif state == "thinking":
                if not self.thinking:
                    self.thinking_at = now
                self.thinking = True
            elif state == "answer_ready":
                self.thinking = False

    def override(self, activity, now, deep):
        if activity == "conversation":
            return ("thinking", max(0, now - self.thinking_at)) if self.thinking else None
        if self.sleep_at is not None:
            elapsed = max(0, now - self.sleep_at)
            return ("deep_sleep" if elapsed >= deep else "sleep", elapsed)
        if self.thinking:
            return ("thinking", max(0, now - self.thinking_at))
        if self.turn_active:
            return ("awake", 0)
        return None


def descendants(pid):
    """Read only this user's bridge process tree."""
    todo, seen = [pid], set()
    while todo:
        current = todo.pop()
        if current <= 0 or current in seen:
            continue
        seen.add(current)
        base = Path("/proc") / str(current)
        try:
            args = (base / "cmdline").read_bytes().split(b"\0")
            children = (base / "task" / str(current) / "children").read_text().split()
            todo.extend(int(child) for child in children)
            yield base, [os.fsdecode(arg) for arg in args if arg]
        except (OSError, ValueError):
            continue


def bridge_activity(pid):
    """The detector loads Sherpa before arecord opens its capture device."""
    detector = False
    capture = False
    conversation = False
    for base, args in descendants(pid):
        names = {Path(arg).name for arg in args[:2]}
        detector |= "wake-word-detector.py" in names
        conversation |= "native-duplex.py" in names
        if args and Path(args[0]).name == "arecord":
            try:
                capture |= any(os.readlink(fd).startswith("/dev/snd/pcmC")
                               and os.readlink(fd).endswith("c")
                               for fd in (base / "fd").iterdir())
            except OSError:
                pass
    return "conversation" if conversation else "ready" if detector and capture else "starting"


def bridge_pid():
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "voice-station.service",
             "--property=MainPID", "--value"], capture_output=True, text=True,
            timeout=2, check=True)
        return int(result.stdout.strip() or "0")
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


class BootLifecycle:
    def __init__(self, light=30, deep=300):
        if not 0 < light < deep:
            raise ValueError("sleep timeouts must be positive and ordered")
        self.light, self.deep = light, deep
        self.last_ready = None
        self.previous = "starting"
        self.mode_started = 0
        self.mode = "starting"

    def update(self, activity, now):
        if activity == "starting":
            self.last_ready = None
            mode = "starting"
        elif activity == "conversation":
            self.last_ready = None
            mode = "awake"
        elif activity == "ready":
            if self.last_ready is None:
                self.last_ready = now
            idle = now - self.last_ready
            mode = "deep_sleep" if idle >= self.deep else "sleep" if idle >= self.light else "awake"
        else:
            raise ValueError("unknown activity")
        if mode != self.mode:
            self.mode, self.mode_started = mode, now
        self.previous = activity
        return mode, max(0, now - self.mode_started)


class ScreenPowerPolicy:
    """Turn off the panel after continuous deep sleep, wake on local activity."""
    def __init__(self, deep_seconds=1800):
        if deep_seconds <= 0:
            raise ValueError("screen-off timeout must be positive")
        self.deep_seconds = deep_seconds
        self.deep_since = None
        self.off = False

    def update(self, state, now):
        if state == "deep_sleep":
            if self.deep_since is None:
                self.deep_since = now
            if not self.off and now - self.deep_since >= self.deep_seconds:
                self.off = True
                return "off"
        else:
            self.deep_since = None
        if self.off and state in ("awake", "listening", "thinking", "speaking"):
            self.off = False
            return "on"
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theme", choices=("neon_fox", "robot"), default="robot")
    parser.add_argument("--light-seconds", type=float, default=30)
    parser.add_argument("--deep-seconds", type=float, default=300)
    parser.add_argument("--screen-off-deep-seconds", type=float, default=1800,
                        help="seconds in deep sleep before switching the panel off")
    parser.add_argument("--port")
    parser.add_argument("--check", action="store_true", help="inspect readiness without opening USB")
    parser.add_argument("--make-splash", action="store_true", help="cache the initial splash without USB")
    args = parser.parse_args()
    lifecycle = BootLifecycle(args.light_seconds, args.deep_seconds)
    power = ScreenPowerPolicy(args.screen_off_deep_seconds)
    splash_path = Path(__file__).with_name("starting-" + args.theme + ".png")
    if args.make_splash:
        LowRefresh(args.theme).render("starting", 0).save(splash_path)
        return
    if args.check:
        print(bridge_activity(bridge_pid()))
        return

    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    display = RevADisplay(args.port)
    # Wait for USB enumeration without resetting the controller.
    while not stopping:
        from display_engine.turzx import find_ports
        ports = find_ports()
        if args.port or len(ports) == 1:
            break
        time.sleep(3)
    if stopping:
        return
    display.open()
    receiver = None
    tail = None
    try:
        receiver = SpeechReceiver()
        tail = BridgeStateTail()
        bridge_display = BridgeDisplayLifecycle()
        display.set_brightness(70)
        display.screen_power(True)
        time.sleep(.5)
        transport = AlignedSerialTransport(display._serial)
        # Draw the splash first, even if the listener was ready before USB appeared.
        with Image.open(splash_path) as splash:
            frame = splash.convert("RGB")
        transport.send(frame)
        model = LowRefresh(args.theme)
        old_frame, old_state = frame, "starting"
        pid, next_pid_check = 0, 0
        brightness = 70
        while not stopping:
            now = time.monotonic()
            if now >= next_pid_check:
                pid, next_pid_check = bridge_pid(), now + 3
            activity = bridge_activity(pid)
            state, elapsed = lifecycle.update(activity, now)
            bridge_display.consume(tail.poll(), now)
            override = bridge_display.override(activity, now, lifecycle.deep) if pid else None
            if override is not None:
                state, elapsed = override
            speaking = receiver.speaking(now)
            if activity == "conversation" and speaking:
                state = "speaking"
            power_change = power.update(state, now)
            if power_change == "off":
                display.screen_power(False)
                display._serial.flush()
                print("display state: screen_off", flush=True)
            if power.off:
                # Keep listening for bridge events without sending USB frames.
                time.sleep(.25)
                continue
            force_frame = power_change == "on"
            if force_frame:
                display.screen_power(True)
                display._serial.flush()
            level = 12 if state == "deep_sleep" else 35 if state == "sleep" else 70
            if level != brightness:
                display.set_brightness(level)
                display._serial.flush()
                brightness = level
            frame = model.render(state, elapsed)
            if force_frame or (state != old_state and model.layout(state) != model.layout(old_state)):
                transport.send(frame)
            elif frame.tobytes() != old_frame.tobytes():
                boxes = {box for box in (model.window(old_state), model.window(state)) if box}
                if state == "deep_sleep" or old_state == "deep_sleep" or not boxes:
                    transport.send(frame)
                else:
                    for box in sorted(boxes):
                        region = aligned_box(box)
                        if frame.crop(region).tobytes() != old_frame.crop(region).tobytes():
                            transport.send(frame, region)
            if state != old_state:
                print("display state:", state, flush=True)
            old_frame, old_state = frame, state
            time.sleep(.25 if state != "deep_sleep" else .5)
    finally:
        if tail is not None:
            tail.close()
        if receiver is not None:
            receiver.close()
        display.close()


if __name__ == "__main__":
    main()
