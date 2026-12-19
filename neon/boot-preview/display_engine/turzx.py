"""Synchronous transport for the 3.5-inch Turing Rev A serial protocol.

Only use after confirming the panel revision. Protocol reference and limitations
are documented in USB_INTEGRATION.md. No device is opened on import.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PIL import Image

WIDTH, HEIGHT = 480, 320
USB_ID = (0x1A86, 0x5722)


@dataclass(frozen=True)
class PortInfo:
    device: str
    description: str
    serial_number: str | None


def find_ports() -> list[PortInfo]:
    """List likely 3.5-inch serial panels without opening any port."""
    from serial.tools import list_ports

    return [PortInfo(port.device, port.description or "", port.serial_number)
            for port in list_ports.comports()
            if (port.vid, port.pid) == USB_ID or port.serial_number == "USB35INCHIPSV2"]


def _header(command: int, x: int = 0, y: int = 0, right: int = 0,
            bottom: int = 0) -> bytes:
    if not all(0 <= n <= 511 for n in (x, y, right, bottom)):
        raise ValueError("coordinates exceed Rev A command range")
    return bytes((x >> 2, ((x & 3) << 6) | (y >> 4),
                  ((y & 15) << 4) | (right >> 6),
                  ((right & 63) << 2) | (bottom >> 8), bottom & 255, command))


def landscape_rgb565(image: Image.Image) -> bytes:
    """Convert an already-landscape 480×320 frame to little-endian RGB565."""
    if image.size != (WIDTH, HEIGHT):
        raise ValueError(f"expected {(WIDTH, HEIGHT)}, got {image.size}")
    # NumPy keeps conversion out of Python's per-pixel loop.
    import numpy as np

    rgb = np.asarray(image.convert("RGB"), dtype=np.uint16)
    pixels = ((rgb[:, :, 0] >> 3) << 11) | ((rgb[:, :, 1] >> 2) << 5) | (rgb[:, :, 2] >> 3)
    return pixels.astype("<u2", copy=False).tobytes()


def _changed_regions(changed) -> list[tuple[int, int, int, int]]:
    """Bound changed pixels, splitting across large empty gaps when useful."""
    import numpy as np

    def trim(box):
        x, y, r, b = box  # exclusive right and bottom
        part = changed[y:b, x:r]
        xs = np.flatnonzero(part.any(axis=0))
        ys = np.flatnonzero(part.any(axis=1))
        if not len(xs):
            return None
        return (x + int(xs[0]), y + int(ys[0]), x + int(xs[-1]) + 1, y + int(ys[-1]) + 1)

    initial = trim((0, 0, WIDTH, HEIGHT))
    if initial is None:
        return []
    regions = [initial]
    while len(regions) < 12:
        best = None
        for i, (x, y, r, b) in enumerate(regions):
            part = changed[y:b, x:r]
            for axis, occupied, scale in ((0, part.any(axis=0), b-y), (1, part.any(axis=1), r-x)):
                indices = np.flatnonzero(occupied)
                if len(indices) < 2:
                    continue
                gaps = np.diff(indices) - 1
                j = int(gaps.argmax())
                gap = int(gaps[j])
                score = gap * scale
                if gap >= 12 and (best is None or score > best[0]):
                    best = (score, i, axis, int(indices[j] + 1 + gap // 2))
        if best is None:
            break
        _, i, axis, cut = best
        x, y, r, b = regions.pop(i)
        if axis == 0:
            children = ((x, y, x+cut, b), (x+cut, y, r, b))
        else:
            children = ((x, y, r, y+cut), (x, y+cut, r, b))
        regions.extend(box for child in children if (box := trim(child)) is not None)
    return [(x, y, r-1, b-1) for x, y, r, b in regions]


class RevADisplay:
    """Own one serial connection. The caller handles reconnects on I/O errors."""

    def __init__(self, port: str | None = None, *, reverse: bool = False) -> None:
        self.port = port
        self.reverse = reverse
        self._serial: Any = None
        self._last_pixels = None

    def open(self) -> None:
        import serial

        if self._serial is not None:
            raise RuntimeError("display is already open")
        if self.port:
            device = self.port
        else:
            ports = find_ports()
            if len(ports) != 1:
                raise OSError(f"expected one matching panel, found {len(ports)}; select --port explicitly")
            device = ports[0].device
        options = {"exclusive": True} if __import__("os").name == "posix" else {}
        self._serial = serial.Serial(device, 115200, timeout=0.5, write_timeout=2.0,
                                     rtscts=True, **options)
        try:
            self._write(bytes([69]) * 6)
            response = self._serial.read(6)
            self._serial.reset_input_buffer()
            # Official Turing 3.5 Rev A may not answer the identification request.
            # Other replies indicate a different size or protocol.
            if response not in (b"", bytes([1]) * 6):
                raise OSError(f"unexpected panel identification {response.hex()}; refusing Rev A mode")
            orientation = 3 if self.reverse else 2
            packet = bytearray(16)
            packet[:6] = _header(121)
            packet[6] = 100 + orientation
            packet[7:11] = WIDTH.to_bytes(2, "big") + HEIGHT.to_bytes(2, "big")
            self._write(packet)
        except BaseException:
            self.close()
            raise

    def _write(self, data: bytes | bytearray) -> None:
        if self._serial is None:
            raise OSError("display is not open")
        if self._serial.write(data) != len(data):
            raise OSError("incomplete display write")

    def __call__(self, image: Image.Image) -> None:
        self.update(image, force_full=True)

    def _write_region(self, pixels, box) -> None:
        """Send one inclusive rectangle in landscape coordinates."""
        x, y, right, bottom = box
        data = pixels[y:bottom + 1, x:right + 1].astype("<u2", copy=False).tobytes()
        self._write(_header(197, x, y, right, bottom))
        for offset in range(0, len(data), WIDTH * 8):
            self._write(data[offset:offset + WIDTH * 8])

    def update(self, image: Image.Image, *, force_full: bool = False) -> int:
        """Send changed RGB565 regions and return the number of pixels sent."""
        import numpy as np

        pixels = np.frombuffer(landscape_rgb565(image), dtype="<u2").reshape(HEIGHT, WIDTH)
        full = (0, 0, WIDTH - 1, HEIGHT - 1)
        if force_full or self._last_pixels is None:
            boxes = [full]
        else:
            changed = pixels != self._last_pixels
            if not changed.any():
                return 0
            boxes = _changed_regions(changed)
            # Many small windows can cost more than one full transfer.
            if sum((r - x + 1) * (b - y + 1) + 16 for x, y, r, b in boxes) >= WIDTH * HEIGHT:
                boxes = [full]
        try:
            for box in boxes:
                self._write_region(pixels, box)
            self._serial.flush()
        except (OSError, AttributeError):
            self._last_pixels = None
            raise
        self._last_pixels = pixels.copy()
        return sum((r - x + 1) * (b - y + 1) for x, y, r, b in boxes)

    def set_brightness(self, percent: int) -> None:
        if not 0 <= percent <= 100:
            raise ValueError("brightness must be between 0 and 100")
        self._write(_header(110, round(255 * (1 - percent / 100))))

    def screen_power(self, on: bool) -> None:
        self._write(_header(109 if on else 108))

    def close(self) -> None:
        self._last_pixels = None
        if self._serial is not None:
            self._serial.close()
            self._serial = None
