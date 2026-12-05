@echo off
rem Stops every copy of Suprasuta Omi Recorder (and its helpers) and frees its port (8765).
rem Use it when the app will not start or seems stuck. Recordings and settings are not touched.
rem Only programs started from this project folder are stopped; other Python programs are left alone.
title Suprasuta Omi Recorder: stop stray copies
echo Stopping all copies of Suprasuta Omi Recorder...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$root = (Resolve-Path '%~dp0').Path.TrimEnd('\');" ^
  "$port = 8765; try { $s = Get-Content (Join-Path $root 'data\settings.json') -Raw | ConvertFrom-Json; if ($s.port) { $port = [int]$s.port } } catch {};" ^
  "$mine = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($root, [StringComparison]::OrdinalIgnoreCase) };" ^
  "$n = 0; foreach ($p in $mine) { & taskkill.exe /PID $p.ProcessId /T /F 2>$null | Out-Null; $n++ };" ^
  "Start-Sleep -Seconds 2;" ^
  "$left = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue;" ^
  "foreach ($c in $left) { & taskkill.exe /PID $c.OwningProcess /T /F 2>$null | Out-Null };" ^
  "Start-Sleep -Seconds 1;" ^
  "Write-Host ('Stopped ' + $n + ' process(es) from this app.');" ^
  "if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { Write-Host ('Port ' + $port + ' is STILL in use. Restart the laptop to clear it.') -ForegroundColor Red } else { Write-Host ('Port ' + $port + ' is free.') -ForegroundColor Green }"
echo.
choice /C YN /M "Start Suprasuta Omi Recorder again now"
if errorlevel 2 goto :eof
call "%~dp0run.bat"
