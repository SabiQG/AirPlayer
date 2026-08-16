"""Entry point: python -m airplayer"""

import asyncio
import ctypes
import logging
import os
import sys
import threading
from pathlib import Path

import comtypes

_ERROR_ALREADY_EXISTS = 183
_MUTEX_NAME = "AirPlayer_SingleInstance_Mutex"


def acquire_single_instance_lock():
    """Named-mutex lock shared by all copies of the app (exe or python).

    Returns the mutex handle, or None if another instance is already running.
    Windows releases the mutex automatically when the process exits.
    """
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if ctypes.windll.kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
        return None
    return handle


def _setup_logging():
    log_dir = Path(os.environ.get("LOCALAPPDATA", ".")) / "AirPlayer"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(log_dir / "airplayer.log", encoding="utf-8")]
    if sys.stderr is not None:  # absent under pythonw
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def main():
    instance_lock = acquire_single_instance_lock()
    if instance_lock is None:
        ctypes.windll.user32.MessageBoxW(
            None,
            "AirPlayer is already running - look for its icon in the system tray.",
            "AirPlayer",
            0x40,  # MB_ICONINFORMATION
        )
        return

    _setup_logging()
    # Imported after logging is configured so import-time log lines are kept.
    from .app import Controller
    from .tray import build_tray

    loop = asyncio.new_event_loop()

    def run_loop():
        comtypes.CoInitialize()
        asyncio.set_event_loop(loop)
        loop.run_forever()

    thread = threading.Thread(target=run_loop, name="asyncio-loop", daemon=True)
    thread.start()

    ctrl = Controller(loop)
    icon = build_tray(ctrl, loop)
    ctrl.icon = icon

    asyncio.run_coroutine_threadsafe(ctrl.recover_default_device(), loop)
    asyncio.run_coroutine_threadsafe(ctrl.scan(), loop)

    try:
        icon.run()  # blocks until Quit
    finally:
        try:
            asyncio.run_coroutine_threadsafe(ctrl.shutdown(), loop).result(timeout=8)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("shutdown cleanup failed")
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=3)


if __name__ == "__main__":
    main()
