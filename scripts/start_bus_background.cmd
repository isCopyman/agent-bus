@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows_bus_task.ps1" -Action Start
if errorlevel 1 pause
