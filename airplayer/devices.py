"""Windows default-audio-device switching and endpoint lookup.

Uses the undocumented (but long-stable) IPolicyConfigVista COM interface to set
the default render endpoint, and pycaw to enumerate endpoints.
"""

import logging

import comtypes
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
from ctypes import POINTER
from ctypes.wintypes import LPCWSTR, UINT

from pycaw.pycaw import AudioUtilities

_LOGGER = logging.getLogger(__name__)

_CLSID_POLICY_CONFIG_VISTA = GUID("{294935CE-F637-4E7C-A41B-AB255460B862}")

E_CONSOLE, E_MULTIMEDIA, E_COMMUNICATIONS = 0, 1, 2


class IPolicyConfigVista(IUnknown):
    _iid_ = GUID("{568b9108-44bf-40b4-9006-86afe5b5a620}")
    # Only SetDefaultEndpoint is ever called; earlier slots exist purely to
    # keep the vtable offsets correct.
    _methods_ = (
        COMMETHOD([], HRESULT, "GetMixFormat"),
        COMMETHOD([], HRESULT, "GetDeviceFormat"),
        COMMETHOD([], HRESULT, "SetDeviceFormat"),
        COMMETHOD([], HRESULT, "GetProcessingPeriod"),
        COMMETHOD([], HRESULT, "SetProcessingPeriod"),
        COMMETHOD([], HRESULT, "GetShareMode"),
        COMMETHOD([], HRESULT, "SetShareMode"),
        COMMETHOD([], HRESULT, "GetPropertyValue"),
        COMMETHOD([], HRESULT, "SetPropertyValue"),
        COMMETHOD(
            [],
            HRESULT,
            "SetDefaultEndpoint",
            (["in"], LPCWSTR, "wszDeviceId"),
            (["in"], UINT, "eRole"),
        ),
        COMMETHOD([], HRESULT, "SetEndpointVisibility"),
    )


def set_default_render_device(device_id: str) -> None:
    policy = comtypes.CoCreateInstance(
        _CLSID_POLICY_CONFIG_VISTA, IPolicyConfigVista, comtypes.CLSCTX_ALL
    )
    for role in (E_CONSOLE, E_MULTIMEDIA, E_COMMUNICATIONS):
        policy.SetDefaultEndpoint(device_id, role)
    _LOGGER.info("default render device set to %s", device_id)


def get_default_render_device_id() -> str | None:
    try:
        speakers = AudioUtilities.GetSpeakers()
        # pycaw >= 2025 returns an AudioDevice (with .id); older versions
        # return a raw IMMDevice pointer (with .GetId()).
        device_id = getattr(speakers, "id", None)
        if device_id is None:
            device_id = speakers.GetId()
        return device_id
    except Exception:  # noqa: BLE001
        _LOGGER.exception("could not read default render device")
        return None


def find_cable_render_device_id() -> str | None:
    """Device id of VB-Cable's playback endpoint, if installed.

    Matches on the driver name ("VB-Audio"), not the display name, so it keeps
    working when the user renames the device (e.g. to their HomePod's name).
    Render endpoint ids start with {0.0.0.}, capture ids with {0.0.1.}.
    """
    try:
        for dev in AudioUtilities.GetAllDevices():
            name = (dev.FriendlyName or "").lower()
            state = getattr(dev.state, "name", str(dev.state))
            if state != "Active" or not (dev.id or "").startswith("{0.0.0."):
                continue
            if "16ch" in name:
                continue
            if "cable input" in name or "vb-audio" in name:
                return dev.id
    except Exception:  # noqa: BLE001
        _LOGGER.exception("device enumeration failed")
    return None
