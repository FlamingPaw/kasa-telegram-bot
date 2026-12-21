@ECHO OFF
setlocal
cd /d "%~dp0"
python -m pip install -r requirements.txt pyinstaller==6.22.3 || exit /b 1
python -m PyInstaller --onefile kasa-telegram-bot.py || exit /b 1
echo File created in dist\kasa-telegram-bot.exe.