"""Windows audio capture.

Two modes:
- cable:    record from the VB-Cable "CABLE Output" capture endpoint. Windows'
            default output is switched to "CABLE Input", so all system audio
            (and the native volume keys, which attenuate the cable) flows here
            without playing locally.
- loopback: WASAPI loopback of the current default speakers. Works without any
            driver, but audio also keeps playing on the local speakers.

Captured audio is converted to 44100 Hz / 16-bit / stereo (the RAOP format)
and handed to a callback as raw bytes.
"""

import logging
import threading

import numpy as np
import pyaudiowpatch as pyaudio

_LOGGER = logging.getLogger(__name__)

TARGET_RATE = 44100
CHUNK_FRAMES = 1024


class LinearResampler:
    """Stateful linear-interpolation resampler, continuous across chunks."""

    def __init__(self, src_rate: int, dst_rate: int = TARGET_RATE):
        self.step = src_rate / dst_rate
        self.pos = 1.0  # position in source-sample space; index 0 is the carried sample
        self.prev = np.zeros((1, 2), dtype=np.float32)

    def process(self, frames: np.ndarray) -> np.ndarray:
        buf = np.concatenate([self.prev, frames])
        n = len(buf)
        if self.pos >= n - 1:
            self.pos -= len(frames)
            self.prev = buf[-1:]
            return np.empty((0, 2), dtype=np.float32)
        count = int((n - 1 - self.pos) / self.step) + 1
        t = self.pos + self.step * np.arange(count)
        idx = np.minimum(t.astype(np.int64), n - 2)
        frac = (t - idx)[:, None].astype(np.float32)
        out = buf[idx] * (1.0 - frac) + buf[idx + 1] * frac
        self.pos = t[-1] + self.step - len(frames)
        self.prev = buf[-1:]
        return out


def has_cable_capture() -> bool:
    p = pyaudio.PyAudio()
    try:
        return (_find_cable_loopback(p) or _find_cable_device(p)) is not None
    finally:
        p.terminate()


def _find_cable_device(p):
    """VB-Cable's capture endpoint, robust to user renames (matches on the
    'VB-Audio' driver name; excludes the 16ch variant and loopback taps)."""
    wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    for i in range(wasapi["deviceCount"]):
        info = p.get_device_info_by_host_api_device_index(wasapi["index"], i)
        if info["maxInputChannels"] <= 0:
            continue
        name = info["name"].lower()
        if "16ch" in name or "[loopback]" in name or info.get("isLoopbackDevice"):
            continue
        if "cable output" in name or "vb-audio" in name:
            return info
    return None


def _is_loopback(info) -> bool:
    return bool(info.get("isLoopbackDevice")) or "[loopback]" in info["name"].lower()


def _find_cable_loopback(p):
    """Loopback tap of VB-Cable's render side. Preferred over the capture
    endpoint because recording it does NOT light up the Windows microphone
    privacy indicator."""
    for lb in p.get_loopback_device_info_generator():
        name = lb["name"].lower()
        if "vb-audio" in name and "16ch" not in name:
            return lb
    return None


def _find_cable_render(p):
    wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    for i in range(wasapi["deviceCount"]):
        info = p.get_device_info_by_host_api_device_index(wasapi["index"], i)
        name = info["name"].lower()
        if (
            info["maxOutputChannels"] > 0
            and "vb-audio" in name
            and "16ch" not in name
            and not _is_loopback(info)
        ):
            return info
    return None


def _find_default_loopback(p):
    wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
    default_spk = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
    for lb in p.get_loopback_device_info_generator():
        if default_spk["name"] in lb["name"]:
            return lb
    raise RuntimeError("No loopback device found for default speakers")


class Capture:
    """Runs a capture thread; calls on_data(pcm_bytes) with 44.1k/16/2 audio."""

    def __init__(self, on_data, use_cable: bool, on_error=None):
        self.on_data = on_data
        self.use_cable = use_cable
        self.on_error = on_error  # called from the capture thread on fatal error
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None
        self.error: Exception | None = None

    def start(self):
        self._thread = threading.Thread(target=self._run, name="audio-capture", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)

    def _run(self):
        p = pyaudio.PyAudio()
        stream = None
        try:
            if self.use_cable:
                dev = _find_cable_loopback(p) or _find_cable_device(p)
                if dev is None:
                    raise RuntimeError("VB-Cable capture device not found")
                if _is_loopback(dev):
                    # A loopback tap only produces data while the render side
                    # is active; keep a silent stream open so it never starves.
                    self._start_silence_keepalive(p)
            else:
                dev = _find_default_loopback(p)

            rate = int(dev["defaultSampleRate"])
            channels = max(1, min(2, int(dev["maxInputChannels"])))
            _LOGGER.info("capturing from %r (%d Hz, %d ch)", dev["name"], rate, channels)

            stream = p.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=rate,
                input=True,
                input_device_index=dev["index"],
                frames_per_buffer=CHUNK_FRAMES,
            )
            resampler = LinearResampler(rate) if rate != TARGET_RATE else None

            while not self._stop.is_set():
                data = stream.read(CHUNK_FRAMES, exception_on_overflow=False)
                pcm = np.frombuffer(data, dtype=np.int16).reshape(-1, channels)
                if channels == 1:
                    pcm = np.repeat(pcm, 2, axis=1)
                if resampler is not None:
                    out = resampler.process(pcm.astype(np.float32))
                    if len(out) == 0:
                        continue
                    pcm = np.clip(np.rint(out), -32768, 32767).astype(np.int16)
                self.on_data(pcm.tobytes())
        except Exception as exc:  # noqa: BLE001 - surfaced via .error
            _LOGGER.exception("capture failed")
            self.error = exc
            if self.on_error is not None and not self._stop.is_set():
                self.on_error(exc)
        finally:
            self._stop.set()
            if self._keepalive_thread is not None:
                self._keepalive_thread.join(timeout=2)
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass
            p.terminate()

    def _start_silence_keepalive(self, p):
        render = _find_cable_render(p)
        if render is None:
            _LOGGER.warning("no cable render device for keepalive")
            return
        rate = int(render["defaultSampleRate"])
        out = p.open(
            format=pyaudio.paInt16,
            channels=2,
            rate=rate,
            output=True,
            output_device_index=render["index"],
            frames_per_buffer=CHUNK_FRAMES,
        )
        silence = b"\x00" * (CHUNK_FRAMES * 4)

        def run():
            try:
                while not self._stop.is_set():
                    out.write(silence)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("silence keepalive died")
            finally:
                try:
                    out.stop_stream()
                    out.close()
                except Exception:  # noqa: BLE001
                    pass

        self._keepalive_thread = threading.Thread(
            target=run, name="cable-keepalive", daemon=True
        )
        self._keepalive_thread.start()
