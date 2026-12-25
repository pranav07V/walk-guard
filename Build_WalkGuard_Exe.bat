@echo off
rem Test build on this PC. Released versions are built by GitHub (see README).
rem Always build from this folder, even when started "as administrator".
cd /d "%~dp0"
rem A running copy locks its .exe, and the build would fail at the very end.
if exist "dist\WalkGuard\WalkGuard.exe" (
    2>nul (>>"dist\WalkGuard\WalkGuard.exe" call ) || (
        echo WalkGuard.exe is still running. Right-click its tray icon, choose
        echo "Quit WalkGuard", then run this again.
        pause
        exit /b 1
    )
)

echo [1/2] Installing build tools...
python -m pip install -r packaging\requirements-build.txt
if errorlevel 1 (
    echo Failed to install the build tools. Make sure Python is in your PATH.
    pause
    exit /b 1
)

echo.
echo [2/2] Building WalkGuard...
python packaging\build.py
if errorlevel 1 (
    echo Build failed.
    pause
    exit /b 1
)

echo.
echo Done! The app is dist\WalkGuard\WalkGuard.exe (keep that folder together).
pause
