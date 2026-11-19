@echo off
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" "%~dp0soulseek_dj_gui.py" %*
    goto end
)
py -3 --version >nul 2>nul
if errorlevel 1 goto python
py -3 "%~dp0soulseek_dj_gui.py" %*
goto end
:python
python "%~dp0soulseek_dj_gui.py" %*
:end
if errorlevel 1 pause
