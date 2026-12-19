"""Independent adaptive display loop; voice callers only enqueue data."""
from __future__ import annotations

from queue import Empty, SimpleQueue
import threading
import time
from typing import Any, Callable

from PIL import Image

from .engine import AnimationEngine
from .events import LifecycleAdapter
from .renderer import PillowRenderer


class DisplayLoop:
    """Render off the voice thread and isolate every display error from audio."""

    def __init__(self, renderer: PillowRenderer, frame_sink: Callable[[Image.Image], None],
                 *, theme: str = "neon_fox", fps: float = 15.0,
                 engine: AnimationEngine | None = None) -> None:
        if not 10.0 <= fps <= 30.0:
            raise ValueError("active display target must be 10–30 FPS")
        self.renderer = renderer
        self.frame_sink = frame_sink
        self.theme = theme
        self.active_fps = float(fps)
        self.engine = engine or AnimationEngine(theme=theme)
        self.lifecycle = LifecycleAdapter(self.engine)
        self._events: SimpleQueue[dict[str, Any]] = SimpleQueue()
        self._level_lock = threading.Lock()
        self._latest_audio_amplitude = 0.0
        self._latest_audio_time: float | None = None
        self._latest_input_amplitude = 0.0
        self._stop = threading.Event()
        self._refresh = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: BaseException | None = None

    def submit_event(self, event: dict[str, Any]) -> None:
        """Queue one event; performs no drawing or device I/O in the caller."""
        self._events.put(event)
        self._refresh.set()

    def submit_audio_amplitude(self, amplitude: float, *, audio_time: float | None = None) -> None:
        """Publish playback-meter level and optional source timestamp."""
        value = max(0.0, min(1.0, float(amplitude)))
        with self._level_lock:
            self._latest_audio_amplitude = value
            self._latest_audio_time = None if audio_time is None else float(audio_time)

    def submit_input_amplitude(self, amplitude: float) -> None:
        """Publish microphone level for the listening expression."""
        value = max(0.0, min(1.0, float(amplitude)))
        with self._level_lock:
            self._latest_input_amplitude = value

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="voice-display", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._refresh.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self._refresh.clear()
                frame_started = time.monotonic()
                # Render after each event so an immediate local wake acknowledgement
                # cannot be swallowed by a later Gateway state in the same frame.
                try:
                    event = self._events.get_nowait()
                except Empty:
                    event = None
                if event is not None:
                    self.lifecycle.consume(event, now=frame_started)
                with self._level_lock:
                    audio = self._latest_audio_amplitude
                    audio_time = self._latest_audio_time
                    input_level = self._latest_input_amplitude
                self.engine.set_audio_amplitude(audio, audio_time=audio_time, now=frame_started)
                self.engine.set_input_amplitude(input_level)
                snapshot = self.engine.update(now=frame_started)
                self.frame_sink(self.renderer.render(snapshot, theme=self.theme))

                if snapshot["expression"] == "sleeping":
                    interval = 0.25  # 4 FPS for drifting sleep symbols.
                elif snapshot["expression"] == "deep_sleep":
                    interval = 0.5  # 2 FPS in deep sleep.
                elif snapshot["expression"] == "idle":
                    interval = 1.0 / 8.0  # Lower idle refresh, while retaining ambient motion.
                else:
                    interval = 1.0 / self.active_fps
                remaining = interval - (time.monotonic() - frame_started)
                if remaining > 0:
                    self._refresh.wait(remaining)
        except BaseException as exc:
            # The exception stays on this daemon thread; callers submitting voice
            # events never wait for or receive display-device failures.
            self.error = exc
            self._stop.set()
