"""Controller: glues discovery, capture, streaming and the tray UI together.

All AirPlay work runs on a dedicated asyncio loop thread; the tray runs in the
main thread and schedules coroutines onto the loop.
"""

import asyncio
import json
import logging
import os
import tkinter as tk
from pathlib import Path
from tkinter import simpledialog

import pyatv
from pyatv.const import Protocol
from pyatv.storage.file_storage import FileStorage

from . import airplay, capture, devices, driver, volume

_LOGGER = logging.getLogger(__name__)

# Remembers which device was default before we switched to the cable, so a
# crash/kill mid-stream can be repaired on the next launch.
_STATE_FILE = Path(os.environ.get("LOCALAPPDATA", ".")) / "AirPlayer" / "switch_state.json"

# pyatv stores AirPlay pairing credentials here.
_PAIRING_FILE = Path(os.environ.get("LOCALAPPDATA", ".")) / "AirPlayer" / "pyatv.conf"


def _save_switch_state(saved_default: str) -> None:
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _STATE_FILE.write_text(json.dumps({"saved_default": saved_default}), encoding="utf-8")
    except OSError:
        _LOGGER.exception("could not write switch state")


def _clear_switch_state() -> None:
    try:
        _STATE_FILE.unlink(missing_ok=True)
    except OSError:
        _LOGGER.exception("could not clear switch state")


class Controller:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop

        # pyatv persistent storage for AirPlay/HAP pairing credentials.
        self.storage = FileStorage(str(_PAIRING_FILE), loop)

        self.devices = []          # scan results (pyatv confs)
        self.active = None         # conf currently streaming to
        self.status = "Starting…"
        self.scanning = False
        self.installing = False    # VB-Cable install in progress
        self.cable_available = True  # refreshed on every scan
        self.icon = None           # pystray.Icon, set by tray module

        self._streamer: airplay.Streamer | None = None
        self._capture: capture.Capture | None = None
        self._volume_watcher: volume.VolumeWatcher | None = None
        self._saved_default: str | None = None
        self.mode: str | None = None  # 'cable' or 'loopback'

    # ---------- UI helpers ----------

    def refresh_ui(self):
        if self.icon is not None:
            try:
                self.icon.update_menu()
            except Exception:  # noqa: BLE001
                pass

    def notify(self, message: str):
        _LOGGER.info("notify: %s", message)
        if self.icon is not None:
            try:
                self.icon.notify(message, "AirPlayer")
            except Exception:  # noqa: BLE001
                pass

    # ---------- AirPlay pairing ----------

    @staticmethod
    def _ask_for_pin(device_name: str) -> str | None:
        """Display a Windows dialog asking for the AirPlay PIN."""
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)

        try:
            return simpledialog.askstring(
                "AirPlay Pairing",
                f"Enter the AirPlay code shown on {device_name}:",
                parent=root,
            )
        finally:
            root.destroy()

    async def _pair_device(self, conf) -> None:
        """Pair an AirPlay device using the PIN shown on the receiver."""
        await self.storage.load()

        pairing = await pyatv.pair(
            conf,
            Protocol.AirPlay,
            self.loop,
            storage=self.storage,
        )

        try:
            await pairing.begin()

            self.status = f"Enter the AirPlay PIN shown on {conf.name}"
            self.refresh_ui()
            self.notify(f"Enter the AirPlay code shown on {conf.name}")

            pin = await self.loop.run_in_executor(
                None,
                self._ask_for_pin,
                conf.name,
            )

            if not pin:
                raise RuntimeError("AirPlay pairing cancelled")

            pairing.pin(pin)
            await pairing.finish()
            await self.storage.save()

            _LOGGER.info("AirPlay pairing successful for %s", conf.name)
            self.notify(f"Successfully paired with {conf.name}")

        finally:
            try:
                pairing.close()
            except Exception:  # noqa: BLE001
                pass

    # ---------- startup recovery ----------

    async def recover_default_device(self):
        """If a previous run died mid-stream, the default output may be stuck
        on the virtual cable (PC audio going nowhere). Undo that."""
        try:
            if not _STATE_FILE.exists():
                return
            saved = json.loads(_STATE_FILE.read_text(encoding="utf-8")).get("saved_default")
            cable = devices.find_cable_render_device_id()
            current = devices.get_default_render_device_id()
            if saved and cable and current == cable and saved != cable:
                devices.set_default_render_device(saved)
                _LOGGER.info("recovered default output device after unclean shutdown")
                self.notify("Restored your speakers (previous session ended abruptly)")
        except Exception:  # noqa: BLE001
            _LOGGER.exception("default-device recovery failed")
        finally:
            _clear_switch_state()

    # ---------- discovery ----------

    async def scan(self):
        if self.scanning:
            return
        self.scanning = True
        self.status = "Scanning for AirPlay devices…"
        self.refresh_ui()
        try:
            self.cable_available = await self.loop.run_in_executor(
                None, capture.has_cable_capture
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("cable availability check failed")
        try:
            self.devices = await airplay.scan_devices(self.loop)
            if not self.devices:
                self.status = "No AirPlay devices found"
            elif self.active is None:
                self.status = "Ready — pick a device"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("scan failed")
            self.status = "Scan failed (check network)"
        finally:
            self.scanning = False
            self.refresh_ui()

    # ---------- driver install ----------

    async def install_driver(self):
        if self.installing:
            return
        self.installing = True
        self.status = "Installing VB-Cable driver…"
        self.refresh_ui()
        self.notify("Downloading VB-Cable from vb-audio.com - accept the Windows permission prompt to install.")
        try:
            ok = await self.loop.run_in_executor(None, driver.install)
            self.cable_available = ok
            if ok:
                self.notify("VB-Cable installed! Pick your AirPlay device to start streaming.")
            else:
                self.notify("VB-Cable installed but not detected yet - please reboot Windows.")
        except Exception as exc:  # noqa: BLE001
            _LOGGER.exception("driver install failed")
            self.notify(f"VB-Cable install failed: {exc}")
        finally:
            self.installing = False
            self.status = "Ready — pick a device" if self.devices else "No AirPlay devices found"
            self.refresh_ui()

    # ---------- streaming ----------

    async def connect(self, conf):
        await self.disconnect()
        self.status = f"Connecting to {conf.name}…"
        self.refresh_ui()

        streamer = airplay.Streamer(self.loop)
        try:

            await self.storage.load()

            # pyatv stores the AirPlay/HAP pairing credentials under the AirPlay
            # service, but RAOP streaming retrieves credentials from the RAOP service.
            # Copy the stored AirPlay credentials to RAOP in memory so RAOP uses
            # HAP Pair-Verify instead of attempting transient pairing.
            settings = await self.storage.get_settings(conf)
            airplay_credentials = settings.protocols.airplay.credentials

            if airplay_credentials:
                for service in conf.services:
                    if service.protocol == Protocol.RAOP:
                        service.credentials = airplay_credentials
                        _LOGGER.info(
                            "Applied stored AirPlay credentials to RAOP service"
                        )
                        break

            await streamer.connect(conf, storage=self.storage)

            cable_id = devices.find_cable_render_device_id()
            use_cable = cable_id is not None and capture.has_cable_capture()
            if use_cable:
                self._saved_default = devices.get_default_render_device_id()
                if self._saved_default and self._saved_default != cable_id:
                    _save_switch_state(self._saved_default)
                devices.set_default_render_device(cable_id)
                self.mode = "cable"
            else:
                self.mode = "loopback"

            cap = capture.Capture(
                streamer.feed_threadsafe,
                use_cable=use_cable,
                on_error=self._on_capture_error,
            )
            cap.start()

            self._streamer = streamer
            self._capture = cap
            self.active = conf
            streamer.start(on_done=self._on_stream_done)

            if self.mode == "cable":
                # Native volume: keys move the Windows slider of the cable,
                # which we forward to the HomePod as its own device volume.
                self._volume_watcher = volume.VolumeWatcher(
                    cable_id,
                    self._on_volume_change,
                    initial_pct=streamer.current_volume(),
                )
                self._volume_watcher.start()

            if self.mode == "cable":
                self.status = f"Streaming to {conf.name}"
                self.notify(f"Streaming to {conf.name}")
            else:
                self.status = f"Streaming to {conf.name} (loopback)"
                self.notify(
                    f"Streaming to {conf.name} in loopback mode - audio also plays "
                    "locally. Install VB-Cable for silent local playback."
                )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.exception("connect failed")
            await streamer.stop()
            await self._teardown()
            self.status = f"Could not connect to {conf.name}"
            self.notify(f"Could not connect to {conf.name}: {exc}")
        finally:
            if self.icon is not None:
                try:
                    from .tray import make_icon_image
                    self.icon.icon = make_icon_image(active=self.active is not None)
                except Exception:  # noqa: BLE001
                    pass
            self.refresh_ui()

    def _on_stream_done(self, error):
        """Stream ended on its own (network drop, device off, ...)."""
        self.loop.create_task(self._handle_stream_death(error))

    def _on_volume_change(self, pct: float):
        """Called from the volume-watcher thread."""
        streamer = self._streamer
        if streamer is not None:
            asyncio.run_coroutine_threadsafe(streamer.set_volume(pct), self.loop)

    def _on_capture_error(self, exc):
        """Called from the capture thread when capture dies unexpectedly."""
        def schedule():
            self.loop.create_task(self._handle_capture_death(exc))
        self.loop.call_soon_threadsafe(schedule)

    async def _handle_capture_death(self, exc):
        if self._capture is None:  # already tearing down
            return
        await self.disconnect()
        self.status = "Audio capture failed"
        self.notify(f"Audio capture failed: {exc}")
        self.refresh_ui()

    async def _handle_stream_death(self, error):
        name = self.active.name if self.active else "device"
        await self._teardown()
        self._streamer = None
        self.status = f"Disconnected from {name}"
        self.notify(f"Stream to {name} ended" + (f": {error}" if error else ""))
        if self.icon is not None:
            try:
                from .tray import make_icon_image
                self.icon.icon = make_icon_image(active=False)
            except Exception:  # noqa: BLE001
                pass
        self.refresh_ui()

    async def disconnect(self):
        streamer, self._streamer = self._streamer, None
        if streamer is not None:
            streamer.on_done = None
            await streamer.stop()
        await self._teardown()
        if self.active is not None:
            self.status = "Ready — pick a device"
        self.refresh_ui()

    async def _teardown(self):
        if self._volume_watcher is not None:
            self._volume_watcher.stop()
            self._volume_watcher = None
        if self._capture is not None:
            self._capture.stop()
            self._capture = None
        if self._saved_default is not None:
            try:
                devices.set_default_render_device(self._saved_default)
                _clear_switch_state()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("could not restore default device")
            self._saved_default = None
        self.active = None
        self.mode = None

    async def shutdown(self):
        await self.disconnect()
