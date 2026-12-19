"""Cached vector-style Pillow renderer for the robot and neon fox themes."""
from __future__ import annotations

import math
from functools import lru_cache
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .fox_trace import FOX_TRACE

WIDTH, HEIGHT = 480, 320
THEMES = {"robot", "neon_fox"}
FOX_ORANGE = "#FF8C22"
FOX_CREAM = "#FFF1DD"
MOUTH_CYAN = "#13D9EF"
FOX_NOSE_BOTTOM = 200
MOUTH_SAFE_TOP = FOX_NOSE_BOTTOM + 5


@lru_cache(maxsize=4)
def _sleep_glyph(glyph: str) -> Image.Image:
    """Cached, antialiased stroke glyph with room for a soft glow."""
    size = 15 if glyph == "Z" else 10
    scale, pad = 3, 5
    tile = Image.new("L", ((size + 2 * pad) * scale, (size + 2 * pad) * scale))
    draw = ImageDraw.Draw(tile)
    points = [(pad, pad), (pad + size * .72, pad),
              (pad, pad + size), (pad + size * .72, pad + size)]
    draw.line([(round(x * scale), round(y * scale)) for x, y in points],
              fill=255, width=round(size * .16 * scale), joint="curve")
    return tile.resize((size + 2 * pad, size + 2 * pad), Image.Resampling.LANCZOS)


def _rgba(value: str, brightness: float = 1.0) -> tuple[int, int, int, int]:
    factor = max(0.0, min(1.4, float(brightness)))
    rgb = tuple(int(value[index:index + 2], 16) for index in (1, 3, 5))
    return tuple(max(0, min(255, round(channel * factor))) for channel in rgb) + (255,)


def _quad(start: tuple[float, float], control: tuple[float, float],
          end: tuple[float, float], steps: int = 12) -> list[tuple[float, float]]:
    points = []
    for index in range(1, steps + 1):
        t = index / steps
        inv = 1.0 - t
        points.append((inv * inv * start[0] + 2 * inv * t * control[0] + t * t * end[0],
                       inv * inv * start[1] + 2 * inv * t * control[1] + t * t * end[1]))
    return points


def _cubic(start: tuple[float, float], c1: tuple[float, float],
           c2: tuple[float, float], end: tuple[float, float],
           steps: int = 16) -> list[tuple[float, float]]:
    points = []
    for index in range(1, steps + 1):
        t = index / steps
        inv = 1.0 - t
        points.append((inv**3 * start[0] + 3 * inv**2 * t * c1[0] + 3 * inv * t**2 * c2[0] + t**3 * end[0],
                       inv**3 * start[1] + 3 * inv**2 * t * c1[1] + 3 * inv * t**2 * c2[1] + t**3 * end[1]))
    return points


def _draw_path(draw: ImageDraw.ImageDraw, commands: list[tuple[Any, ...]], width: int) -> None:
    points: list[tuple[float, float]] = []
    cursor: tuple[float, float] | None = None
    start: tuple[float, float] | None = None
    for command in commands:
        kind = command[0]
        if kind == "M":
            cursor = (float(command[1]), float(command[2]))
            start = cursor
            points.append(cursor)
        elif kind == "L" and cursor is not None:
            cursor = (float(command[1]), float(command[2]))
            points.append(cursor)
        elif kind == "Q" and cursor is not None:
            end = (float(command[3]), float(command[4]))
            points.extend(_quad(cursor, (float(command[1]), float(command[2])), end))
            cursor = end
        elif kind == "C" and cursor is not None:
            end = (float(command[5]), float(command[6]))
            points.extend(_cubic(cursor, (float(command[1]), float(command[2])),
                                 (float(command[3]), float(command[4])), end))
            cursor = end
        elif kind == "Z" and cursor is not None and start is not None:
            points.append(start)
            cursor = start
    if len(points) < 2:
        return
    draw.line(points, fill=255, width=width, joint="curve")
    radius = max(1, width // 2)
    for x, y in (points[0], points[-1]):
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=255)


def _fox_masks(left_perk: float, right_perk: float, stroke_width: int = 3) -> dict[str, Image.Image]:
    """Build supersampled vector layers traced from the supplied 480×320 GIF."""
    # Six-times masks soften the traced one-pixel source polylines at display size.
    scale = 6
    layers = {name: Image.new("L", (WIDTH * scale, HEIGHT * scale), 0)
              for name in ("ear_left", "ear_right", "inner_left", "inner_right",
                           "crown", "cheeks")}
    draws = {name: ImageDraw.Draw(mask) for name, mask in layers.items()}

    def trace(layer: str, points: list[tuple[float, float]], width: int = stroke_width) -> None:
        commands: list[tuple[Any, ...]] = [("M", points[0][0] * scale, points[0][1] * scale)]
        commands.extend(("L", x * scale, y * scale) for x, y in points[1:])
        _draw_path(draws[layer], commands, width * scale)

    def lifted(points: list[tuple[float, float]], amount: float, perk: float,
               *, starts_at_tip: bool, splay: float = 0.0) -> list[tuple[float, float]]:
        result = []
        for index, (x, y) in enumerate(points):
            t = index / max(1, len(points) - 1)
            weight = 1.0 - t if starts_at_tip else t
            result.append((x + splay * perk * weight,
                           y - amount * perk * weight))
        return result

    # These centerlines were traced from the reference GIF's orange strokes.
    trace("ear_left", lifted(list(FOX_TRACE["ear_left_side"]), 9, left_perk,
                              starts_at_tip=False, splay=-4.0))
    trace("ear_left", lifted(list(FOX_TRACE["ear_left_upper"]), 9, left_perk,
                              starts_at_tip=True, splay=-4.0))
    trace("ear_right", lifted(list(FOX_TRACE["ear_right_side"]), 9, right_perk,
                              starts_at_tip=False, splay=4.0))
    trace("ear_right", lifted(list(FOX_TRACE["ear_right_upper"]), 9, right_perk,
                              starts_at_tip=True, splay=4.0))

    # Cream inner-ear strokes end where the orange crown covers them.
    trace("inner_left", lifted(list(FOX_TRACE["inner_left_side"]), 6, left_perk,
                                starts_at_tip=True, splay=-2.5))
    trace("inner_left", lifted(list(FOX_TRACE["inner_left_slope"]), 6, left_perk,
                                starts_at_tip=True, splay=-2.5))
    trace("inner_right", lifted(list(FOX_TRACE["inner_right_side"]), 6, right_perk,
                                starts_at_tip=True, splay=2.5))
    trace("inner_right", lifted(list(FOX_TRACE["inner_right_slope"]), 6, right_perk,
                                starts_at_tip=True, splay=2.5))

    # Crown, twin tufts, and orange cheek flares use the traced GIF centerlines.
    trace("crown", list(FOX_TRACE["crown"]))
    trace("crown", list(FOX_TRACE["flare_left"]))
    trace("crown", list(FOX_TRACE["flare_right"]))

    # Cream whiskers and jaw follow their separate paths from the source.
    trace("cheeks", list(FOX_TRACE["whisker_left"]))
    trace("cheeks", list(FOX_TRACE["whisker_right"]))
    trace("cheeks", list(FOX_TRACE["jaw"]))

    return {name: mask.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
            for name, mask in layers.items()}


class PillowRenderer:
    """Render 480×320 RGB frames; no audio, device, service, or desktop access."""

    def __init__(self, *, theme: str = "neon_fox", glow_radius: float = 7.0,
                 glow_strength: float = 0.55, show_status: bool = False,
                 fox_stroke_width: int = 3) -> None:
        if theme not in THEMES:
            raise ValueError(f"theme must be one of {sorted(THEMES)}")
        self.theme = theme
        self.glow_radius = max(0.0, float(glow_radius))
        self.glow_strength = max(0.0, min(1.0, float(glow_strength)))
        self.show_status = show_status
        if not 1 <= fox_stroke_width <= 8:
            raise ValueError("fox_stroke_width must be between 1 and 8 pixels")
        self.fox_stroke_width = fox_stroke_width
        self._backgrounds = {name: Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 255)) for name in THEMES}
        self._fox_masks = {
            "neutral": _fox_masks(0.0, 0.0, fox_stroke_width),
            "left_raised": _fox_masks(1.0, 0.0, fox_stroke_width),
            "right_raised": _fox_masks(0.0, 1.0, fox_stroke_width),
        }
        self._fox_glows = {
            (state, name): mask.filter(ImageFilter.GaussianBlur(radius=max(1.0, self.glow_radius)))
            for state, layers in self._fox_masks.items() for name, mask in layers.items()
        }
        self._nose_mask = self._build_nose_mask()
        self._nose_glow = self._nose_mask.filter(ImageFilter.GaussianBlur(radius=2.0))
        self._question_mask = self._build_question_mask()
        self._question_glow = self._question_mask.filter(ImageFilter.GaussianBlur(radius=4.5))
        self._question_halo = self._question_mask.filter(ImageFilter.GaussianBlur(radius=10.0))

    @staticmethod
    def _build_question_mask() -> Image.Image:
        """Cache a larger, right-leaning vector question mark."""
        scale = 6
        mask = Image.new("L", (WIDTH * scale, HEIGHT * scale), 0)
        draw = ImageDraw.Draw(mask)
        angle, size = math.radians(14.0), 1.25

        def tilted(x: float, y: float) -> tuple[float, float]:
            dx, dy = (x - 425.0) * size, (y - 60.0) * size
            return ((425.0 + dx * math.cos(angle) - dy * math.sin(angle)) * scale,
                    (60.0 + dx * math.sin(angle) + dy * math.cos(angle)) * scale)

        commands = [("M", *tilted(410, 52)),
                    ("C", *tilted(411, 42), *tilted(420, 40), *tilted(426, 42)),
                    ("C", *tilted(435, 44), *tilted(438, 50), *tilted(434, 56)),
                    ("C", *tilted(431, 60), *tilted(425, 62), *tilted(425, 68))]
        _draw_path(draw, commands, round(3 * size * scale))
        dot_x, dot_y = tilted(425, 78)
        radius = 2.6 * size * scale
        draw.ellipse((dot_x - radius, dot_y - radius,
                      dot_x + radius, dot_y + radius), fill=255)
        return mask.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)

    @staticmethod
    def _build_nose_mask() -> Image.Image:
        """Cache a static nose with the reference's upward-curved top ridge."""
        scale = 4
        mask = Image.new("L", (WIDTH * scale, HEIGHT * scale), 0)
        draw = ImageDraw.Draw(mask)
        points = [(235, 192.2)]
        points += _quad((235, 192.2), (238.3, 190.7), (240, 190.7), 8)
        points += _quad((240, 190.7), (241.7, 190.7), (245, 192.2), 8)
        points += _quad((245, 192.2), (245, 192.9), (244.5, 193.5), 4)
        points += _quad((244.5, 193.5), (242.5, 196.2), (240.8, 198.5), 8)
        points += _quad((240.8, 198.5), (240, 201.0), (239.2, 198.5), 5)
        points += _quad((239.2, 198.5), (237.5, 196.2), (235.5, 193.5), 8)
        points += _quad((235.5, 193.5), (235, 192.9), (235, 192.2), 4)
        scaled = [(x * scale, y * scale) for x, y in points]
        draw.polygon(scaled, fill=255)
        return mask.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS).filter(
            ImageFilter.GaussianBlur(radius=0.18)
        )

    @staticmethod
    def _overlay_mask(frame: Image.Image, mask: Image.Image, color: str, opacity: float) -> None:
        opacity = max(0.0, min(1.0, opacity))
        if opacity <= 0:
            return
        alpha = mask if opacity >= 0.999 else mask.point(lambda value: round(value * opacity))
        rgb = _rgba(color)[:3]
        layer = Image.new("RGBA", frame.size, rgb + (0,))
        layer.putalpha(alpha)
        frame.alpha_composite(layer)

    def _fox_layer(self, frame: Image.Image, name: str, color: str,
                   brightness: float, perk: float = 0.0,
                   *, side: str | None = None) -> None:
        neutral = self._fox_masks["neutral"][name]
        raised_state = {"left": "left_raised", "right": "right_raised"}.get(side)
        if raised_state is None or name in {"crown", "cheeks"}:
            perk = 0.0
            raised = neutral
            neutral_glow = self._fox_glows[("neutral", name)]
            raised_glow = neutral_glow
        else:
            raised = self._fox_masks[raised_state][name]
            neutral_glow = self._fox_glows[("neutral", name)]
            raised_glow = self._fox_glows[(raised_state, name)]
        if perk <= 0.0:
            mask = neutral
            glow = neutral_glow
        elif perk >= 1.0:
            mask = raised
            glow = raised_glow
        else:
            mask = Image.blend(neutral, raised, perk)
            glow = Image.blend(neutral_glow, raised_glow, perk)
        self._overlay_mask(frame, glow, color, self.glow_strength * 0.58 * brightness)
        self._overlay_mask(frame, mask, color, brightness)

    def _draw_fox(self, frame: Image.Image, fox: dict[str, Any]) -> None:
        outline = fox.get("outline_color", FOX_ORANGE)
        outline_brightness = fox.get("outline_brightness", 1.0)
        accent_brightness = fox.get("accent_brightness", 1.0)
        perk = max(0.0, min(1.0, fox.get("ear_perk", 0.0)))
        left = max(0.0, min(1.0, fox.get("ear_left_perk", perk)))
        right = max(0.0, min(1.0, fox.get("ear_right_perk", perk)))
        # Distinct cached layers preserve the reference's orange/cream separation.
        self._fox_layer(frame, "ear_left", outline,
                        outline_brightness * fox.get("ear_left_brightness", 1.0),
                        left, side="left")
        self._fox_layer(frame, "ear_right", outline,
                        outline_brightness * fox.get("ear_right_brightness", 1.0),
                        right, side="right")
        self._fox_layer(frame, "inner_left", FOX_CREAM, accent_brightness, left, side="left")
        self._fox_layer(frame, "inner_right", FOX_CREAM, accent_brightness, right, side="right")
        self._fox_layer(frame, "crown", outline,
                        outline_brightness * fox.get("crown_brightness", 1.0))
        self._fox_layer(frame, "cheeks", FOX_CREAM, accent_brightness)

    def _draw_nose(self, frame: Image.Image, brightness: float = 1.0) -> None:
        # Nose is an independent static layer: no expression pose can move or scale it.
        brightness = max(0.0, min(1.0, brightness))
        self._overlay_mask(frame, self._nose_glow, FOX_CREAM, 0.40 * brightness)
        self._overlay_mask(frame, self._nose_mask, FOX_CREAM, brightness)

    def _draw_question(self, frame: Image.Image, question: dict[str, Any]) -> None:
        visibility = max(0.0, min(1.0, question.get("visibility", 0.0)))
        if visibility <= 0.005:
            return
        color = question.get("color", MOUTH_CYAN)
        self._overlay_mask(frame, self._question_halo, color, 0.38 * visibility)
        self._overlay_mask(frame, self._question_glow, color, 0.72 * visibility)
        self._overlay_mask(frame, self._question_mask, color, visibility)

    @staticmethod
    def _draw_sleep_symbols(frame: Image.Image, symbols: list[dict[str, Any]]) -> None:
        for symbol in symbols:
            opacity = max(0.0, min(1.0, float(symbol["opacity"])))
            if opacity < 0.01:
                continue
            mask = _sleep_glyph(str(symbol["glyph"]))
            tile = Image.new("RGBA", mask.size, (96, 223, 255, 0))
            glow = mask.filter(ImageFilter.GaussianBlur(2.0))
            tile.putalpha(glow.point(lambda value: round(value * opacity * 0.65)))
            core = Image.new("RGBA", mask.size, (96, 223, 255, 0))
            core.putalpha(mask.point(lambda value: round(value * opacity)))
            tile.alpha_composite(core)
            frame.alpha_composite(tile, (round(float(symbol["x"]) - 5),
                                         round(float(symbol["y"]) - 5)))

    def render(self, snapshot: dict[str, Any], *, theme: str | None = None) -> Image.Image:
        selected = theme or snapshot.get("theme") or self.theme
        if selected not in THEMES:
            raise ValueError(f"theme must be one of {sorted(THEMES)}")
        frame = self._backgrounds[selected].copy()
        if selected == "neon_fox":
            self._draw_fox(frame, snapshot.get("fox", {}))
        self._draw_question(frame, snapshot.get("question", {}))
        for eye in snapshot["eyes"].values():
            self._draw_eye(frame, eye)
        if selected == "neon_fox":
            self._draw_nose(frame, snapshot.get("fox", {}).get("outline_brightness", 1.0))
        self._draw_mouth(frame, snapshot["mouth"],
                         safe_top=MOUTH_SAFE_TOP if selected == "neon_fox" else None)
        self._draw_sleep_symbols(frame, snapshot.get("sleep_symbols", []))
        if self.show_status and snapshot.get("status_text"):
            draw = ImageDraw.Draw(frame)
            font = ImageFont.load_default()
            text = str(snapshot["status_text"]).upper()[:24]
            bounds = draw.textbbox((0, 0), text, font=font)
            x = round((WIDTH - (bounds[2] - bounds[0])) / 2)
            draw.text((x, 304), text, font=font, fill=(115, 165, 180, 205))
        return frame.convert("RGB")

    def _draw_eye(self, frame: Image.Image, eye: dict[str, Any]) -> None:
        width = max(2, round(eye["width"]))
        full_height = max(2, round(eye["height"]))
        closure = max(0.0, min(1.0, eye["closure"]))
        height = max(3, round(full_height * (1.0 - closure)))
        color = _rgba(eye["color"], eye["brightness"])
        pad = max(7, math.ceil(self.glow_radius * 2))
        shape = Image.new("RGBA", (width + pad * 2, height + pad * 2), (0, 0, 0, 0))
        draw = ImageDraw.Draw(shape)
        if abs(eye["curve"]) > 0.45:
            points = []
            amp = max(1.0, min(full_height * 0.32, height * 0.44))
            for index in range(17):
                t = index / 16
                x = pad + t * width
                base_y = pad + height * 0.5
                arch = 1.0 - (1.0 - 2.0 * t) ** 2
                y = base_y - amp * arch if eye["curve"] > 0 else base_y + amp * arch
                points.append((x, y))
            stroke = max(5, round(min(width, full_height) * 0.17))
            draw.line(points, fill=color, width=stroke, joint="curve")
            radius = stroke // 2
            for x, y in (points[0], points[-1]):
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color)
        else:
            radius = max(1, min(round(eye["radius"]), height // 2, width // 2))
            draw.rounded_rectangle((pad, pad, pad + width, pad + height), radius=radius, fill=color)
        rotated = shape.rotate(-float(eye["rotation"]), resample=Image.Resampling.BICUBIC, expand=True)
        if self.glow_radius > 0 and self.glow_strength > 0:
            glow = rotated.filter(ImageFilter.GaussianBlur(radius=self.glow_radius))
            alpha = glow.getchannel("A").point(lambda value: round(value * self.glow_strength))
            glow.putalpha(alpha)
            frame.alpha_composite(glow, (round(eye["x"] - glow.width / 2), round(eye["y"] - glow.height / 2)))
        frame.alpha_composite(rotated, (round(eye["x"] - rotated.width / 2), round(eye["y"] - rotated.height / 2)))

    def _draw_mouth(self, frame: Image.Image, mouth: dict[str, Any],
                    *, safe_top: int | None = None) -> None:
        width = max(2, round(mouth["width"]))
        visibility = max(0.0, min(1.0, mouth.get("visibility", 1.0)))
        if visibility <= 0.005:
            return
        color = _rgba(mouth.get("color", MOUTH_CYAN), mouth.get("brightness", 1.0))
        fill = color[:3] + (round(255 * visibility),)
        layer = Image.new("RGBA", frame.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        height = max(2.0, float(mouth.get("height", 3.0)))
        if safe_top is not None:
            # Keep the fox mouth below the permanently drawn nose.
            top_y = max(float(mouth["y"]) - 1.5, safe_top + 5.0)
        else:
            top_y = float(mouth["y"]) - 1.5
        shape = str(mouth.get("shape", "d"))
        center_x = float(mouth["x"])
        left, right = center_x - width / 2, center_x + width / 2
        if shape in {"closed", "smile"}:
            # Supersample the smile stroke so its arc stays smooth at 480×320.
            stroke = max(2.0, float(height))
            smile = max(-1.0, min(1.0, float(mouth.get("smile", 0.55))))
            curve_depth = smile * 10.5
            padding = math.ceil(stroke * 2 + 2)
            crop_x = max(0, math.floor(left - padding))
            crop_y = max(0, math.floor(float(mouth["y"]) - padding))
            crop_right = min(WIDTH, math.ceil(right + padding))
            crop_bottom = min(HEIGHT, math.ceil(float(mouth["y"]) + curve_depth + padding))
            crop_width, crop_height = crop_right - crop_x, crop_bottom - crop_y
            supersample = 4
            mask = Image.new("L", (crop_width * supersample, crop_height * supersample), 0)
            mask_draw = ImageDraw.Draw(mask)
            points = []
            for index in range(65):
                t = index / 64
                x = left + width * t
                y = float(mouth["y"]) + curve_depth * (1.0 - (2.0 * t - 1.0) ** 2)
                points.append((round((x - crop_x) * supersample),
                               round((y - crop_y) * supersample)))
            stroke_px = max(1, round(stroke * supersample))
            mask_draw.line(points, fill=255, width=stroke_px, joint="curve")
            radius = stroke_px / 2
            for x, y in (points[0], points[-1]):
                mask_draw.ellipse((round(x - radius), round(y - radius),
                                   round(x + radius), round(y + radius)), fill=255)
            mask = mask.resize((crop_width, crop_height), Image.Resampling.LANCZOS)
            if visibility < 0.999:
                mask = mask.point(lambda value: round(value * visibility))
            smile_layer = Image.new("RGBA", (crop_width, crop_height), color[:3] + (255,))
            smile_layer.putalpha(mask)
            layer.alpha_composite(smile_layer, (crop_x, crop_y))
        else:
            # Keep the reference's curved upper smile line and use one smooth
            # lower arc for the opening. The old half-ellipse sat below long,
            # nearly vertical sides, making the mouth look too wide and flat.
            curve = max(0.0, min(1.0, float(mouth.get("lower_curve", 0.55))))
            # Lower openings retain a broader, smile-like underside; the
            # curve tightens gradually as the mouth reaches its deepest D.
            exponent = 0.72 + 0.23 * curve
            upper_bow = (max(-1.0, min(1.0, float(mouth.get("upper_curve", 0.0))))
                         * min(3.0, height * 0.90))
            radius = max(0.5, min(float(mouth.get("corner_radius", 1.5)),
                                  2.2, width * 0.05, height * 0.12))
            crop_x = max(0, math.floor(left - radius - 1.0))
            crop_y = max(0, math.floor(top_y - radius - 1.0))
            crop_right = min(WIDTH, math.ceil(right + radius + 1.0))
            crop_bottom = min(HEIGHT, math.ceil(top_y + height + radius + 1.0))
            crop_width, crop_height = crop_right - crop_x, crop_bottom - crop_y
            supersample = 4
            mask = Image.new("L", (crop_width * supersample, crop_height * supersample), 0)
            mask_draw = ImageDraw.Draw(mask)
            coords: list[tuple[int, int]] = []
            samples = max(64, round(width * 2))
            for index in range(samples + 1):
                t = index / samples
                arc = math.sin(math.pi * t)
                x = left + width * t
                y = top_y + upper_bow * arc * arc
                coords.append((round((x - crop_x) * supersample),
                               round((y - crop_y) * supersample)))
            for index in range(samples, -1, -1):
                t = index / samples
                arc = math.sin(math.pi * t)
                x = left + width * t
                y = top_y + height * arc ** exponent
                coords.append((round((x - crop_x) * supersample),
                               round((y - crop_y) * supersample)))
            mask_draw.polygon(coords, fill=255)
            # Small caps round the tips inside the mouth bounds, keeping the
            # visible width and top position aligned with the reference.
            cap = radius * supersample
            for x in (left + radius, right - radius):
                cx, cy = (x - crop_x) * supersample, (top_y + radius - crop_y) * supersample
                mask_draw.ellipse((round(cx - cap), round(cy - cap),
                                   round(cx + cap), round(cy + cap)), fill=255)
            mask = mask.resize((crop_width, crop_height), Image.Resampling.LANCZOS)
            if visibility < 0.999:
                mask = mask.point(lambda value: round(value * visibility))
            mouth_layer = Image.new("RGBA", (crop_width, crop_height), color[:3] + (255,))
            mouth_layer.putalpha(mask)
            layer.alpha_composite(mouth_layer, (crop_x, crop_y))
        if self.glow_radius > 0:
            glow = layer.filter(ImageFilter.GaussianBlur(radius=max(1.0, self.glow_radius * 0.45)))
            frame.alpha_composite(glow)
        frame.alpha_composite(layer)
