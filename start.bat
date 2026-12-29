@echo off
setlocal
pushd "%~dp0" || exit /b 1
title BookForge

if not exist ".venv\Scripts\python.exe" goto bootstrap
".venv\Scripts\python.exe" setup.py --check
if errorlevel 1 goto bootstrap
goto launch

:bootstrap
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" setup.py
) else (
    where py >nul 2>nul
    if errorlevel 1 (
        python setup.py
    ) else (
        py -3 setup.py
    )
)
if errorlevel 1 goto failed

:launch
".venv\Scripts\python.exe" -m bookforge
if errorlevel 1 goto failed
popd
exit /b 0

:failed
echo BookForge could not start. See the message above.
pause
popd
exit /b 1
