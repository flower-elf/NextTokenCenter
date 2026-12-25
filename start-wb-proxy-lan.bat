@echo off
setlocal EnableExtensions
rem ===========================================================
rem  WorkBuddy proxy - LAN mode
rem
rem  Listens on every network interface so phones, laptops and
rem  other PCs on the same network can use it.
rem
rem  An API key is REQUIRED in this mode.
rem
rem  ASCII-only on purpose: .bat files are parsed using the
rem  console code page, so non-ASCII text breaks the parser.
rem
rem  NOTE: this script puts no %VAR% inside an if( ... ) block,
rem  because a path containing ( or ) breaks the cmd.exe parser.
rem  All checks use if/errorlevel/goto instead.
rem ===========================================================

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8788"
set "KEY=%~2"
set "HERE=%~dp0"
set "SCRIPT=%HERE%app\wb_proxy.py"

rem Port must be all digits, mirroring the .sh launcher: python only fails
rem after it has parsed its arguments, this check can still explain why.
rem The x prefix keeps the value non-empty while the digits are stripped,
rem so an ampersand in PORT never reaches the command parser. Delayed
rem expansion stays local: paths with ! elsewhere are not affected.
setlocal EnableDelayedExpansion
set "PORTLEFT=x%PORT%"
for %%a in (0 1 2 3 4 5 6 7 8 9) do set "PORTLEFT=!PORTLEFT:%%a=!"
set "PORTLEFT=%PORTLEFT:~1%"
if defined PORTLEFT goto bad_port
endlocal

if not exist "%SCRIPT%" goto no_script

set "PYEXE="

rem ---- 1) bundled runtime (ships with the zip) ----
if not exist "%HERE%python\python.exe" goto try_path
"%HERE%python\python.exe" --version >nul 2>nul
if errorlevel 1 goto try_path
set "PYEXE=%HERE%python\python.exe"
goto run

:try_path
rem ---- 2) python on PATH（要求 3.12 起）----
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul
if errorlevel 1 goto try_py
set "PYEXE=python"
goto run

:try_py
rem ---- 3) py launcher（要求 3.12 起）----
py -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>nul
if errorlevel 1 goto no_python
set "PYEXE=py"
goto run

:no_python
echo [ERROR] No usable Python found.
echo.
echo Options:
echo   1. Use the packaged zip, which already contains python\
echo   2. Install Python 3.12+ from https://www.python.org/downloads/
echo      (tick "Add python.exe to PATH" during setup)
echo.
pause
exit /b 1

:bad_port
echo [ERROR] invalid port. Use digits only.
echo         usage: start-wb-proxy-lan.bat [port] [api-key]
echo.
pause
exit /b 1

:no_script
echo [ERROR] app\wb_proxy.py not found.
echo         expected: %SCRIPT%
echo.
pause
exit /b 1

:run
echo ===========================================================
echo   WorkBuddy proxy - LAN MODE
echo.
echo   Port %PORT% - your API address, dashboard link and API
echo   key are printed below once the server is up.
echo.
echo   If other devices cannot connect, run allow-firewall.bat
echo   once as administrator.
echo.
echo   Keep this window open. Closing it stops the server.
echo ===========================================================
echo.

rem Pass --api-key only when the user supplied one; otherwise the gateway
rem mints a random key on first run and prints it below.
if "%KEY%"=="" goto run_nokey
"%PYEXE%" "%SCRIPT%" --port "%PORT%" --lan --api-key "%KEY%"
goto after_run

:run_nokey
"%PYEXE%" "%SCRIPT%" --port "%PORT%" --lan

:after_run
echo.
echo [server exited]
pause
