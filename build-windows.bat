@echo off
rem Builds dist\ClipboardPlus.exe (single file, no console window). Run on Windows.
cd /d "%~dp0"
python -m pip install --upgrade pyinstaller || exit /b 1
python make_icon.py || exit /b 1
python -m PyInstaller --noconfirm --clean --onefile --noconsole --name ClipboardPlus --icon icon.ico clipboard_plus.py || exit /b 1
echo.
echo Done: %~dp0dist\ClipboardPlus.exe
