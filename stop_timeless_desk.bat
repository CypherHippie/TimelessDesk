@echo off
cd /d "%~dp0"
powershell -NoProfile -Command "New-Item -ItemType File -Force -Path (Join-Path (Get-Location).Path 'supervisor.stop') | Out-Null; Start-Sleep -Seconds 2; Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ($_.CommandLine -match 'timeless-desk|supervisor\.py|desk\.py|dashboard\.py') -and ($_.Name -match 'python') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
