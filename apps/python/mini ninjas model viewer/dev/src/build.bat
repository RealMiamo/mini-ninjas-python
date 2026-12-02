@echo off
REM ---------------------------------------------------------------------------
REM Rebuild the Mini Ninjas Mod Studio into the parent (dev) folder as a single
REM self-contained .exe. DEVELOPER-ONLY: needs Python + these packages:
REM     pip install pyinstaller pywebview pillow
REM End users never run this - they just double-click the .exe.
REM ---------------------------------------------------------------------------
cd /d "%~dp0"
pyinstaller --noconfirm --distpath ".." --workpath "build" "mod_studio.spec"
echo.
echo Done. "Mini Ninjas Mod Studio.exe" is in the parent (dev) folder.
pause
