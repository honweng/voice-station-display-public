"""Standalone Assistant low-refresh preview. USB is opt-in; no voice integration."""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime
import json
import math
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
import threading
import time

from PIL import Image, ImageDraw, ImageFont
import numpy as np

from display_engine.clock import ClockConfig, SleepClock
from display_engine.engine import AnimationEngine, THEME_LAYOUTS, _speaking_mouth
from display_engine.renderer import PillowRenderer
from display_engine.turzx import _header

SIZE = (480, 320)
MOUTH = (190, 204, 291, 255)
SYMBOLS = (380, 0, 480, 110)
STATUS = (120, 285, 360, 320)
FOX_STROKE_WIDTH = 5
STATES = ("awake", "listening", "thinking", "speaking", "sleep", "deep_sleep")
PREVIEW_STATES = STATES + ("starting", "voice_offline")


class LowRefresh:
    """Cache static faces; animate only a mouth or a pair of symbols."""
    def __init__(self, theme="neon_fox"):
        self.theme = theme
        self.renderer = PillowRenderer(theme=theme, glow_radius=0, glow_strength=0,
                                       fox_stroke_width=FOX_STROKE_WIDTH)
        engine = AnimationEngine(theme=theme)
        self.faces = {}
        idle_snap = None
        for state in ("idle", "sleeping"):
            engine.set_expression(state, now=0, duration=0)
            snap = engine.update(now=0)
            snap["sleep_symbols"] = []
            if state == "idle":
                idle_snap = deepcopy(snap)
            self.faces[state] = self.renderer.render(snap)
        snap = idle_snap
        snap["mouth"]["visibility"] = 0
        self.mouth_base = self.renderer.render(snap).convert("RGBA")
        self.mouth_frames = []
        for i in range(9):
            frame = self.mouth_base.copy()
            mouth = _speaking_mouth(THEME_LAYOUTS[theme], i / 8)
            mouth["x"] = 240
            self.renderer._draw_mouth(frame, mouth, safe_top=205 if theme == "neon_fox" else None)
            self.mouth_frames.append(frame.convert("RGB").crop(MOUTH))
        self.glyphs = {}
        for char in ("?", "Z", "z"):
            for size in (14, 20, 25, 34):
                font = ImageFont.load_default(size=size * 3)
                tile = Image.new("RGBA", (size * 4, size * 4))
                ImageDraw.Draw(tile).text((size * 2, size * 2), char, font=font,
                                          fill="#60DFFF", anchor="mm",
                                          stroke_width=round(size * 3 * .03))
                if char == "?":
                    tile = tile.rotate(-14, resample=Image.Resampling.BICUBIC)
                self.glyphs[char, size] = tile.resize((size * 4 // 3, size * 4 // 3),
                                                       Image.Resampling.LANCZOS)
        self.clock = SleepClock(theme, ClockConfig(), now=0)
        self.mini = self.faces["sleeping"].resize((101, 67), Image.Resampling.LANCZOS)
        self.clock_key = None
        self.clock_frame = None

    @staticmethod
    def window(state):
        if state in ("starting", "voice_offline"):
            return STATUS
        if state == "speaking":
            return MOUTH
        if state in ("thinking", "sleep"):
            return SYMBOLS
        return None

    @staticmethod
    def layout(state):
        return "awake" if state in ("awake", "listening", "thinking", "speaking",
                                    "starting", "voice_offline") else state

    def render(self, state, elapsed, local=None):
        if state not in PREVIEW_STATES:
            raise ValueError("unknown state")
        if state == "deep_sleep":
            local = local or datetime.now().astimezone()
            key = local.strftime("%Y-%m-%d %H:%M")
            if key != self.clock_key:
                self.clock_frame = self.clock._text(local).copy()
                self.clock_frame.paste(self.mini, (190, 174))
                self.clock_key = key
            # Shift the complete cached composition once per minute. The
            # clock helper clamps offsets to keep every element on screen.
            return self.clock._shift(self.clock_frame, elapsed)
        frame = self.faces["sleeping" if state == "sleep" else "idle"].copy()
        if state in ("starting", "voice_offline"):
            text = "Starting…" if state == "starting" else "Voice offline"
            color = "#54858D" if state == "starting" else "#FFAA44"
            ImageDraw.Draw(frame).text((240, 302), text, font=ImageFont.load_default(size=15),
                                       fill=color, anchor="mm")
        elif state == "speaking":
            # A visual loop runs for the entire speaking state. No audio
            # amplitude is required. The short rest avoids constant motion.
            phase = max(0, elapsed) % 3.4
            opening = math.sin(math.pi * (phase % 1.4) / 1.4) ** 2 if phase < 2.8 else 0
            index = round(opening * 8)
            frame.paste(self.mouth_frames[index], MOUTH[:2])
        elif state in ("thinking", "sleep"):
            frame = frame.convert("RGBA")
            chars = ("?", "?") if state == "thinking" else ("Z", "z")
            for i, char in enumerate(chars):
                phase = (elapsed / (3.2 if state == "thinking" else 4.0) + i * .42) % 1
                size = (34, 20)[i]
                glyph = self.glyphs[char, size]
                # Fade the solid glyph itself, with no halo or breathing.
                alpha = round(255 * math.sin(math.pi * phase) ** 2)
                glyph = glyph.copy()
                glyph.putalpha(glyph.getchannel("A").point(lambda v: v * alpha // 255))
                x = round(404 + i * 38 + phase * 4 - glyph.width / 2)
                y = round(72 - phase * 30 + i * 8 - glyph.height / 2)
                frame.alpha_composite(glyph, (x, y))
            frame = frame.convert("RGB")
        return frame


def demo_step(t):
    state = STATES[int(t // 8) % len(STATES)]
    elapsed = t % 8
    return state, elapsed


def export_preview(model, output, fps):
    frames = []
    for n in range(round(48 * fps)):
        state, elapsed = demo_step(n / fps)
        # Fixed date/time makes the deep-sleep preview deterministic.
        frames.append(model.render(state, elapsed, datetime(2026, 12, 17, 20, 0)))
    frames[0].save(output, save_all=True, append_images=frames[1:],
                   duration=round(1000 / fps), loop=0, optimize=False)


def aligned_box(box):
    """Expand a region to whole 64-byte RGB565 rows (32 pixels)."""
    if box is None:
        return (0, 0, 480, 320)
    x, y, right, bottom = box
    return (max(0, x // 32 * 32), max(0, y),
            min(480, (right + 31) // 32 * 32), min(320, bottom))


class AlignedSerialTransport:
    """Best-effort pacing over CDC serial; USB packet boundaries remain OS-owned."""
    def __init__(self, serial, blank_on_full=False):
        self.serial = serial
        self.blank_on_full = blank_on_full

    def write(self, data):
        if self.serial.write(data) != len(data):
            raise OSError("Incomplete display transfer")
        self.serial.flush()

    def send(self, frame, box=None):
        box = aligned_box(box)
        x, y, right, bottom = box
        if not (0 <= x < right <= 480 and 0 <= y < bottom <= 320):
            raise ValueError("Invalid display region")
        full = box == (0, 0, 480, 320)
        rgb = np.asarray(frame.crop(box).convert("RGB"), dtype=np.uint16)
        pixels = ((rgb[:, :, 0] >> 3) << 11) | ((rgb[:, :, 1] >> 2) << 5) | (rgb[:, :, 2] >> 3)
        data = pixels.astype("<u2", copy=False).tobytes()
        if len(data) % 64:
            raise ValueError("Bitmap is not aligned to 64 bytes")
        if full and self.blank_on_full:
            self.write(_header(108))
            time.sleep(.05)
        self.write(_header(197, x, y, right - 1, bottom - 1))
        time.sleep(.03)
        for offset in range(0, len(data), 3840):
            self.write(data[offset:offset + 3840])
        time.sleep(.05)
        if full and self.blank_on_full:
            self.write(_header(109))
            time.sleep(.05)


def run_usb(model, args):
    if args.driver_path:
        sys.path.insert(0, str(Path(args.driver_path).resolve()))
    from library.lcd.lcd_comm_rev_a import LcdCommRevA, Orientation

    lcd = LcdCommRevA(com_port=args.port)
    try:
        lcd.lcd_serial.write_timeout = 3
        if args.reset:
            lcd.Reset()  # Recovery only. Shows the TURZX startup screen.
        lcd.InitializeComm()
        lcd.SetBrightness(10)
        lcd.SetOrientation(Orientation.LANDSCAPE)
        lcd.ScreenOn()
        time.sleep(.5)
        transport = AlignedSerialTransport(lcd.lcd_serial, getattr(args, "blank_on_full", False))
        start = time.monotonic()
        old = None
        old_frame = None
        events = SimpleQueue()
        live_state = "starting"
        state_started = start
        if getattr(args, "events_stdin", False):
            def read_events():
                for line in sys.stdin:
                    try:
                        event = json.loads(line)
                        state = event["state"]
                        state = {"ready": "awake", "offline": "voice_offline"}.get(state, state)
                        if state in PREVIEW_STATES:
                            events.put(state)
                    except (ValueError, TypeError, KeyError):
                        print("Ignoring invalid preview event", file=sys.stderr)
            threading.Thread(target=read_events, daemon=True).start()
        while time.monotonic() - start < args.seconds:
            tick = time.monotonic()
            elapsed_total = tick - start
            state, elapsed = demo_step(elapsed_total)
            if getattr(args, "events_stdin", False):
                while True:
                    try:
                        new_state = events.get_nowait()
                    except Empty:
                        break
                    if new_state != live_state:
                        live_state, state_started = new_state, tick
                state, elapsed = live_state, tick - state_started
            elif args.state:
                state, elapsed = args.state, elapsed_total
            frame = model.render(state, elapsed)
            if old is None or model.layout(old) != model.layout(state):
                transport.send(frame)
            elif frame.tobytes() != old_frame.tobytes():
                # On a state change erase the previous overlay as well as
                # drawing the new one. Never leave old symbols on screen.
                boxes = {box for box in (model.window(old), model.window(state)) if box}
                if not boxes:
                    transport.send(frame)
                else:
                    for box in sorted(boxes):
                        region = aligned_box(box)
                        if frame.crop(region).tobytes() != old_frame.crop(region).tobytes():
                            transport.send(frame, region)
                            time.sleep(.05)
            else:
                old = state
                time.sleep(1 / args.fps)
                continue
            lcd.lcd_serial.flush()
            old, old_frame = state, frame
            time.sleep(max(.15, 1 / args.fps - (time.monotonic() - tick)))
    finally:
        lcd.closeSerial()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--export", help="write a local GIF; no USB access")
    p.add_argument("--usb", action="store_true", help="explicitly enable the Rev A panel")
    p.add_argument("--driver-path", help="root of turing-smart-screen-python checkout")
    p.add_argument("--port", default="/dev/ttyACM0")
    p.add_argument("--theme", choices=("neon_fox", "robot"), default="neon_fox")
    p.add_argument("--state", choices=PREVIEW_STATES, help="hold one state during the USB test")
    p.add_argument("--events-stdin", action="store_true",
                   help="read preview state events as JSON lines during USB test")
    p.add_argument("--reset", action="store_true", help="reset panel once before USB test")
    p.add_argument("--blank-on-full", action="store_true",
                   help="turn the screen off during full-frame transfers (may flicker)")
    p.add_argument("--fps", type=float, default=2)
    p.add_argument("--seconds", type=float, default=96)
    args = p.parse_args()
    if not .5 <= args.fps <= 3 or args.seconds <= 0:
        p.error("fps must be 0.5–3 and seconds must be positive")
    if not args.export and not args.usb:
        p.error("choose --export or --usb")
    if args.reset and not args.usb:
        p.error("--reset requires --usb")
    if args.blank_on_full and not args.usb:
        p.error("--blank-on-full requires --usb")
    if args.events_stdin and (not args.usb or args.state):
        p.error("--events-stdin requires --usb and cannot be combined with --state")
    model = LowRefresh(args.theme)
    if args.export:
        export_preview(model, args.export, args.fps)
    if args.usb:
        run_usb(model, args)


if __name__ == "__main__":
    main()
