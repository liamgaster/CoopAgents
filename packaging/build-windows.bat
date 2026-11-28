@echo off
rem Build the windowed app, its uninstaller, and the setup exe that installs both.
rem Run from anywhere; output lands in dist\.
rem
rem Every exe is signed when COOPAGENTS_SIGN_PFX (+ COOPAGENTS_SIGN_PASSWORD) or
rem COOPAGENTS_SIGN_THUMBPRINT is set; otherwise the build records itself as
rem unsigned. dist\build-info.json says what was built and from which source;
rem `python packaging\build_stamp.py check` says whether dist is still current.
setlocal
cd /d "%~dp0.."

if exist "dist\signing.json" del /q "dist\signing.json" >nul 2>&1

python -m PyInstaller --noconfirm --clean --windowed --onedir ^
  --name CoopAgents --distpath dist --workpath build ^
  --collect-all webview ^
  --hidden-import webview.platforms.edgechromium ^
  packaging\app_entry.py || exit /b 1

python -m PyInstaller --noconfirm --clean --windowed --onefile ^
  --name Uninstall --distpath dist --workpath build ^
  packaging\uninstaller.py || exit /b 1

copy /Y dist\Uninstall.exe dist\CoopAgents\Uninstall.exe >nul || exit /b 1

rem Sign before recording hashes: a signature changes the exe's bytes.
python packaging\sign_artifacts.py sign "dist\CoopAgents\CoopAgents.exe" "dist\CoopAgents\Uninstall.exe" || exit /b 1
python packaging\build_stamp.py stamp || exit /b 1

python -m PyInstaller --noconfirm --clean --windowed --onefile ^
  --name CoopAgents-Setup --distpath dist --workpath build ^
  --paths . --add-data "dist\CoopAgents;app" ^
  packaging\installer.py || exit /b 1

python packaging\sign_artifacts.py sign "dist\CoopAgents-Setup.exe" || exit /b 1
python packaging\build_stamp.py finalize || exit /b 1
python packaging\build_stamp.py check || exit /b 1

echo.
echo Built:
echo   dist\CoopAgents\CoopAgents.exe      the app
echo   dist\CoopAgents\Uninstall.exe       its uninstaller
echo   dist\CoopAgents-Setup.exe           the installer
echo   dist\build-info.json                versions, source and artifact hashes
