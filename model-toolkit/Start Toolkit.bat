@echo off
rem Double-click this to open the Model Toolkit window.
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 toolkit_app.py
) else (
    python toolkit_app.py
)
if errorlevel 1 (
    echo.
    echo The toolkit could not start. The reason is above.
    pause
)
