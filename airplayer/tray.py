"""System tray icon and menu (pystray)."""

import asyncio
import logging

import pystray
from pystray import Menu, MenuItem as Item
from PIL import Image, ImageDraw

_LOGGER = logging.getLogger(__name__)


def _taskbar_is_light() -> bool:
    """Windows taskbar theme (light taskbar needs a dark icon)."""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            return bool(winreg.QueryValueEx(key, "SystemUsesLightTheme")[0])
    except OSError:
        return False


def make_icon_image(active: bool = False, size: int = 64) -> Image.Image:
    """AirPlay-style glyph: a display with a triangle poking out the bottom."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    idle = (32, 32, 32, 255) if _taskbar_is_light() else (240, 240, 240, 255)
    color = (52, 199, 89, 255) if active else idle
    s = size / 64
    d.rounded_rectangle(
        [4 * s, 10 * s, 60 * s, 42 * s],
        radius=8 * s,
        outline=color,
        width=max(1, round(5 * s)),
    )
    d.polygon([(32 * s, 32 * s), (12 * s, 60 * s), (52 * s, 60 * s)], fill=color)
    return img


def build_tray(ctrl, loop: asyncio.AbstractEventLoop) -> pystray.Icon:
    def run_async(coro):
        asyncio.run_coroutine_threadsafe(coro, loop)

    def on_select(conf):
        def handler(icon, item):
            if ctrl.active is not None and ctrl.active.identifier == conf.identifier:
                run_async(ctrl.disconnect())
            else:
                run_async(ctrl.connect(conf))
        return handler

    def on_refresh(icon, item):
        run_async(ctrl.scan())

    def on_install_driver(icon, item):
        run_async(ctrl.install_driver())

    def on_disconnect(icon, item):
        run_async(ctrl.disconnect())

    def on_quit(icon, item):
        icon.visible = False
        icon.stop()

    def device_items():
        if ctrl.scanning and not ctrl.devices:
            yield Item("Scanning…", None, enabled=False)
            return
        if not ctrl.devices:
            yield Item("No devices found — Refresh", None, enabled=False)
            return
        for conf in ctrl.devices:
            active = ctrl.active is not None and ctrl.active.identifier == conf.identifier
            yield Item(
                conf.name,
                on_select(conf),
                checked=(lambda item, a=active: a),
            )

    def menu_items():
        yield Item(ctrl.status, None, enabled=False)
        yield Menu.SEPARATOR
        yield from device_items()
        yield Menu.SEPARATOR
        yield Item("Refresh devices", on_refresh)
        if not ctrl.cable_available:
            yield Item(
                "Install VB-Cable driver (recommended)",
                on_install_driver,
                enabled=lambda item: not ctrl.installing,
            )
        yield Item(
            "Disconnect",
            on_disconnect,
            enabled=lambda item: ctrl.active is not None,
        )
        yield Item("Quit", on_quit)

    icon = pystray.Icon(
        "AirPlayer",
        make_icon_image(active=False),
        "AirPlayer",
        menu=Menu(menu_items),
    )
    return icon
