@echo off
chcp 65001>nul
title LiteLLM Proxy (config.json)
cd /d "%~dp0"

:: ============================================================
::  Start script using config.json (recommended)
::  1) Copy config.example.jsonc to config.json and fill in providers/keys
::  2) Double-click this script to start
::
::  Optional overrides:
::    set PROXY_PORT=4894
::    set PROXY_DEBUG=true
::    set PROXY_PYTHON=C:\path\to\python.exe
:: ============================================================

set "PROXY_CONFIG_PATH=%~dp0..\config.json"

echo.
echo  === LiteLLM Proxy (config.json) ===
echo  Config:   %PROXY_CONFIG_PATH%
if "%PROXY_PORT%"=="" (
  echo  Endpoint: server.port from config.json
) else (
  echo  Endpoint: http://localhost:%PROXY_PORT%/v1/messages
)
echo.
echo  Close this window to stop the proxy
echo.

:: Resolve Python interpreter in order:
:: 1) PROXY_PYTHON override
:: 2) Workspace .venv
:: 3) py -3 launcher
:: 4) python on PATH (verified non-stub)
if not "%PROXY_PYTHON%"=="" goto :custom_python
if exist "%~dp0..\.venv\Scripts\python.exe" goto :venv_python
py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 goto :py_launcher
python -c "import sys" >nul 2>&1
if not errorlevel 1 goto :plain_python

echo  [start_proxy] ERROR: No working Python interpreter found. Set PROXY_PYTHON or create .venv.
set "EXIT_CODE=1"
goto :done

:custom_python
echo  Interpreter: %PROXY_PYTHON%
"%PROXY_PYTHON%" "%~dp0..\sse2json.py"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:venv_python
echo  Interpreter: %~dp0..\.venv\Scripts\python.exe
"%~dp0..\.venv\Scripts\python.exe" "%~dp0..\sse2json.py"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:py_launcher
echo  Interpreter: py -3
py -3 "%~dp0..\sse2json.py"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:plain_python
echo  Interpreter: python
python "%~dp0..\sse2json.py"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:done
if /i not "%~1"=="--no-pause" pause
exit /b %EXIT_CODE%
