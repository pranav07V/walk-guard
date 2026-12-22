@echo off
rem Always build from this folder, even when started "as administrator".
cd /d "%~dp0"
echo ================================================
echo   WalkGuard - Windows 11 App Builder (.exe)
echo ================================================
echo.
rem A running copy locks dist\WalkGuard.exe, and the build would fail at the very end.
if exist "dist\WalkGuard.exe" (
    2>nul (>>"dist\WalkGuard.exe" call ) || (
        echo WalkGuard.exe is still running. Right-click its tray icon, choose
        echo "Quit WalkGuard", then run this again.
        pause
        exit /b 1
    )
)

echo [1/3] Installing pystray, pillow, and pyinstaller...
python -m pip install --upgrade pystray pillow pyinstaller
if errorlevel 1 (
    echo Failed to install dependencies. Make sure Python is in your PATH.
    pause
    exit /b 1
)

echo.
echo [2/3] Generating WalkGuard.ico...
python -c "from PIL import Image, ImageDraw; img = Image.new('RGBA', (256, 256), (0,0,0,0)); d = ImageDraw.Draw(img); d.ellipse((16,16,240,240), fill=(18,23,34,255), outline=(34,197,94,255), width=26); d.ellipse((86,86,170,170), fill=(34,197,94,255)); img.save('WalkGuard.ico', format='ICO', sizes=[(16,16),(32,32),(48,48),(64,64),(128,128),(256,256)])"

echo.
echo [3/3] Compiling standalone WalkGuard.exe...
python -m PyInstaller --noconsole --onefile --name WalkGuard --icon WalkGuard.ico WalkGuard.py
if errorlevel 1 (
    echo Build failed.
    pause
    exit /b 1
)

echo.
echo ================================================
echo   Done! Your Windows 11 app is ready at:
echo   dist\WalkGuard.exe
echo ================================================
pause
