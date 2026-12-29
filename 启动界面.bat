@echo off
setlocal
rem Open the Ge Launcher window and keep the console visible for error output.
cd /d "%~dp0"
if exist "%~dp0.deps" (
  if defined PYTHONPATH (
    set "PYTHONPATH=%~dp0.deps;%PYTHONPATH%"
  ) else (
    set "PYTHONPATH=%~dp0.deps"
  )
)
set "PY_EXE="
if defined GE_PYTHON if exist "%GE_PYTHON%" set "PY_EXE=%GE_PYTHON%"
if not defined PY_EXE if exist "%LOCALAPPDATA%\Python\bin\python.exe" set "PY_EXE=%LOCALAPPDATA%\Python\bin\python.exe"
if not defined PY_EXE (
  where py >nul 2>nul && set "PY_EXE=py"
)
if not defined PY_EXE set "PY_EXE=python"

"%PY_EXE%" -m gelauncher ui %*
if errorlevel 1 (
  echo.
  echo Failed to start. See the error above. Press any key to close.
  pause >nul
)
