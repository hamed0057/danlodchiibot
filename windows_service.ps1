<#
.SYNOPSIS
    Windows Server 24/7 Background Service Manager for Danlodchii Bot
    Uses native Windows Task Scheduler (no external tools required).

.EXAMPLE
    .\windows_service.ps1 install
    .\windows_service.ps1 status
    .\windows_service.ps1 logs
    .\windows_service.ps1 restart
    .\windows_service.ps1 stop
    .\windows_service.ps1 remove
#>

param(
    [Parameter(Position = 0)]
    [ValidateSet("install", "start", "stop", "restart", "status", "logs", "remove", "help")]
    [string]$Action = "help"
)

$ErrorActionPreference = "Stop"
$TaskName = "DanlodchiiInstagramBot"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = Join-Path $ProjectDir "venv\Scripts\python.exe"
$EnvFile = Join-Path $ProjectDir ".env"
$LogFile = Join-Path $ProjectDir "data\bot.log"
$RunnerScript = Join-Path $ProjectDir "data\_service_runner.ps1"

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Ensure-RunnerScript {
    $dataDir = Join-Path $ProjectDir "data"
    if (-not (Test-Path $dataDir)) { New-Item -ItemType Directory -Path $dataDir -Force | Out-Null }
    $runnerCode = @"
Set-Location -LiteralPath '$ProjectDir'
`$env:PYTHONUNBUFFERED = '1'
`$logPath = '$LogFile'
while (`$true) {
    Add-Content -Path `$logPath -Value "[`$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Starting Danlodchii Bot..."
    & '$PythonExe' -m bot.main *>> `$logPath
    `$code = `$LASTEXITCODE
    Add-Content -Path `$logPath -Value "[`$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Bot exited with code `$code. Restarting in 5s..."
    Start-Sleep -Seconds 5
}
"@
    Set-Content -Path $RunnerScript -Value $runnerCode -Encoding UTF8
}

switch ($Action) {
    "install" {
        if (-not (Test-Path $PythonExe)) {
            Write-Host "[ERROR] venv not found. Run install_windows.bat first." -ForegroundColor Red
            exit 1
        }
        if (-not (Test-Path $EnvFile)) {
            Write-Host "[ERROR] .env file not found. Run install_windows.bat first." -ForegroundColor Red
            exit 1
        }

        Ensure-RunnerScript

        $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($existing) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        }

        $taskAction = New-ScheduledTaskAction `
            -Execute "powershell.exe" `
            -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$RunnerScript`"" `
            -WorkingDirectory $ProjectDir

        $trigger = if (Test-IsAdmin) {
            New-ScheduledTaskTrigger -AtStartup
        } else {
            New-ScheduledTaskTrigger -AtLogOn
        }

        $settings = New-ScheduledTaskSettingsSet `
            -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries `
            -StartWhenAvailable `
            -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -RestartCount 999 `
            -RestartInterval (New-TimeSpan -Minutes 1)

        if (Test-IsAdmin) {
            $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
            Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $trigger -Settings $settings -Principal $principal -Description "Danlodchii Instagram Downloader Telegram Bot" | Out-Null
        } else {
            Register-ScheduledTask -TaskName $TaskName -Action $taskAction -Trigger $trigger -Settings $settings -Description "Danlodchii Instagram Downloader Telegram Bot" | Out-Null
            Write-Host "[WARN] Installed for current user logon (run PowerShell as Administrator for AtStartup SYSTEM service)." -ForegroundColor Yellow
        }

        Start-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 2
        Write-Host "[OK] Background task '$TaskName' installed and started!" -ForegroundColor Green
        Write-Host "Log file: $LogFile"
        Write-Host "Use '.\windows_service.ps1 status' or '.\windows_service.ps1 logs' to monitor."
    }

    "start" {
        Start-ScheduledTask -TaskName $TaskName
        Write-Host "[OK] Task '$TaskName' started." -ForegroundColor Green
    }

    "stop" {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe' OR Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
            Where-Object {
                ($_.CommandLine -and $_.CommandLine -like "*_service_runner.ps1*" -and $_.CommandLine -like "*$ProjectDir*") -or
                ($_.ExecutablePath -eq $PythonExe -and $_.CommandLine -like "*bot.main*")
            } |
            ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        Write-Host "[OK] Task '$TaskName' stopped." -ForegroundColor Green
    }

    "restart" {
        & $MyInvocation.MyCommand.Path stop
        Start-Sleep -Seconds 2
        & $MyInvocation.MyCommand.Path start
    }

    "status" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if (-not $task) {
            Write-Host "[INFO] Task '$TaskName' is not installed." -ForegroundColor Yellow
            exit 0
        }
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host "Task Name : $TaskName"
        Write-Host "State     : $($task.State)"
        Write-Host "Last Run  : $($info.LastRunTime)"
        $procs = Get-CimInstance Win32_Process -Filter "CommandLine LIKE '%bot.main%'" -ErrorAction SilentlyContinue |
            Where-Object { $_.ExecutablePath -eq $PythonExe }
        if ($procs) {
            foreach ($p in $procs) {
                $memMB = [math]::Round($p.WorkingSetSize / 1MB, 1)
                Write-Host "Bot PID   : $($p.ProcessId) (RAM: ${memMB} MB)" -ForegroundColor Green
            }
        } else {
            Write-Host "Bot PID   : Not running" -ForegroundColor Yellow
        }
    }

    "logs" {
        if (-not (Test-Path $LogFile)) {
            Write-Host "[INFO] Log file not found yet at $LogFile" -ForegroundColor Yellow
            exit 0
        }
        Get-Content -Path $LogFile -Tail 40 -Wait
    }

    "remove" {
        & $MyInvocation.MyCommand.Path stop
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Remove-Item -Path $RunnerScript -Force -ErrorAction SilentlyContinue
        Write-Host "[OK] Task '$TaskName' removed." -ForegroundColor Green
    }

    default {
        Write-Host "Danlodchii Bot - Windows Server Service Manager" -ForegroundColor Cyan
        Write-Host "Usage: .\windows_service.ps1 {install|start|stop|restart|status|logs|remove}"
    }
}
