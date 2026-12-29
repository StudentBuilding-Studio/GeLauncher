@echo off
setlocal
rem Open the Ge Launcher window without a console.
cd /d "%~dp0"
if exist "%~dp0.deps" (
  if defined PYTHONPATH (
    set "PYTHONPATH=%~dp0.deps;%PYTHONPATH%"
  ) else (
    set "PYTHONPATH=%~dp0.deps"
  )
)
set "PYW_EXE="
if defined GE_PYTHONW if exist "%GE_PYTHONW%" set "PYW_EXE=%GE_PYTHONW%"
if not defined PYW_EXE if exist "%LOCALAPPDATA%\Python\bin\pythonw.exe" set "PYW_EXE=%LOCALAPPDATA%\Python\bin\pythonw.exe"
if not defined PYW_EXE (
  where pyw >nul 2>nul && set "PYW_EXE=pyw"
)
if not defined PYW_EXE set "PYW_EXE=pythonw"

start "" "%PYW_EXE%" -m gelauncher ui %*
