@echo off
REM Model-vs-RTL cross-check on Vivado xsim (all configs + mutants), then the model sweep. Logs to run_logs\
setlocal enabledelayedexpansion
cd /d "%~dp0"
if not exist run_logs mkdir run_logs
set LOG=%~dp0run_logs\run_sim.txt
del /q run_logs\SIM_DONE.txt 2>nul
echo ==== run_sim %DATE% %TIME% ==== > "%LOG%"
where xvlog >nul 2>&1
if errorlevel 1 (
  set VSET=
  if exist "C:\AMDDesignTools\2026.1\Vivado\settings64.bat" set "VSET=C:\AMDDesignTools\2026.1\Vivado\settings64.bat"
  if not defined VSET (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0find_vivado.ps1" > run_logs\vset.txt 2>nul
    set /p VSET=<run_logs\vset.txt
  )
  if defined VSET (
    echo Using !VSET! >> "%LOG%"
    call "!VSET!" >> "%LOG%" 2>&1
  ) else (
    echo ERROR: Vivado settings64.bat not found >> "%LOG%"
  )
)
where xvlog xelab xsim >> "%LOG%" 2>&1
echo ==== CROSS-CHECK + MUTATION ==== >> "%LOG%"
python scripts\run_regression.py %* >> "%LOG%" 2>&1
echo regression_rc=%ERRORLEVEL% >> "%LOG%"
echo ==== PYTEST + SWEEP ==== >> "%LOG%"
python -m pytest -q tests >> "%LOG%" 2>&1
python scripts\sweep.py >> "%LOG%" 2>&1
echo done > run_logs\SIM_DONE.txt
echo ==== finished %TIME% ==== >> "%LOG%"
type "%LOG%"
endlocal
