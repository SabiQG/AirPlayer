@echo off
rem Launch AirPlayer in the system tray with no console window.
rem Latency knob: lower = snappier, higher = safer against Wi-Fi dropouts (min 250).
set AIRPLAYER_LATENCY_MS=400
cd /d "%~dp0"
start "" "%~dp0.venv\Scripts\pythonw.exe" -m airplayer
