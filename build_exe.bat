@echo off
cd /d "%~dp0"
py -3 -m pip install -r requirements.txt
py -3 -m playwright install chromium
py -3 -m pip install pyinstaller
py -3 -m PyInstaller --noconfirm --clean --windowed --name BTK_Akademi_AutoPilot main.py
pause
