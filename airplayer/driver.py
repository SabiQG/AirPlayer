"""Automatic VB-Cable driver installation.

VB-Cable is donationware by VB-Audio (https://vb-audio.com/Cable/) and its
license does not permit redistribution, so the installer is downloaded from
the official site at install time and run silently with elevation (one UAC
prompt for the user).
"""

import logging
import subprocess
import tempfile
import urllib.request
import zipfile
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

# Official VB-Audio download locations, newest pack first.
DOWNLOAD_URLS = (
    "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip",
    "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack43.zip",
)

DOWNLOAD_TIMEOUT = 120
INSTALL_TIMEOUT = 600


class DriverInstallError(Exception):
    """Raised when the VB-Cable download or installation fails."""


def _download_installer(target_dir: Path) -> Path:
    last_error: Exception | None = None
    for url in DOWNLOAD_URLS:
        try:
            _LOGGER.info("downloading %s", url)
            zip_path = target_dir / "vbcable.zip"
            request = urllib.request.Request(url, headers={"User-Agent": "AirPlayer"})
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as resp:
                with open(zip_path, "wb") as fh:
                    while chunk := resp.read(65536):
                        fh.write(chunk)
            return zip_path
        except Exception as exc:  # noqa: BLE001 - try the next mirror
            last_error = exc
            _LOGGER.warning("download failed from %s: %s", url, exc)
    raise DriverInstallError(f"could not download VB-Cable: {last_error}")


def install() -> bool:
    """Download and silently install VB-Cable (shows one UAC prompt).

    Returns True when the driver is usable afterwards. Blocking - run in an
    executor. A reboot can still be required on some systems.
    """
    from . import capture  # local import to avoid loading pyaudio at startup

    if capture.has_cable_capture():
        return True

    with tempfile.TemporaryDirectory(prefix="airplayer-vbcable-") as tmp:
        tmp_dir = Path(tmp)
        zip_path = _download_installer(tmp_dir)
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(tmp_dir)
        setup = next(tmp_dir.rglob("VBCABLE_Setup_x64.exe"), None)
        if setup is None:
            raise DriverInstallError("VBCABLE_Setup_x64.exe not found in the download")

        # -i -h = silent install; -Verb RunAs shows the UAC elevation prompt.
        command = (
            f"$p = Start-Process -FilePath '{setup}' -ArgumentList '-i','-h' "
            f"-Verb RunAs -Wait -PassThru; exit $p.ExitCode"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            text=True,
            timeout=INSTALL_TIMEOUT,
            check=False,
        )
        if result.returncode != 0:
            raise DriverInstallError(
                "installation was cancelled or failed "
                f"(exit {result.returncode}): {result.stderr.strip()[:200]}"
            )

    return capture.has_cable_capture()
