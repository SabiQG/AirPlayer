"""Forward the Windows volume of the virtual device to the AirPlay receiver.

VB-Cable ignores the endpoint volume in its data path (measured: attenuation
ratio 1.0), so the native volume keys would otherwise do nothing while
streaming. This watcher polls the cable's volume/mute state and reports
changes, which the controller forwards to the receiver as device volume -
volume keys end up moving the HomePod's own volume.
"""

import logging
import threading

import comtypes

from pycaw.pycaw import AudioUtilities

_LOGGER = logging.getLogger(__name__)

POLL_SECONDS = 0.15


class VolumeWatcher(threading.Thread):
    """Polls a render endpoint's volume/mute; calls on_volume(pct: float).

    Mute reports 0; unmute reports the slider value again. The first reading
    is treated as the baseline, so nothing is sent until the user actually
    changes something. If initial_pct is given, the Windows slider is set to
    it once at start (reverse sync from the receiver's current volume).
    """

    def __init__(self, device_id: str, on_volume, initial_pct: float | None = None):
        super().__init__(name="volume-watcher", daemon=True)
        self.device_id = device_id
        self.on_volume = on_volume
        self.initial_pct = initial_pct
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        comtypes.CoInitialize()
        try:
            endpoint = None
            for dev in AudioUtilities.GetAllDevices():
                if dev.id == self.device_id:
                    endpoint = dev.EndpointVolume
                    break
            if endpoint is None:
                _LOGGER.warning("volume watcher: device %s not found", self.device_id)
                return

            if self.initial_pct is not None:
                try:
                    scalar = max(0.0, min(1.0, self.initial_pct / 100.0))
                    endpoint.SetMasterVolumeLevelScalar(scalar, None)
                    _LOGGER.info("Windows slider synced to receiver volume %.0f%%", self.initial_pct)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("initial volume sync failed")

            last = None
            while not self._stop.wait(POLL_SECONDS):
                try:
                    muted = bool(endpoint.GetMute())
                    pct = 0.0 if muted else round(endpoint.GetMasterVolumeLevelScalar() * 100.0)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("volume poll failed")
                    return
                if last is None:
                    last = pct
                    continue
                if pct != last:
                    last = pct
                    self.on_volume(float(pct))
        finally:
            comtypes.CoUninitialize()
