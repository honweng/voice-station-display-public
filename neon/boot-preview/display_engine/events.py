"""Validate the existing v1 voice lifecycle contract before rendering."""
from __future__ import annotations

import math
from typing import Any

from .engine import AnimationEngine, EXPRESSION_NAMES, ALIASES

VOICE_STATES = {"idle", "listening", "thinking", "speaking", "error", "sleep"}
ANIMATION_HINTS = set(EXPRESSION_NAMES) | set(ALIASES)


class LifecycleAdapter:
    """Consume v1 lifecycle events and optional, explicit face-animation hints.

    The voice contract stays unchanged. ``animation`` is an optional renderer hint
    used for candidate events such as ``wake``, ``working`` and ``success``.
    """

    def __init__(self, engine: AnimationEngine) -> None:
        self.engine = engine
        self.last_sequence = 0

    def validate(self, event: dict[str, Any]) -> None:
        if event.get("version") != 1:
            raise ValueError("display event version must be 1")
        sequence = event.get("seq")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence <= self.last_sequence:
            raise ValueError("display event seq must increase")
        for field in ("ts", "source", "correlationId"):
            if not isinstance(event.get(field), str) or not event[field].strip():
                raise ValueError(f"display event {field} is required")
        if event.get("state") not in VOICE_STATES:
            raise ValueError("display event state is outside the existing v1 contract")
        animation = event.get("animation")
        if animation is not None and (not isinstance(animation, str) or animation not in ANIMATION_HINTS):
            raise ValueError("display event animation must be a supported Assistant expression")
        for field in ("level", "inputLevel"):
            level = event.get(field)
            if level is not None and (isinstance(level, bool) or not isinstance(level, (int, float))
                                      or not math.isfinite(level) or not 0.0 <= level <= 1.0):
                raise ValueError(f"display event {field} must be between 0 and 1")
        self.last_sequence = sequence

    def consume(self, event: dict[str, Any], *, now: float | None = None) -> None:
        self.validate(event)
        self.engine.consume_event(event, now=now)
