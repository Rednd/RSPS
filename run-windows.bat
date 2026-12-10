@echo off
rem RSPS launcher for Windows.
rem
rem Finds a Python to run RSPS with, in this order:
rem   1. py -3 / python on your PATH, if it is 3.9 or newer (and has tkinter, for the GUI)
rem   2. the portable Python in this folder's python\ directory
rem   3. otherwise downloads a portable Python 3.12 (python-build-standalone) into python\,
rem      checks its SHA-256, and uses that. Nothing is installed system-wide and PATH is
rem      not changed; delete the python\ folder to remove it.
rem Needs Windows 10 (1803) or newer for the download (uses PowerShell and tar.exe).
setlocal
cd /d "%~dp0"

set "PBS_TAG=20261210"
set "PBS_VER=3.12.16"

rem The GUI (no arguments, or "gui") needs tkinter; command-line use doesn't.
set "CHECK=import sys; sys.exit(sys.version_info < (3, 9))"
if "%~1"=="" set "CHECK=import sys, tkinter; sys.exit(sys.version_info < (3, 9))"
if /i "%~1"=="gui" set "CHECK=import sys, tkinter; sys.exit(sys.version_info < (3, 9))"

rem 1. PATH (the "python" Microsoft Store placeholder fails this check and is skipped)
py -3 -c "%CHECK%" >nul 2>nul
if not errorlevel 1 (set "PY=py -3" & goto run)
python -c "%CHECK%" >nul 2>nul
if not errorlevel 1 (set "PY=python" & goto run)

rem 2. portable Python in this folder
set "PY=python\python.exe"
if exist "%PY%" (
	"%PY%" -c "%CHECK%" >nul 2>nul
	if not errorlevel 1 goto run
)

rem 3. download one
set "ARCH=%PROCESSOR_ARCHITECTURE%"
if defined PROCESSOR_ARCHITEW6432 set "ARCH=%PROCESSOR_ARCHITEW6432%"
if /i "%ARCH%"=="AMD64" (
	set "PBS_TRIPLE=x86_64-pc-windows-msvc"
	set "PBS_SUM=837f8ea8a504336c523140a13ddb065572d31f7ed59098595b5dde1b549bc05d"
) else if /i "%ARCH%"=="ARM64" (
	set "PBS_TRIPLE=aarch64-pc-windows-msvc"
	set "PBS_SUM=2174dfc35e62d051b35e846f18572e3c1f68ac8fc1a1b2be975fffaa2330bf78"
) else (
	echo RSPS: no portable Python for %ARCH% Windows; please install Python 3.9+ from python.org.
	goto fail
)
set "PBS_URL=https://github.com/astral-sh/python-build-standalone/releases/download/%PBS_TAG%/cpython-%PBS_VER%+%PBS_TAG%-%PBS_TRIPLE%-install_only.tar.gz"
set "PBS_TMP=%CD%\.python-download"
set "PBS_OUT=%PBS_TMP%\python.tar.gz"

echo RSPS: no compatible Python found; downloading portable Python %PBS_VER% into "%CD%\python" ...
if exist "%PBS_TMP%" rmdir /s /q "%PBS_TMP%"
mkdir "%PBS_TMP%" || goto fail

powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -UseBasicParsing -Uri $env:PBS_URL -OutFile $env:PBS_OUT } catch { Write-Host ('RSPS: download failed: ' + $_.Exception.Message); exit 1 }; if ((Get-FileHash -Algorithm SHA256 -LiteralPath $env:PBS_OUT).Hash -ne $env:PBS_SUM) { Write-Host 'RSPS: downloaded Python failed its checksum check; not using it.'; exit 1 }"
if errorlevel 1 goto cleanup_fail

rem Windows' own tar.exe (Git's GNU tar would misread "C:" in paths)
"%SystemRoot%\System32\tar.exe" -xzf "%PBS_OUT%" -C "%PBS_TMP%"
if errorlevel 1 (
	echo RSPS: could not unpack Python; tar.exe needs Windows 10 1803 or newer.
	goto cleanup_fail
)

rem Unpack beside the final location, then swap in, so an interrupted run never
rem leaves a half-unpacked python\ folder behind.
if exist python rmdir /s /q python
move "%PBS_TMP%\python" python >nul || goto cleanup_fail
rmdir /s /q "%PBS_TMP%"

set "PY=python\python.exe"
"%PY%" -c "%CHECK%" >nul 2>nul
if errorlevel 1 (
	echo RSPS: the portable Python doesn't run on this system; please install Python 3.9+ from python.org.
	goto fail
)
echo RSPS: portable Python ready.

:run
%PY% rsps.py %*
set "RC=%errorlevel%"
if not "%RC%"=="0" pause
exit /b %RC%

:cleanup_fail
if exist "%PBS_TMP%" rmdir /s /q "%PBS_TMP%"
:fail
pause
exit /b 1
