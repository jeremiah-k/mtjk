"""Headless framebuffer snapshots from the local radio."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from meshtastic.protobuf import mesh_pb2

__all__ = ["DisplaySnapshot"]

_MAX_PIXELS = 1024 * 1024
_MAX_PALETTE_REGIONS = 256
_FRAME_ID_MASK = 0xFFFF_FFFF


@dataclass(frozen=True, slots=True)
class DisplaySnapshot:
    """A complete panel image in the device's pixel encoding.

    `pixels` uses vertical LSB-first pages for MONO_VLSB and tightly packed
    little-endian rows for RGB565. A palette, when available, is a detached
    protobuf containing defaults and regions in paint order.
    """

    width: int
    height: int
    format: mesh_pb2.DisplayFrame.Format.ValueType
    pixels: bytes
    palette: mesh_pb2.DisplayPalette | None = None


def _assemble_palette(
    palette: mesh_pb2.DisplayPalette | None, chunk: mesh_pb2.DisplayPalette
) -> mesh_pb2.DisplayPalette | None:
    """Accumulate connection-scoped palette chunks in paint order."""
    end = chunk.region_offset + len(chunk.regions)
    if (
        not chunk.signature
        or chunk.region_total > _MAX_PALETTE_REGIONS
        or end > chunk.region_total
    ):
        return None
    if chunk.region_offset == 0:
        palette = mesh_pb2.DisplayPalette()
        palette.CopyFrom(chunk)
    elif (
        palette is None
        or chunk.signature != palette.signature
        or chunk.region_total != palette.region_total
        or chunk.region_offset != len(palette.regions)
    ):
        return None
    else:
        palette.regions.extend(chunk.regions)
    return palette


class _DisplayCapture:  # pylint: disable=too-many-instance-attributes
    """Assemble one image from the ordered chunks on a local PhoneAPI session."""

    def __init__(self, *, deadline: float | None = None) -> None:
        self._deadline = deadline
        self.done = threading.Event()
        self.result: DisplaySnapshot | None = None
        self.error: Exception | None = None
        self.acknowledged = False
        self._chunk_header: tuple[int, ...] = ()
        self._chunk_data = bytearray()
        self._rect_dimensions: tuple[int, int] = (0, 0)
        self._rect_id: int | None = None
        self._pixels = bytearray()
        self._coverage = bytearray()
        self._covered_pixels = 0

    def _expired(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    def _finish(
        self,
        frame: mesh_pb2.DisplayFrame,
        pixels: bytes,
        palette: mesh_pb2.DisplayPalette | None,
    ) -> None:
        detached_palette = None
        if (
            palette is not None
            and palette.signature == frame.palette_signature
            and len(palette.regions) == palette.region_total
        ):
            detached_palette = mesh_pb2.DisplayPalette()
            detached_palette.CopyFrom(palette)
        self.result = DisplaySnapshot(
            width=frame.width,
            height=frame.height,
            format=frame.format,
            pixels=pixels,
            palette=detached_palette,
        )
        if self.acknowledged:
            self.done.set()

    @staticmethod
    def _rectangle(frame: mesh_pb2.DisplayFrame) -> tuple[int, int, int, int] | None:
        x, y = frame.rect_x, frame.rect_y
        width, height = (
            frame.rect_width or frame.width,
            frame.rect_height or frame.height,
        )
        if x + width > frame.width or y + height > frame.height:
            return None
        return x, y, width, height

    def _complete_rgb565(
        self,
        frame: mesh_pb2.DisplayFrame,
        rect: tuple[int, int, int, int],
        palette: mesh_pb2.DisplayPalette | None,
    ) -> None:
        dimensions = (frame.width, frame.height)
        pixel_count = frame.width * frame.height
        expected_id = (
            None if self._rect_id is None else (self._rect_id + 1) & _FRAME_ID_MASK
        )
        if dimensions != self._rect_dimensions or frame.frame_id != expected_id:
            self._rect_dimensions = dimensions
            self._pixels = bytearray(pixel_count * 2)
            self._coverage = bytearray(pixel_count)
            self._covered_pixels = 0
        self._rect_id = frame.frame_id
        x, y, width, height = rect
        marked_row = bytes([1]) * width
        stride = width * 2
        for row in range(height):
            start = (y + row) * frame.width + x
            end = start + width
            self._covered_pixels += self._coverage.count(0, start, end)
            self._coverage[start:end] = marked_row
            self._pixels[2 * start : 2 * end] = self._chunk_data[
                row * stride : (row + 1) * stride
            ]
        if self._covered_pixels == pixel_count:
            self._finish(frame, bytes(self._pixels), palette)

    def _feed_frame(
        self,
        frame: mesh_pb2.DisplayFrame,
        palette: mesh_pb2.DisplayPalette | None = None,
    ) -> None:
        if (
            not frame.width
            or not frame.height
            or frame.width * frame.height > _MAX_PIXELS
        ):
            self._chunk_header = ()
            self._rect_id = None
            return
        rect = self._rectangle(frame)
        if frame.format == mesh_pb2.DisplayFrame.MONO_VLSB and not any(
            (frame.rect_x, frame.rect_y, frame.rect_width, frame.rect_height)
        ):
            expected = frame.width * ((frame.height + 7) // 8)
        elif frame.format == mesh_pb2.DisplayFrame.RGB565 and rect is not None:
            expected = rect[2] * rect[3] * 2
        else:
            self._chunk_header = ()
            self._rect_id = None
            return
        header = (
            frame.frame_id,
            frame.width,
            frame.height,
            frame.format,
            frame.rect_x,
            frame.rect_y,
            frame.rect_width,
            frame.rect_height,
            frame.total_size,
            frame.palette_signature,
        )
        if frame.offset == 0:
            if self._chunk_header:
                # Losing any rectangle invalidates coverage assembled before it.
                self._rect_id = None
            self._chunk_header = header
            self._chunk_data.clear()
        if (
            self._chunk_header != header
            or frame.offset != len(self._chunk_data)
            or frame.total_size != expected
            or not frame.data
            or frame.offset + len(frame.data) > expected
        ):
            self._chunk_header = ()
            self._rect_id = None
            return
        self._chunk_data.extend(frame.data)
        if len(self._chunk_data) != expected:
            return

        if frame.format == mesh_pb2.DisplayFrame.MONO_VLSB:
            self._finish(frame, bytes(self._chunk_data), palette)
        elif rect is not None:
            self._complete_rgb565(frame, rect, palette)
        self._chunk_header = ()
