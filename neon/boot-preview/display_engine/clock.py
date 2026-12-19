"""Display-only sleep lifecycle and cached landscape clock composition."""
from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime
import json
import math
from pathlib import Path
import time

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .engine import AnimationEngine
from .events import LifecycleAdapter
from .renderer import PillowRenderer


@dataclass
class ClockConfig:
    width: int = 480
    height: int = 320
    light_sleep_seconds: float = 30
    deep_sleep_seconds: float = 300
    transition_seconds: float = 1.2
    clock_x: int = 240
    clock_baseline: int = 145
    clock_box: tuple = (80, 60, 320, 100)
    clock_font_size: int = 88
    clock_font: str = "DejaVuSans-ExtraLight.ttf"
    clock_color: str = "#60DFFF"
    use_24_hour: bool = True
    date_x: int = 240
    date_baseline: int = 272
    date_font_size: int = 16
    date_font: str = "DejaVuSans.ttf"
    date_spacing: float = 2
    date_color: str = "#54858D"
    mini_x: int = 190
    mini_y: int = 174
    mini_scale: float = 0.21
    mini_stroke_expand: int = 5
    mini_brightness: float = 0.75
    mini_breath_depth: float = 0.20
    small_z_x: int = 279
    small_z_baseline: int = 189
    small_z_size: int = 14
    large_z_x: int = 291
    large_z_baseline: int = 178
    large_z_size: int = 19
    z_font: str = "DejaVuSans.ttf"
    z_color: str = "#60DFFF"
    z_drift_x: float = 2
    z_drift_y: float = 6
    z_opacity: float = 0.65
    sleep_breath_period: float = 5.5
    sleep_z_period: float = 3.2
    deep_z_period: float = 5.0
    shift_pixels: int = 10
    shift_seconds: float = 60
    active_brightness: int = 70
    light_brightness: int = 35
    deep_brightness: int = 12
    mini_fps: float = 5
    light_fps: float = 4
    active_fps: float = 15

    def __post_init__(self) -> None:
        if (self.width, self.height) != (480, 320):
            raise ValueError("Rev A landscape output must be 480 × 320")
        if not 0 < self.light_sleep_seconds < self.deep_sleep_seconds:
            raise ValueError("deep sleep must follow light sleep")
        if min(self.transition_seconds, self.shift_seconds, self.sleep_breath_period,
               self.sleep_z_period, self.deep_z_period, self.mini_fps, self.light_fps,
               self.active_fps, self.mini_scale) <= 0:
            raise ValueError("animation timing and scale must be positive")
        if not 0 <= self.shift_pixels <= 10 or not 0 < self.mini_scale <= 1:
            raise ValueError("invalid pixel shift or miniature scale")
        if any(not 0 <= v <= 100 for v in (self.active_brightness, self.light_brightness,
                                            self.deep_brightness)):
            raise ValueError("brightness must be a percentage")
        if self.mini_stroke_expand < 1 or self.mini_stroke_expand % 2 == 0:
            raise ValueError("mini_stroke_expand must be a positive odd number")
        if (not 0 < self.mini_brightness <= 1 or not 0 <= self.z_opacity <= 1
                or not 0 <= self.mini_breath_depth <= 1):
            raise ValueError("invalid opacity")
        x, y, w, h = self.clock_box
        if min(x, y, w, h) < 0 or x + w > self.width or y + h > self.height:
            raise ValueError("clock_box must fit the canvas")
        if (self.mini_x < 0 or self.mini_y < 0 or
                self.mini_x + round(480 * self.mini_scale) > self.width or
                self.mini_y + round(320 * self.mini_scale) > self.height):
            raise ValueError("miniature canvas must fit the screen")

    @classmethod
    def load(cls, path: str | None) -> ClockConfig:
        if not path:
            return cls()
        values = json.loads(Path(path).read_text(encoding="utf-8"))
        unknown = set(values) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"unknown clock settings: {sorted(unknown)}")
        return cls(**values)

def _font(name: str, size: int) -> ImageFont.ImageFont:
    for candidate in (name, "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


class SleepClock:
    """All text uses local wall time; animation and idle deadlines use monotonic time."""
    def __init__(self, theme: str = "neon_fox", config: ClockConfig | None = None,
                 *, now: float | None = None) -> None:
        self.config = config or ClockConfig()
        c = self.config
        self.theme = theme
        self.face = AnimationEngine(theme=theme, deep_sleep_after=1e12,
                                    sleep_breath_period=c.sleep_breath_period,
                                    sleep_z_period=c.sleep_z_period, deep_z_period=c.deep_z_period)
        self.mini = AnimationEngine(theme=theme, deep_sleep_after=1e12,
                                   sleep_breath_period=c.sleep_breath_period,
                                   sleep_z_period=c.sleep_z_period, deep_z_period=c.deep_z_period)
        self.renderer = PillowRenderer(theme=theme)
        self.lifecycle = LifecycleAdapter(self.face)
        self.clock_font = _font(c.clock_font, c.clock_font_size)
        self.date_font = _font(c.date_font, c.date_font_size)
        self.z_fonts = (_font(c.z_font, c.small_z_size), _font(c.z_font, c.large_z_size))
        self.last_activity = time.monotonic() if now is None else now
        self.busy = False
        self.mode = "active"
        self.mode_started = self.last_activity
        self._text_key = None
        self._text_layer = None
        self._light_frame = None
        self._mini_sleep_started = self.last_activity

    def consume(self, event: dict, *, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        state = event.get("state")
        old_mode = self.mode
        if old_mode in ("light", "deep") and state in ("idle", "sleep"):
            self.lifecycle.validate(event)
            return
        # Validate and update the full-size face first. No gateway call is made.
        self.lifecycle.consume(event, now=now)
        if state in ("idle", "sleep"):
            if self.busy or state == "sleep" and self.mode == "active":
                self.last_activity = now - (self.config.light_sleep_seconds if state == "sleep" else 0)
            self.busy = False
        else:
            self.busy = True
            self.last_activity = now
            if old_mode != "active":
                self.mode = "active"
                self.mode_started = now
                if state == "listening":
                    self.face.set_expression("wake", now=now)

    def advance(self, now: float, local: datetime) -> str:
        c = self.config
        elapsed = max(0, now - self.last_activity)
        if self.busy or elapsed < c.light_sleep_seconds:
            mode = "active"
        elif elapsed >= c.deep_sleep_seconds:
            mode = "deep"
        else:
            mode = "light"
        if mode != self.mode:
            if mode == "light":
                self.face.set_expression("sleeping", now=now)
                self.mini.set_expression("sleeping", now=now, duration=0)
                self._mini_sleep_started = now
            if mode == "deep" and self.mode == "active":
                self.face.set_expression("sleeping", now=now, duration=0)
            if mode == "deep":
                if self.mini.expression not in ("sleeping", "deep_sleep"):
                    self.mini.set_expression("sleeping", now=now, duration=0)
                    self._mini_sleep_started = now
                self.mini.set_expression("deep_sleep", now=now, duration=0)
                self._light_frame = None
            self.mode, self.mode_started = mode, now
        return mode

    def _text(self, local: datetime) -> Image.Image:
        c = self.config
        key = local.strftime("%Y-%m-%d %H:%M")
        if key == self._text_key and self._text_layer is not None:
            return self._text_layer
        layer = Image.new("RGB", (c.width, c.height), "black")
        draw = ImageDraw.Draw(layer)
        label = local.strftime("%H:%M" if c.use_24_hour else "%I:%M")
        # Fixed digit cells keep the clock centred as the time changes.
        cell = max(self.clock_font.getlength(str(i)) for i in range(10))
        widths = [cell if ch != ":" else cell * .48 for ch in label]
        x = c.clock_x - sum(widths) / 2
        for ch, width in zip(label, widths):
            draw.text((x + (width - self.clock_font.getlength(ch)) / 2, c.clock_baseline),
                      ch, font=self.clock_font, fill=c.clock_color, anchor="ls")
            x += width
        date = local.strftime("%a · %d %b").upper()
        widths = [self.date_font.getlength(ch) for ch in date]
        x = c.date_x - (sum(widths) + c.date_spacing * (len(date) - 1)) / 2
        for ch, width in zip(date, widths):
            draw.text((x, c.date_baseline), ch, font=self.date_font, fill=c.date_color, anchor="ls")
            x += width + c.date_spacing
        self._text_key, self._text_layer = key, layer
        return layer

    def _shift(self, frame: Image.Image, elapsed: float) -> Image.Image:
        c = self.config
        p = c.shift_pixels
        points = ((0, 0), (p, 0), (p, p), (0, p), (-p, p), (-p, 0), (-p, -p), (0, -p))
        dx, dy = points[int(max(0, elapsed) / c.shift_seconds) % len(points)]
        bbox = frame.getbbox()
        if bbox:
            left, top, right, bottom = bbox
            dx = max(-left, min(c.width - right, dx))
            dy = max(-top, min(c.height - bottom, dy))
        shifted = Image.new("RGB", frame.size, "black")
        shifted.paste(frame, (dx, dy))
        return shifted

    def clock_frame(self, now: float, local: datetime, *, shift_elapsed: float | None = None) -> Image.Image:
        c = self.config
        frame = self._text(local).copy()
        snap = self.mini.update(now=now)
        symbols = snap.pop("sleep_symbols", [])
        snap["sleep_symbols"] = []
        deep = snap["expression"] == "deep_sleep"
        breath = 1 - c.mini_breath_depth * (0.5 - 0.5 * math.cos(
            max(0, now - self._mini_sleep_started) * math.tau / c.sleep_breath_period))
        for eye in snap["eyes"].values():
            eye["brightness"] = min(1, eye["brightness"] / (.10 if deep else .28) * c.mini_brightness * breath)
        for key, base in (("outline_brightness", .09 if deep else .24),
                          ("accent_brightness", .08 if deep else .22)):
            snap["fox"][key] = min(1, snap["fox"][key] / base * c.mini_brightness * breath)
        mini = self.renderer.render(snap)
        if c.mini_stroke_expand > 1:
            mini = mini.filter(ImageFilter.MaxFilter(c.mini_stroke_expand))
        size = (round(480 * c.mini_scale), round(320 * c.mini_scale))
        mini = mini.resize(size, Image.Resampling.LANCZOS)
        frame.paste(mini, (c.mini_x, c.mini_y))
        # Reuse the sleep symbols' phase and opacity, anchored to the miniature.
        for i, symbol in enumerate(symbols):
            phase = (float(symbol["x"]) - 402 - i * 3) / 38
            x = (c.small_z_x if i == 1 else c.large_z_x) + c.z_drift_x * phase
            y = (c.small_z_baseline if i == 1 else c.large_z_baseline) - c.z_drift_y * phase
            overlay = Image.new("RGBA", frame.size)
            draw = ImageDraw.Draw(overlay)
            rgb = tuple(bytes.fromhex(c.z_color.lstrip("#")))
            alpha = round(255 * c.z_opacity * float(symbol["opacity"]) / .60)
            draw.text((x, y), str(symbol["glyph"]), font=self.z_fonts[1 if i == 0 else 0],
                      fill=rgb + (min(255, alpha),), anchor="ls")
            frame = Image.alpha_composite(frame.convert("RGBA"), overlay).convert("RGB")
        elapsed = now - self.mode_started if shift_elapsed is None else shift_elapsed
        return self._shift(frame, elapsed)

    def render(self, now: float | None = None, local: datetime | None = None) -> Image.Image | None:
        now = time.monotonic() if now is None else now
        local = datetime.now().astimezone() if local is None else local
        mode = self.advance(now, local)
        if mode in ("active", "light"):
            return self.renderer.render(self.face.update(now=now))
        frame = self.clock_frame(now, local)
        elapsed = now - self.mode_started
        if elapsed < self.config.transition_seconds:
            if self._light_frame is None:
                self._light_frame = self.renderer.render(self.face.update(now=now))
            return Image.blend(self._light_frame, frame, max(0, elapsed / self.config.transition_seconds))
        return frame
