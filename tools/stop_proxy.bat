@echo off
chcp 65001>nul
cd /d "%~dp0"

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

echo [stop_proxy] ERROR: No working Python interpreter found. Set PROXY_PYTHON or create .venv.
set "EXIT_CODE=1"
goto :done

:custom_python
"%PROXY_PYTHON%" "%~dp0stop_sse2json.py"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:venv_python
"%~dp0..\.venv\Scripts\python.exe" "%~dp0stop_sse2json.py"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:py_launcher
py -3 "%~dp0stop_sse2json.py"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:plain_python
python "%~dp0stop_sse2json.py"
set "EXIT_CODE=%ERRORLEVEL%"
goto :done

:done
echo.
if /i not "%~1"=="--no-pause" pause
exit /b %EXIT_CODE%
