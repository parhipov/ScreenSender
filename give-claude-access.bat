@echo off
rem Gives Claude Code on another computer SSH access to this PC, and writes what it needs into
rem claude-access-<this PC>.json next to this file. Double-click it; Windows asks for admin rights.
rem Its last step installs Tailscale and waits while you sign it in: close the window then to skip
rem it (SSH and the file are ready by then), or start it with -NoTailscale. Then it puts
rem ScreenSender on a public Tailscale Funnel link (https://<PC>.<tailnet>.ts.net/); -NoFunnel skips that.
rem Run it again any time (after signing in to Tailscale, after the network changed): the key stays
rem the same unless started with -NewKey. Details: ssh\give-access.ps1 and ssh\README.md.

rem fltmc works only elevated; otherwise start this file again as administrator, with the same arguments.
fltmc >nul 2>&1
if errorlevel 1 (
    set "SELF=%~f0"
    set "ARGS=%*"
    powershell -NoProfile -Command "$a = @{}; if ($env:ARGS) { $a.ArgumentList = $env:ARGS }; Start-Process -Verb RunAs -FilePath $env:SELF @a"
    if errorlevel 1 pause
    exit /b
)
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0ssh\give-access.ps1" %*
if errorlevel 1 (
    echo.
    echo Something failed: see the red text above.
) else (
    explorer /select,"%~dp0claude-access-%COMPUTERNAME%.json"
)
echo.
pause
