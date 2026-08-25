"""AirPlay device discovery and live audio streaming via pyatv (RAOP/AirPlay 2)."""

import asyncio
import logging
import os
import struct

import pyatv
from pyatv.const import Protocol
from pyatv.protocols.raop.protocols import StreamContext
from pyatv.storage.file_storage import FileStorage

_LOGGER = logging.getLogger(__name__)

SAMPLE_RATE = 44100
CHANNELS = 2
BITS = 16

# pyatv announces 1.5 s of receiver-side latency (22050 + sample_rate frames);
# AirPlay 2 receivers accept down to 11025 frames (0.25 s). Lower = snappier,
# higher = more resilient to Wi-Fi hiccups. Override with AIRPLAYER_LATENCY_MS.
_MIN_LATENCY_FRAMES = 11025
DEFAULT_LATENCY_MS = 400

# Live audio fed faster than the receiver consumes it (connection setup time,
# clock drift) would otherwise pile up as permanent extra delay - pyatv sends
# strictly at realtime pace and never catches up. When the queue exceeds the
# cap, the OLDEST audio is trimmed away (down to the target) so the stream
# always carries the freshest audio. Trims are whole 4-byte frames, so PCM
# alignment is preserved.
MAX_BACKLOG_BYTES = int(0.35 * SAMPLE_RATE) * CHANNELS * (BITS // 8)
TRIM_TARGET_BYTES = int(0.10 * SAMPLE_RATE) * CHANNELS * (BITS // 8)

BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * (BITS // 8)
TELEMETRY_INTERVAL = 15


def _latency_frames(sample_rate: int) -> int:
    try:
        ms = int(os.environ.get("AIRPLAYER_LATENCY_MS", DEFAULT_LATENCY_MS))
    except ValueError:
        ms = DEFAULT_LATENCY_MS
    return max(_MIN_LATENCY_FRAMES, int(sample_rate * ms / 1000))


def _apply_low_latency_patch():
    if getattr(StreamContext, "_airplayer_patched", False):
        return
    orig_init, orig_reset = StreamContext.__init__, StreamContext.reset

    def patched_init(self) -> None:
        orig_init(self)
        self.latency = _latency_frames(self.sample_rate)

    def patched_reset(self) -> None:
        orig_reset(self)
        self.latency = _latency_frames(self.sample_rate)

    StreamContext.__init__ = patched_init
    StreamContext.reset = patched_reset
    StreamContext._airplayer_patched = True
    _LOGGER.info("RAOP latency set to %d frames", _latency_frames(SAMPLE_RATE))


_apply_low_latency_patch()


def wav_header(sample_rate=SAMPLE_RATE, channels=CHANNELS, bits=BITS) -> bytes:
    """A WAV header with a bogus huge data size, so the decoder treats the
    stream as endless live audio."""
    byte_rate = sample_rate * channels * bits // 8
    block_align = channels * bits // 8
    data_size = 0x7FFFF000
    return (
        b"RIFF"
        + struct.pack("<I", data_size + 36)
        + b"WAVE"
        + b"fmt "
        + struct.pack("<IHHIIHH", 16, 1, channels, sample_rate, byte_rate, block_align, bits)
        + b"data"
        + struct.pack("<I", data_size)
    )


async def scan_devices(loop, timeout=6):
    """Return AirPlay audio receivers (anything speaking RAOP) on the network."""
    confs = await pyatv.scan(loop, timeout=timeout)
    devices = [c for c in confs if any(s.protocol == Protocol.RAOP for s in c.services)]
    devices.sort(key=lambda c: (c.name or "").lower())
    return devices


class Streamer:
    """Owns one pyatv connection and pushes live PCM into it.

    Audio is fed from the capture thread via feed_threadsafe() into an
    asyncio.StreamReader that pyatv's stream_file() consumes.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.atv = None
        self.reader: asyncio.StreamReader | None = None
        self.task: asyncio.Task | None = None
        self.error: Exception | None = None
        self.on_done = None  # callable(error) - runs in loop thread
        self._closed = False
        self._dropped_bytes = 0
        self._fed_bytes = 0
        self._telemetry_task: asyncio.Task | None = None

    async def connect(self, conf, storage=None):
        if storage is None:
            storage = FileStorage(
                os.path.join(os.path.expanduser("~"), ".pyatv.conf"),
                self.loop,
            )

        self.atv = await pyatv.connect(
            conf,
            self.loop,
            storage=storage,
        )
        self.reader = asyncio.StreamReader(limit=2 ** 26)
        self.reader.feed_data(wav_header())

    def start(self, on_done=None):
        self.on_done = on_done
        self.task = self.loop.create_task(self._stream())
        self._telemetry_task = self.loop.create_task(self._telemetry())

    async def _telemetry(self):
        """Periodic health line: pinpoints where audio dies if it ever does."""
        prev_fed = 0
        while not self._closed:
            await asyncio.sleep(TELEMETRY_INTERVAL)
            fed_rate = (self._fed_bytes - prev_fed) / TELEMETRY_INTERVAL / BYTES_PER_SECOND
            prev_fed = self._fed_bytes
            try:
                backlog = len(self.reader._buffer) / BYTES_PER_SECOND  # noqa: SLF001
            except AttributeError:
                backlog = -1.0
            _LOGGER.info(
                "stream health: feed=%.2fx realtime, backlog=%.2fs, dropped=%.2fs",
                fed_rate,
                backlog,
                self._dropped_bytes / BYTES_PER_SECOND,
            )

    async def _stream(self):
        try:
            await self.atv.stream.stream_file(self.reader)
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - report any stream failure
            _LOGGER.exception("stream failed")
            self.error = exc
        finally:
            self._closed = True
            if self._telemetry_task is not None:
                self._telemetry_task.cancel()
            try:
                self.atv.close()
            except Exception:  # noqa: BLE001
                pass
            if self.on_done:
                self.on_done(self.error)

    async def set_volume(self, pct: float):
        """Set the receiver's device volume (0-100)."""
        if self._closed or self.atv is None:
            return
        try:
            await self.atv.audio.set_volume(max(0.0, min(100.0, pct)))
        except Exception:  # noqa: BLE001 - volume is best-effort
            _LOGGER.debug("set_volume(%s) failed", pct, exc_info=True)

    def current_volume(self) -> float | None:
        """Receiver's current volume (0-100), if known."""
        try:
            vol = self.atv.audio.volume
            if vol is not None and 0 < vol <= 100:
                return float(vol)
        except Exception:  # noqa: BLE001
            pass
        return None

    def feed_threadsafe(self, data: bytes):
        """Called from the audio capture thread."""
        if not self._closed:
            self.loop.call_soon_threadsafe(self._feed, data)

    def _feed(self, data: bytes):
        if self._closed or self.reader is None:
            return
        try:
            backlog = len(self.reader._buffer)  # noqa: SLF001 - no public API
        except AttributeError:
            backlog = 0
        if backlog > MAX_BACKLOG_BYTES:
            if self._fed_bytes < BYTES_PER_SECOND:
                # The WAV header may still be queued unread; dropping incoming
                # data is safe, trimming the queue head is not.
                self._dropped_bytes += len(data)
                return
            # Trim the oldest queued audio so only fresh audio gets streamed.
            try:
                buf = self.reader._buffer  # noqa: SLF001 - no public API
                excess = len(buf) - TRIM_TARGET_BYTES
                excess -= excess % 4  # whole frames only
                if excess > 0:
                    del buf[:excess]
                    self._dropped_bytes += excess
            except (AttributeError, TypeError):
                self._dropped_bytes += len(data)
                return
        self._fed_bytes += len(data)
        self.reader.feed_data(data)

    async def stop(self):
        """Graceful stop: signal EOF, give the sender a moment to drain, then cancel."""
        self._closed = True
        self.on_done = None
        if self.reader is not None:
            try:
                self.reader.feed_eof()
            except Exception:  # noqa: BLE001
                pass
        if self.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.task), timeout=4)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                self.task.cancel()
                try:
                    await self.task
                except Exception:  # noqa: BLE001
                    pass
        if self.atv is not None:
            try:
                self.atv.close()
            except Exception:  # noqa: BLE001
                pass
