@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion

set "PRO_PY="
for /f "tokens=2,*" %%A in ('reg query "HKLM\SOFTWARE\ESRI\ArcGISPro" /v InstallDir 2^>nul ^| findstr /i "InstallDir"') do (
    set "PRO_DIR=%%B"
)
if defined PRO_DIR (
    if exist "!PRO_DIR!\bin\Python\envs\arcgispro-py3\python.exe" (
        set "PRO_PY=!PRO_DIR!\bin\Python\envs\arcgispro-py3\python.exe"
    )
)
if not defined PRO_PY (
    set "PRO_PY=python"
)

"%PRO_PY%" "%~dp0scripts\setup_mcp.py" --clipboard %*
echo.
pause
