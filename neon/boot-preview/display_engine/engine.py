"""Shared facial animation engine for Assistant's robot and neon fox themes."""
from __future__ import annotations

from copy import deepcopy
import math
import random
import time
from typing import Any

WIDTH = 480
HEIGHT = 320
MOUTH_CYAN = "#13D9EF"
THEME_LAYOUTS = {
    "robot": {"left_x": 148.0, "right_x": 332.0, "eye_y": 145.0,
              "eye_width": 76.0, "eye_height": 110.0, "radius": 30.0,
              "eye_color": "#60DFFF", "mouth_x": 240.0, "mouth_y": 224.0,
              "mouth_width": 56.0, "mouth_scale": 1.0,
              "mouth_open_min_height": 7.0, "mouth_open_height": 25.0,
              "mouth_open_exponent": 0.85},
    # Fox face placement now follows the supplied animation sample.
    "neon_fox": {"left_x": 176.0, "right_x": 304.0, "eye_y": 164.0,
                 "eye_width": 46.0, "eye_height": 69.0, "radius": 21.0,
                 "eye_color": "#32DFFF", "mouth_x": 240.0, "mouth_y": 216.0,
                 "mouth_width": 45.0, "mouth_scale": 0.8,
                 "mouth_open_min_height": 7.0, "mouth_open_height": 25.0,
                 "mouth_open_exponent": 0.85},
}
EYE_FIELDS = {"x", "y", "width", "height", "radius", "rotation", "color", "brightness", "closure", "curve"}
MOUTH_FIELDS = {"x", "y", "width", "height", "upper_curve", "lower_curve", "open",
                "visibility", "brightness", "color", "shape", "corner_radius", "smile"}
MOUTH_SHAPES = {
    # Width is relative to the existing theme width. Height uses Robot pixels
    # and scales to 80% for Neon Fox without moving or resizing the face.
    "closed":       {"width": 1.00, "height": 3.0,  "shape": "closed", "smile": 0.55},
    "slightly_open":{"width": 52.0 / 56.0, "height": 7.0,  "shape": "d", "upper_curve": 0.30, "lower_curve": 0.40},
    "normal":       {"width": 54.0 / 56.0, "height": 15.0, "shape": "d", "upper_curve": 0.62, "lower_curve": 0.60},
    "deep":         {"width": 52.0 / 56.0, "height": 25.0, "shape": "d", "upper_curve": 0.82, "lower_curve": 0.78},
    "wide":         {"width": 62.0 / 56.0, "height": 15.0, "shape": "d", "upper_curve": 0.95, "lower_curve": 0.64},
    "narrow":       {"width": 40.0 / 56.0, "height": 22.0, "shape": "d", "upper_curve": 0.72, "lower_curve": 0.70},
}


def _speaking_mouth(layout: dict[str, float], amplitude: float,
                    audio_slope: float = 0.0) -> dict[str, Any]:
    """Vary the established curved D shape using smoothed level and audio motion."""
    amplitude = max(0.0, min(1.0, float(amplitude)))
    scale = layout["mouth_scale"]
    base_width = 56.0 * scale
    if amplitude <= 0.012:
        return {"shape": "closed", "width": base_width, "height": 3.0,
                "smile": 0.55, "y": layout["mouth_y"],
                "upper_curve": 0.0, "lower_curve": 0.35,
                "corner_radius": 4.0, "open": 0.0, "visibility": 1.0}

    def smoothstep(value: float) -> float:
        value = max(0.0, min(1.0, value))
        return value * value * (3.0 - 2.0 * value)

    # Loudness can widen the mouth, never force it to purse. A narrow variation
    # appears only on a clear falling audio edge, independently of opening height.
    width_expansion = smoothstep((amplitude - 0.05) / 0.80)
    falling_edge = (smoothstep((max(0.0, -audio_slope) - 0.10) / 0.60)
                    * smoothstep((amplitude - 0.25) / 0.45))
    width = (52.0 + 10.0 * width_expansion - 22.0 * falling_edge) * scale
    width = max(40.0 * scale, min(62.0 * scale, width))

    # Preserve the approved Bézier contour. Most motion still comes from the
    # lower edge; amplitude changes opening height independently of width.
    ramp = smoothstep(amplitude / 0.24)
    min_height = layout["mouth_open_min_height"]
    open_height = min_height + (layout["mouth_open_height"] - min_height) * amplitude ** layout["mouth_open_exponent"]
    height = 3.0 + (open_height - 3.0) * ramp * scale
    return {
        "shape": "d", "width": width, "height": height,
        "y": layout["mouth_y"] + 2.5 * min(1.0, amplitude / 0.02),
        "upper_curve": 0.95, "lower_curve": amplitude,
        "smile": 0.55,
        "corner_radius": max(1.0, min(2.2, height * 0.10)),
        "open": amplitude, "visibility": 1.0,
    }


EXPRESSION_NAMES = ("idle", "wake", "listening", "thinking", "working", "speaking",
                    "success", "error", "sleeping", "deep_sleep", "confused", "surprised")
DEEP_SLEEP_AFTER_SECONDS = 8 * 60
SLEEP_STATES = {"sleeping", "deep_sleep"}
ALIASES = {"happy": "success", "waking": "wake", "sleep": "sleeping"}


def _eye(base_x: float, base_y: float, base_width: float, base_height: float, corner_radius: float,
         **overrides: Any) -> dict[str, Any]:
    result = {"x": base_x, "y": base_y, "width": base_width, "height": base_height, "radius": corner_radius,
              "rotation": 0.0, "color": "#32DFFF", "brightness": 1.0,
              "closure": 0.0, "curve": 0.0}
    result.update(overrides)
    return result


def _expression_poses(theme: str) -> dict[str, dict[str, Any]]:
    layout = THEME_LAYOUTS[theme]

    def pose(left: dict[str, Any] | None = None, right: dict[str, Any] | None = None,
             mouth: dict[str, Any] | None = None, fox: dict[str, Any] | None = None,
             question: dict[str, Any] | None = None) -> dict[str, Any]:
        w, h, radius = layout["eye_width"], layout["eye_height"], layout["radius"]
        return {
            "eyes": {
                "left": _eye(layout["left_x"], layout["eye_y"], w, h, radius,
                             **({"color": layout["eye_color"], **(left or {})})),
                "right": _eye(layout["right_x"], layout["eye_y"], w, h, radius,
                              **({"color": layout["eye_color"], **(right or {})})),
            },
            "mouth": {"x": layout["mouth_x"], "y": layout["mouth_y"],
                      "width": layout["mouth_width"], "height": 3.0,
                      "upper_curve": 0.0, "lower_curve": 0.35,
                      "corner_radius": 4.0, "smile": 0.55,
                      "open": 0.0, "visibility": 1.0,
                      "brightness": 1.0, "color": MOUTH_CYAN,
                      "shape": "closed", **(mouth or {})},
            "fox": {"outline_color": "#FF8C22", "outline_brightness": 1.0,
                    "accent_brightness": 1.0, "ear_perk": 0.0,
                    "ear_left_perk": 0.0, "ear_right_perk": 0.0,
                    "ear_left_brightness": 1.0, "crown_brightness": 1.0,
                    "ear_right_brightness": 1.0, **(fox or {})},
            "question": {"visibility": 0.0, "color": MOUTH_CYAN, **(question or {})},
        }

    w, h, mw = layout["eye_width"], layout["eye_height"], layout["mouth_width"]
    neutral = {"width": mw, "height": 3.0, "upper_curve": 0.0,
               "lower_curve": 0.35, "corner_radius": 4.0,
               "smile": 0.55, "shape": "closed"}
    return {
        "idle": pose(),
        "wake": pose(
            {"width": w * 1.16, "height": h * 1.18, "brightness": 1.12},
            {"width": w * 1.16, "height": h * 1.18, "brightness": 1.12},
            {"width": mw * 0.92, "upper_curve": 0.12, "lower_curve": 0.30},
            {"ear_perk": 1.0, "ear_left_perk": 1.0, "ear_right_perk": 1.0,
             "outline_brightness": 1.16},
        ),
        "listening": pose(
            {"width": w * 1.08, "height": h * 1.10, "radius": layout["radius"] + 2},
            {"width": w * 1.08, "height": h * 1.10, "radius": layout["radius"] + 2},
            neutral,
        ),
        "thinking": pose(
            {"x": layout["left_x"] + 10, "y": layout["eye_y"] - 11,
             "height": h * 0.80, "rotation": -2},
            {"x": layout["right_x"] + 11, "y": layout["eye_y"] - 12,
             "height": h * 0.90, "rotation": 2},
            {**neutral, "width": mw * 0.88},
            {"ear_left_perk": 0.34, "ear_right_perk": 0.30},
            {"visibility": 1.0},
        ),
        "working": pose(
            {"x": layout["left_x"] + 10, "y": layout["eye_y"] - 11,
             "height": h * 0.80, "rotation": -2},
            {"x": layout["right_x"] + 11, "y": layout["eye_y"] - 12,
             "height": h * 0.90, "rotation": 2},
            {**neutral, "width": mw * 0.88},
            {"ear_left_perk": 0.34, "ear_right_perk": 0.30},
            {"visibility": 1.0},
        ),
        "speaking": pose(
            {"height": h * 0.98}, {"height": h * 0.98},
            {"width": mw * 1.04},
        ),
        "surprised": pose(
            {"width": w * 1.08, "height": h * 1.14, "brightness": 1.08},
            {"width": w * 1.08, "height": h * 1.14, "brightness": 1.08},
            {"width": mw * 0.78, "height": 13.0 * layout["mouth_scale"], "open": 0.55,
             "upper_curve": 0.62, "lower_curve": 0.56, "shape": "d"},
        ),
        "success": pose(
            {"curve": 1.0, "height": h * 0.83, "width": w * 1.04},
            {"curve": 1.0, "height": h * 0.83, "width": w * 1.04},
            {"width": mw * 1.20, "height": 4.0,
             "upper_curve": 0.12, "lower_curve": 0.46, "shape": "closed"},
        ),
        "error": pose(
            {"color": "#FFB45A", "brightness": 0.96, "height": h * 0.86, "rotation": -4},
            {"color": "#FFB45A", "brightness": 0.96, "height": h * 0.86, "rotation": 4},
            {"width": mw * 0.88, "height": 3.5,
             "upper_curve": -0.18, "lower_curve": -0.10, "shape": "closed"},
            {"outline_color": "#FF554E", "outline_brightness": 0.96},
        ),
        "sleeping": pose(
            {"closure": 1.0, "brightness": 0.28},
            {"closure": 1.0, "brightness": 0.28},
            {"width": mw * 0.82, "height": 3.0, "visibility": 0.0,
             "upper_curve": 0.0, "lower_curve": 0.0, "shape": "closed"},
            {"outline_brightness": 0.24, "accent_brightness": 0.22},
        ),
        "deep_sleep": pose(
            {"closure": 1.0, "brightness": 0.10},
            {"closure": 1.0, "brightness": 0.10},
            {"width": mw * 0.82, "height": 3.0, "visibility": 0.0,
             "upper_curve": 0.0, "lower_curve": 0.0, "shape": "closed"},
            {"outline_brightness": 0.09, "accent_brightness": 0.08},
        ),
        "confused": pose(
            {"width": w * 1.22, "rotation": -3},
            {"width": w * 0.82, "height": h * 1.04, "rotation": 4},
            {"width": mw * 0.78, "upper_curve": 0.18, "lower_curve": 0.10},
        ),
    }


# Transitions stay within the requested 200–400 ms range; sleep remains a
# deliberate slow transition, while wake opens quickly but still eases.
EXPRESSION_DURATIONS = {
    "idle": 0.28, "wake": 0.25, "listening": 0.24, "thinking": 0.32,
    "working": 0.28, "speaking": 0.24, "success": 0.34, "error": 0.28,
    "sleeping": 0.95, "deep_sleep": 5.0, "confused": 0.30, "surprised": 0.24,
}
EXPRESSIONS = _expression_poses("neon_fox")


def _mix_color(a: str, b: str, t: float) -> str:
    left = tuple(int(a[index:index + 2], 16) for index in (1, 3, 5))
    right = tuple(int(b[index:index + 2], 16) for index in (1, 3, 5))
    mixed = tuple(round(x + (y - x) * t) for x, y in zip(left, right))
    return "#" + "".join(f"{channel:02X}" for channel in mixed)


def _blend(a: Any, b: Any, t: float) -> Any:
    if isinstance(a, dict) and isinstance(b, dict):
        return {key: _blend(a[key], b[key], t) for key in a}
    if isinstance(a, (int, float)) and not isinstance(a, bool):
        return a + (b - a) * t
    if isinstance(a, str) and a.startswith("#") and isinstance(b, str) and b.startswith("#"):
        return _mix_color(a, b, t)
    return b if t >= 1.0 else a


class AnimationEngine:
    """Shared expressive face model, independent of audio and display I/O."""

    def __init__(self, *, theme: str = "neon_fox", random_seed: int | None = None,
                 blink_interval: tuple[float, float] = (3.0, 7.0),
                 blink_duration: tuple[float, float] = (0.15, 0.25),
                 glance_interval: tuple[float, float] = (5.0, 12.0),
                 transition_durations: dict[str, float] | None = None,
                 audio_attack: float = 0.025, audio_release: float = 0.12,
                 deep_sleep_after: float = DEEP_SLEEP_AFTER_SECONDS,
                 sleep_breath_period: float = 5.5, sleep_z_period: float = 3.2,
                 deep_z_period: float = 5.0) -> None:
        if theme not in THEME_LAYOUTS:
            raise ValueError(f"unknown theme: {theme}")
        for label, bounds in (("blink_interval", blink_interval), ("blink_duration", blink_duration),
                              ("glance_interval", glance_interval)):
            if len(bounds) != 2 or bounds[0] <= 0 or bounds[1] < bounds[0]:
                raise ValueError(f"{label} must be an increasing pair of positive seconds")
        if audio_attack <= 0 or audio_release <= 0:
            raise ValueError("audio smoothing times must be positive")
        if deep_sleep_after <= 0:
            raise ValueError("deep_sleep_after must be positive")
        self.deep_sleep_after = float(deep_sleep_after)
        if min(sleep_breath_period, sleep_z_period, deep_z_period) <= 0:
            raise ValueError("sleep animation periods must be positive")
        self.sleep_breath_period = sleep_breath_period
        self.sleep_z_period = sleep_z_period
        self.deep_z_period = deep_z_period
        self._sleep_started_at: float | None = None
        self.theme = theme
        self.layout = THEME_LAYOUTS[theme]
        self.blink_interval = blink_interval
        self.blink_duration = blink_duration
        self.glance_interval = glance_interval
        self.transition_durations = {**EXPRESSION_DURATIONS, **(transition_durations or {})}
        self.audio_attack = float(audio_attack)
        self.audio_release = float(audio_release)
        self.expressions = _expression_poses(theme)
        self.expression = "idle"
        self.previous_lifecycle_state: str | None = None
        self.current = deepcopy(self.expressions["idle"])
        self._from = deepcopy(self.current)
        self._to = deepcopy(self.current)
        self._start = time.monotonic()
        self._expression_started_at = self._start
        self._duration = 0.0
        self._rng = random.Random(random_seed)
        now = self._start
        self._blink_actions: dict[str, tuple[float, float] | None] = {"left": None, "right": None}
        self._next_blink = {side: now + self._rng.uniform(*self.blink_interval) for side in ("left", "right")}
        self._next_glance = now + self._rng.uniform(*self.glance_interval)
        self._glance: tuple[float, float, float, float, float] | None = None
        self.audio_amplitude = 0.0
        self.smoothed_audio_amplitude = 0.0
        self.audio_slope = 0.0
        self.smoothed_audio_slope = 0.0
        self._speech_hold_until = now
        self._speech_gate = 0.018
        self._speech_hold_seconds = 0.14
        self._last_audio_time: float | None = None
        self._micro_expression: tuple[float, float, float, int] | None = None
        self._next_micro_expression = now + self._rng.uniform(2.0, 4.2)
        self._ear_twitch: tuple[str, float, float] | None = None
        self._next_ear_twitch = now + self._rng.uniform(3.5, 6.5)
        self._last_update = now
        self.input_amplitude = 0.0
        self.status_text: str | None = None

    @staticmethod
    def _ease(t: float) -> float:
        t = max(0.0, min(1.0, t))
        return t * t * (3.0 - 2.0 * t)

    def set_expression(self, name: str, *, now: float | None = None,
                       duration: float | None = None, status_text: str | None = None) -> None:
        name = ALIASES.get(name, name)
        if name not in self.expressions:
            raise ValueError(f"unknown expression: {name}")
        now = time.monotonic() if now is None else now
        self.update(now=now)
        if name == self.expression and name in SLEEP_STATES:
            return
        self._begin_expression(name, now, duration, status_text)

    def _begin_expression(self, name: str, now: float, duration: float | None = None,
                          status_text: str | None = None) -> None:
        if name in SLEEP_STATES:
            if (self.expression not in SLEEP_STATES or self._sleep_started_at is None
                    or (self.expression == "deep_sleep" and name == "sleeping")):
                self._sleep_started_at = now
        else:
            self._sleep_started_at = None
        self.expression = name
        self._from = deepcopy(self.current)
        self._to = deepcopy(self.expressions[name])
        self._start = now
        self._duration = max(0.0, self.transition_durations[name] if duration is None else duration)
        self._expression_started_at = now
        self.status_text = status_text if status_text is not None else name.upper()

    def set_eye_target(self, side: str, *, duration: float = 0.18,
                       now: float | None = None, **properties: Any) -> None:
        if side not in ("left", "right"):
            raise ValueError("side must be 'left' or 'right'")
        unknown = set(properties) - EYE_FIELDS
        if unknown:
            raise ValueError(f"unknown eye properties: {sorted(unknown)}")
        now = time.monotonic() if now is None else now
        self.update(now=now)
        target = deepcopy(self._to)
        target["eyes"][side].update(properties)
        self._from = deepcopy(self.current)
        self._to = target
        self._start = now
        self._duration = max(0.0, duration)

    def set_mouth_target(self, *, duration: float = 0.24,
                         now: float | None = None, **properties: Any) -> None:
        """Smoothly set mouth geometry, including upper and lower curves separately."""
        unknown = set(properties) - MOUTH_FIELDS
        if unknown:
            raise ValueError(f"unknown mouth properties: {sorted(unknown)}")
        now = time.monotonic() if now is None else now
        self.update(now=now)
        target = deepcopy(self._to)
        target["mouth"].update(properties)
        self._from = deepcopy(self.current)
        self._to = target
        self._start = now
        self._duration = max(0.0, duration)

    def set_audio_amplitude(self, amplitude: float, *, audio_time: float | None = None,
                            now: float | None = None) -> None:
        """Publish normalized TTS playback level and optional source timestamp.

        ``audio_time`` is a source/sample timestamp for diagnostics. It is not
        used to invent mouth motion; all mouth movement follows the supplied
        playback amplitude.
        """
        next_amplitude = max(0.0, min(1.0, float(amplitude)))
        if audio_time is not None and self._last_audio_time is not None:
            sample_dt = float(audio_time) - self._last_audio_time
            if sample_dt > 0.0:
                self.audio_slope = max(-1.0, min(1.0,
                    (next_amplitude - self.audio_amplitude) / sample_dt / 4.0))
        else:
            self.audio_slope = 0.0
        self.audio_amplitude = next_amplitude
        self._last_audio_time = None if audio_time is None else float(audio_time)
        now = time.monotonic() if now is None else now
        if self.audio_amplitude >= self._speech_gate:
            self._speech_hold_until = now + self._speech_hold_seconds

    def set_input_amplitude(self, amplitude: float) -> None:
        """Publish normalized microphone level for listening feedback (0..1)."""
        self.input_amplitude = max(0.0, min(1.0, float(amplitude)))

    def consume_event(self, event: dict[str, Any], *, now: float | None = None) -> None:
        """Map the existing v1 voice lifecycle event and optional animation hint."""
        state = event.get("state")
        if event.get("version") != 1 or state not in {"idle", "listening", "thinking", "speaking", "error", "sleep"}:
            raise ValueError("event is outside the existing version 1 display contract")
        animation = event.get("animation")
        if animation is not None and ALIASES.get(animation, animation) not in self.expressions:
            raise ValueError("animation must name a supported Assistant expression")
        if animation:
            target = animation
        elif state == "listening" and event.get("wakePhrase"):
            target = "wake"
        else:
            target = {"idle": "idle", "listening": "listening", "thinking": "thinking",
                      "speaking": "speaking", "error": "error", "sleep": "sleeping"}[state]
        if not (state == "sleep" and not animation and self.expression in SLEEP_STATES):
            self.set_expression(target, now=now, status_text=target.upper())
        if "level" in event:
            self.set_audio_amplitude(event["level"], audio_time=event.get("audioTime"), now=now)
        if "inputLevel" in event:
            self.set_input_amplitude(event["inputLevel"])
        self.previous_lifecycle_state = state

    def _ambient_eye_motion(self, now: float, pose: dict[str, Any]) -> None:
        if self.expression in SLEEP_STATES:
            return
        # Independent lids produce occasional staggered blinks and less robotic timing.
        for side in ("left", "right"):
            action = self._blink_actions[side]
            if action is None and now >= self._next_blink[side]:
                self._blink_actions[side] = (now, self._rng.uniform(*self.blink_duration))
                action = self._blink_actions[side]
            if action is None:
                continue
            start, duration = action
            phase = max(0.0, min(1.0, (now - start) / duration))
            closure = math.sin(math.pi * phase) ** 1.35
            eye = pose["eyes"][side]
            base = max(0.0, min(1.0, eye["closure"]))
            eye["closure"] = base + (1.0 - base) * closure
            if phase >= 1.0:
                self._blink_actions[side] = None
                self._next_blink[side] = now + self._rng.uniform(*self.blink_interval)

        if self._glance is None and now >= self._next_glance:
            duration = self._rng.uniform(0.45, 0.85)
            direction = self._rng.choice((-1.0, 1.0))
            strength = 6.0 if self.expression == "idle" else 3.5
            self._glance = (now, duration, direction * self._rng.uniform(4.0, strength),
                            self._rng.uniform(-2.5, 2.5), self._rng.uniform(-0.7, 0.7))
        if self._glance is not None:
            start, duration, dx, dy, asym = self._glance
            phase = max(0.0, min(1.0, (now - start) / duration))
            offset = math.sin(math.pi * phase)
            pose["eyes"]["left"]["x"] += dx * offset
            pose["eyes"]["left"]["y"] += (dy + asym) * offset
            pose["eyes"]["right"]["x"] += dx * offset
            pose["eyes"]["right"]["y"] += (dy - asym) * offset
            if phase >= 1.0:
                self._glance = None
                self._next_glance = now + self._rng.uniform(*self.glance_interval)

        # Small, independently timed eye emphasis while Assistant speaks. It never
        # reads the audio envelope, so the eyes do not pulse with syllables.
        if self.expression == "speaking":
            if self._micro_expression is None and now >= self._next_micro_expression:
                self._micro_expression = (now, self._rng.uniform(0.45, 0.75),
                                          self._rng.choice((-1.0, 1.0)) * self._rng.uniform(0.018, 0.035),
                                          self._rng.choice((-1, 1)))
            if self._micro_expression is not None:
                start, duration, amount, side_sign = self._micro_expression
                phase = max(0.0, min(1.0, (now - start) / duration))
                envelope = math.sin(math.pi * phase)
                for side, direction in (("left", side_sign), ("right", -side_sign)):
                    eye = pose["eyes"][side]
                    eye["width"] *= 1.0 + amount * envelope * direction
                    eye["height"] *= 1.0 + amount * envelope * direction * 0.7
                if phase >= 1.0:
                    self._micro_expression = None
                    self._next_micro_expression = now + self._rng.uniform(2.0, 4.2)

    def _ambient_ear_motion(self, now: float, pose: dict[str, Any]) -> None:
        """Give the fox small idle ear flicks and active, asymmetric listening ears."""
        fox = pose["fox"]
        if self.expression in SLEEP_STATES:
            elapsed = max(0.0, now - self._expression_started_at)
            deep = self.expression == "deep_sleep"
            amount = 0.05 if deep else 0.10
            rate = 0.09 if deep else 0.16
            transition = (1.0 if self._duration <= 0.0 else
                          self._ease((now - self._start) / self._duration))
            for side, phase in (("left", 0.0), ("right", 1.7)):
                key = f"ear_{side}_perk"
                target = amount * (1.0 + math.sin(elapsed * math.tau * rate + phase))
                start = self._from["fox"][key]
                fox[key] = start + (target - start) * transition
            return
        if self.expression == "listening":
            elapsed = max(0.0, now - self._expression_started_at)
            input_lift = 0.10 * self.input_amplitude
            left_target = max(0.0, min(1.0,
                0.55 + 0.40 * math.sin(elapsed * math.tau * 2.1) + input_lift))
            right_target = max(0.0, min(1.0,
                0.55 + 0.40 * math.sin(elapsed * math.tau * 2.7 + 1.35) + input_lift))
            transition = (1.0 if self._duration <= 0.0 else
                          self._ease((now - self._start) / self._duration))
            start_fox = self._from["fox"]
            fox["ear_left_perk"] = (start_fox["ear_left_perk"] +
                                    (left_target - start_fox["ear_left_perk"]) * transition)
            fox["ear_right_perk"] = (start_fox["ear_right_perk"] +
                                     (right_target - start_fox["ear_right_perk"]) * transition)
            return

        if self.expression == "wake":
            return

        if self.expression in {"thinking", "working"}:
            elapsed = max(0.0, now - self._expression_started_at)
            transition = (1.0 if self._duration <= 0.0 else
                          self._ease((now - self._start) / self._duration))
            left_target = 0.30 + 0.20 * math.sin(elapsed * math.tau * 0.9)
            right_target = 0.30 + 0.20 * math.sin(elapsed * math.tau * 1.15 + 1.1)
            fox["ear_left_perk"] += (left_target - fox["ear_left_perk"]) * transition
            fox["ear_right_perk"] += (right_target - fox["ear_right_perk"]) * transition
            return

        if self.expression == "speaking":
            elapsed = max(0.0, now - self._expression_started_at)
            transition = (1.0 if self._duration <= 0.0 else
                          self._ease((now - self._start) / self._duration))
            left_target = 0.09 + 0.07 * math.sin(elapsed * math.tau * 0.45)
            right_target = 0.09 + 0.07 * math.sin(elapsed * math.tau * 0.55 + 1.3)
            fox["ear_left_perk"] += (left_target - fox["ear_left_perk"]) * transition
            fox["ear_right_perk"] += (right_target - fox["ear_right_perk"]) * transition
            return

        if self.expression != "idle":
            return
        if self._ear_twitch is None and now >= self._next_ear_twitch:
            self._ear_twitch = (self._rng.choice(("left", "right", "both")), now,
                                self._rng.uniform(0.20, 0.32))
        if self._ear_twitch is None:
            return
        side, start, duration = self._ear_twitch
        phase = max(0.0, min(1.0, (now - start) / duration))
        flick = 0.42 * math.sin(math.pi * phase) ** 1.5
        if side in ("left", "both"):
            fox["ear_left_perk"] = max(fox["ear_left_perk"], flick)
        if side in ("right", "both"):
            fox["ear_right_perk"] = max(fox["ear_right_perk"], flick)
        if phase >= 1.0:
            self._ear_twitch = None
            self._next_ear_twitch = now + self._rng.uniform(3.5, 6.5)

    def _smooth_audio(self, now: float) -> float:
        dt = max(0.0, min(0.25, now - self._last_update))
        # A gentle expansion keeps this sample's louder RMS peaks from
        # flattening most active frames into the same deep opening.
        normalized = max(0.0, min(1.0, (self.audio_amplitude - self._speech_gate) /
                                  (1.0 - self._speech_gate)))
        target = normalized ** 1.10
        tau = self.audio_attack if target > self.smoothed_audio_amplitude else self.audio_release
        alpha = 1.0 - math.exp(-dt / tau) if dt > 0 else 0.0
        self.smoothed_audio_amplitude += (target - self.smoothed_audio_amplitude) * alpha
        slope_tau = 0.045 if abs(self.audio_slope) > abs(self.smoothed_audio_slope) else 0.085
        slope_alpha = 1.0 - math.exp(-dt / slope_tau) if dt > 0 else 0.0
        self.smoothed_audio_slope += (self.audio_slope - self.smoothed_audio_slope) * slope_alpha
        self._last_update = now
        return self.smoothed_audio_amplitude

    def _sleep_breath(self, now: float) -> float:
        if self.expression != "sleeping" or self._sleep_started_at is None:
            return 1.0
        phase = max(0.0, now - self._sleep_started_at) * math.tau / self.sleep_breath_period
        return 0.375 + 0.625 * (0.5 + 0.5 * math.cos(phase))

    def _sleep_symbols(self, now: float) -> list[dict[str, float | str]]:
        """Two softly fading Zs drift upward while either sleep state is active."""
        if self.expression not in SLEEP_STATES or self._sleep_started_at is None:
            return []
        elapsed = max(0.0, now - self._sleep_started_at)
        deep_mix = 0.0
        if self.expression == "deep_sleep":
            deep_mix = (1.0 if self._duration <= 0 else
                        self._ease((now - self._start) / self._duration))
        if self.expression == "deep_sleep":
            phase_at_entry = max(0.0, self._expression_started_at - self._sleep_started_at) / self.sleep_z_period
            cycle = phase_at_entry + max(0.0, now - self._expression_started_at) / self.deep_z_period
        else:
            cycle = elapsed / self.sleep_z_period
        strength = (0.60 - 0.30 * deep_mix) * self._sleep_breath(now)
        symbols = []
        for index, glyph in enumerate(("Z", "z")):
            phase = (cycle + index * 0.28) % 1.0
            symbols.append({"glyph": glyph, "x": 402 + 38 * phase + index * 3,
                            "y": 85 - 57 * phase - index * 4,
                            "size": 15.0 if index == 0 else 10.0,
                            "opacity": strength * math.sin(math.pi * phase) ** 2})
        return symbols

    def update(self, *, now: float | None = None) -> dict[str, Any]:
        now = time.monotonic() if now is None else now
        if (self.expression == "sleeping" and self._sleep_started_at is not None
                and now - self._sleep_started_at >= self.deep_sleep_after):
            self._begin_expression("deep_sleep", now)
        elapsed = now - self._start
        phase = 1.0 if self._duration <= 0 else self._ease(elapsed / self._duration)
        self.current = deepcopy(_blend(self._from, self._to, phase))
        self._ambient_eye_motion(now, self.current)
        self._ambient_ear_motion(now, self.current)
        smoothed = self._smooth_audio(now)

        breath = 0.5 + 0.5 * math.sin(now * 1.15)
        if self.expression == "idle":
            self.current["fox"]["outline_brightness"] *= 0.92 + 0.08 * breath
        if self.expression == "sleeping":
            dim = self._sleep_breath(now)
            self.current["fox"]["outline_brightness"] *= dim
            self.current["fox"]["accent_brightness"] *= dim
            for eye in self.current["eyes"].values():
                eye["brightness"] *= dim
        if self.expression == "listening":
            lift = 0.10 * self.input_amplitude
            self.current["fox"]["outline_brightness"] *= 1.0 + lift
            for eye in self.current["eyes"].values():
                eye["brightness"] *= 1.0 + lift
        if self.expression in {"thinking", "working"}:
            elapsed = max(0.0, now - self._expression_started_at)
            transition = (1.0 if self._duration <= 0.0 else
                          self._ease((now - self._start) / self._duration))
            scan = math.sin(elapsed * math.tau / 2.4)
            self.current["eyes"]["left"]["x"] += transition * 2.5 * scan
            self.current["eyes"]["right"]["x"] += transition * 2.2 * math.sin(
                elapsed * math.tau / 2.4 + 0.35)
            focus = 0.5 + 0.5 * scan
            for side, factor in (("left", 0.76 + 0.16 * focus),
                                 ("right", 0.92 - 0.16 * focus)):
                eye = self.current["eyes"][side]
                target_height = self.layout["eye_height"] * factor
                eye["height"] += (target_height - eye["height"]) * transition
            target_width = self.layout["mouth_width"] * (
                0.78 + 0.24 * (0.5 + 0.5 * math.sin(elapsed * math.tau / 2.7)))
            self.current["mouth"]["width"] += (
                target_width - self.current["mouth"]["width"]) * transition
            for index, layer in enumerate(("ear_left_brightness", "crown_brightness",
                                           "ear_right_brightness")):
                phase = elapsed * math.tau / 2.2 - index * math.tau / 3.0
                target_brightness = 0.72 + 0.28 * (0.5 + 0.5 * math.sin(phase))
                self.current["fox"][layer] += (
                    target_brightness - self.current["fox"][layer]) * transition

        if self.expression in {"speaking", "wake"}:
            mouth = self.current["mouth"]
            active = self.audio_amplitude >= self._speech_gate or now < self._speech_hold_until
            # Retain only a tiny opening through short syllable valleys, then
            # let the smoothed envelope close the mouth during longer pauses.
            amplitude = max(smoothed, 0.02) if active else smoothed
            mouth.update(_speaking_mouth(self.layout, amplitude, self.smoothed_audio_slope))
        self._previous_smoothed_amplitude = smoothed
        mouth = self.current["mouth"]
        if mouth["shape"] == "closed" or mouth["height"] <= 3.1:
            mouth_variant = "closed"
        elif (mouth["width"] <= 43.0 * self.layout["mouth_scale"]
              and mouth["height"] >= 17.0 * self.layout["mouth_scale"]):
            mouth_variant = "narrow D"
        elif (mouth["width"] >= 59.0 * self.layout["mouth_scale"]
              and mouth["height"] < 20.0 * self.layout["mouth_scale"]):
            mouth_variant = "wide D"
        elif mouth["height"] >= 20.0 * self.layout["mouth_scale"]:
            mouth_variant = "deep D"
        elif mouth["height"] >= 12.0 * self.layout["mouth_scale"]:
            mouth_variant = "normal D"
        else:
            mouth_variant = "slightly open D"
        return {
            "theme": self.theme,
            "expression": self.expression,
            "eyes": deepcopy(self.current["eyes"]),
            "mouth": deepcopy(self.current["mouth"]),
            "fox": deepcopy(self.current["fox"]),
            "question": deepcopy(self.current["question"]),
            "sleep_symbols": self._sleep_symbols(now),
            "audio_amplitude": self.audio_amplitude,
            "smoothed_audio_amplitude": smoothed,
            "audio_time": self._last_audio_time,
            "mouth_width": self.current["mouth"]["width"],
            "mouth_height": self.current["mouth"]["height"],
            "mouth_variant": mouth_variant,
            "input_amplitude": self.input_amplitude,
            "status_text": self.status_text,
            "breath": breath,
        }
