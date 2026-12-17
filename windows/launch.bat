@echo off
REM Copanion - Windows Launcher (conda)
REM
REM Double-click this file to start the agent's Web UI.
REM Keep the console window open while you use the agent.
REM Press Ctrl+C in this window to stop the server.

setlocal enabledelayedexpansion

REM Resolve repo root (parent of this script's folder)
set "SCRIPT_DIR=%~dp0"
pushd "%SCRIPT_DIR%.." >nul
set "REPO_ROOT=%CD%"
popd >nul

set "LAUNCH_CONF=%REPO_ROOT%\.copanion-launch.conf"

if not exist "%LAUNCH_CONF%" (
    REM Fall back to legacy config name from before the rename
    set "LEGACY_CONF=%REPO_ROOT%\.ai-agent-launch.conf"
    if exist "!LEGACY_CONF!" (
        echo.
        echo [INFO] Found legacy config .ai-agent-launch.conf -- using it.
        echo        Re-run the installer to create .copanion-launch.conf.
        echo.
        set "LAUNCH_CONF=!LEGACY_CONF!"
    ) else (
        echo.
        echo [ERROR] Launch config not found: %LAUNCH_CONF%
        echo         Run the installer first:
        echo             powershell -ExecutionPolicy Bypass -File "%SCRIPT_DIR%install.ps1"
        echo.
        pause
        exit /b 1
    )
)

REM ── Parse .copanion-launch.conf for ENV_KIND, ENV_PYTHON, CONDA_*, VENV_DIR ──
REM Backward-compatible: configs written by older installers only have
REM CONDA_ENV_NAME + CONDA_BASE. Newer ones add ENV_KIND + ENV_PYTHON
REM (and VENV_DIR for the venv path). We accept both shapes.
set "ENV_KIND="
set "ENV_PYTHON="
set "CONDA_ENV_NAME="
set "CONDA_BASE="
set "VENV_DIR="
for /f "usebackq tokens=1,* delims==" %%a in ("%LAUNCH_CONF%") do (
    if /i "%%a"=="ENV_KIND"        set "ENV_KIND=%%b"
    if /i "%%a"=="ENV_PYTHON"      set "ENV_PYTHON=%%b"
    if /i "%%a"=="CONDA_ENV_NAME"  set "CONDA_ENV_NAME=%%b"
    if /i "%%a"=="CONDA_BASE"      set "CONDA_BASE=%%b"
    if /i "%%a"=="VENV_DIR"        set "VENV_DIR=%%b"
)

REM ── Resolve ENV_PYTHON if the config didn't include it explicitly ────
REM (older configs)
if "%ENV_PYTHON%"=="" (
    if /i "%ENV_KIND%"=="venv" (
        if not "%VENV_DIR%"=="" set "ENV_PYTHON=%VENV_DIR%\Scripts\python.exe"
    ) else (
        REM Default to conda if no kind given (legacy config shape)
        if "%CONDA_ENV_NAME%"=="" set "CONDA_ENV_NAME=copanion"
        if "%CONDA_BASE%"=="" (
            echo.
            echo [ERROR] Launch config is missing both ENV_PYTHON and CONDA_BASE.
            echo         Re-run:  powershell -ExecutionPolicy Bypass -File "%SCRIPT_DIR%install.ps1"
            echo.
            pause
            exit /b 1
        )
        set "ENV_KIND=conda"
        set "ENV_PYTHON=%CONDA_BASE%\envs\%CONDA_ENV_NAME%\python.exe"
    )
)

if "%ENV_KIND%"=="" set "ENV_KIND=conda"

if not exist "%ENV_PYTHON%" (
    echo.
    echo [ERROR] Python interpreter not found: %ENV_PYTHON%
    echo         (env kind: %ENV_KIND%^)
    echo         Re-run the installer:
    echo             powershell -ExecutionPolicy Bypass -File "%SCRIPT_DIR%install.ps1"
    echo.
    pause
    exit /b 1
)

REM ── Compute the env prefix (parent of python.exe for venv, parent dir for conda) ──
for %%I in ("%ENV_PYTHON%") do set "ENV_PY_DIR=%%~dpI"
REM Strip trailing backslash
if "%ENV_PY_DIR:~-1%"=="\" set "ENV_PY_DIR=%ENV_PY_DIR:~0,-1%"
REM For conda the prefix == ENV_PY_DIR; for venv it's also ENV_PY_DIR's parent\Scripts
REM but we just need it on PATH so subprocesses (playwright, etc.) see binaries.
set "ENV_PREFIX=%ENV_PY_DIR%"

REM Put the env's binaries on PATH so subprocesses (playwright, etc.) see them
set "PATH=%ENV_PREFIX%;%ENV_PREFIX%\Library\mingw-w64\bin;%ENV_PREFIX%\Library\usr\bin;%ENV_PREFIX%\Library\bin;%ENV_PREFIX%\Scripts;%ENV_PREFIX%\bin;%PATH%"

cd /d "%REPO_ROOT%"

REM ── If API_TYPE=EntraID, check that the user is signed in to Azure ──
REM This avoids a confusing startup failure when the token can't be fetched.
set "API_TYPE_VAL="
if exist "%REPO_ROOT%\.env" (
    for /f "usebackq tokens=1,2 delims==" %%a in ("%REPO_ROOT%\.env") do (
        if /i "%%a"=="API_TYPE" set "API_TYPE_VAL=%%b"
    )
)
REM Strip spaces/CR from the parsed value
set "API_TYPE_VAL=%API_TYPE_VAL: =%"
for /f "tokens=* delims=" %%a in ("%API_TYPE_VAL%") do set "API_TYPE_VAL=%%a"

if /i "%API_TYPE_VAL%"=="EntraID" (
    where az >nul 2>&1
    if errorlevel 1 (
        echo.
        echo [WARN] API_TYPE=EntraID but 'az' command was not found.
        echo        Install Azure CLI: https://aka.ms/installazurecliwindows
        echo.
    ) else (
        az account show >nul 2>&1
        if errorlevel 1 (
            echo.
            echo  API_TYPE=EntraID requires an Azure login.
            echo  Launching 'az login' in a browser window ...
            echo.
            az login
            if errorlevel 1 (
                echo.
                echo [ERROR] az login failed. The agent will not be able to authenticate.
                echo         Fix the issue and relaunch.
                echo.
                pause
                exit /b 1
            )
        )
    )
)

echo.
echo ======================================================================
echo  Starting Copanion ...
echo ======================================================================
echo.
echo  Env kind:            %ENV_KIND%
echo  Python:              %ENV_PYTHON%
echo  Web UI will open at: http://localhost:8000  (override via API_PORT in .env)
echo  Press Ctrl+C here to stop the server.
echo.

REM --api           : start the FastAPI server (serves Web UI + REST + WS)
REM --host 127.0.0.1: bind to localhost only (safer on a personal PC)
REM --open-browser  : auto-open the default browser once the server is ready
"%ENV_PYTHON%" -m copanion.main --api --host 127.0.0.1 --open-browser %*

endlocal
