@echo off
title Kobo Member Photo Verification
cd /d "%~dp0"
echo ==============================================
echo      Kobo Member Photo Verification
echo ==============================================
echo.
echo Installing required Python packages...
python -m pip install -r requirements.txt
if errorlevel 1 goto INSTALL_ERROR
echo.
echo Starting the verification server...
echo Keep this window OPEN while using the verifier.
echo.
python app.py
goto END
:INSTALL_ERROR
echo.
echo ERROR: Python package installation failed.
echo Make sure Python 3 is installed on this computer.
pause
:END
pause
