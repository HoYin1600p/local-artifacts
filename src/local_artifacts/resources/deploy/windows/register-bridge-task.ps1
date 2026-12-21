<#
.SYNOPSIS
    Registers, starts, or removes the user-level LocalArtifactsBridge Scheduled Task.
.DESCRIPTION
    Creates an idempotent, non-elevated Windows Scheduled Task triggered AtLogOn
    that launches the zero-LLM push bridge windowless via pythonw.exe.
    Configures RestartCount=999, RestartInterval=PT1M, ExecutionTimeLimit=PT0S,
    and DisallowStartIfOnBatteries=false.
#>
[CmdletBinding()]
param(
    [string]$TaskName = "LocalArtifactsBridge",
    [string]$PythonExe = "",
    [string]$ConfigPath = "",
    [string]$WorkingDirectory = "",
    [switch]$Start,
    [switch]$Uninstall,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Resolve-BridgePython {
    param([string]$Requested)
    if ($Requested -and (Test-Path -LiteralPath $Requested)) {
        return (Resolve-Path -LiteralPath $Requested).Path
    }
    if ($Requested) {
        return $Requested
    }
    $pyw = Get-Command "pythonw.exe" -ErrorAction SilentlyContinue
    if ($pyw) {
        return $pyw.Source
    }
    $py = Get-Command "python.exe" -ErrorAction SilentlyContinue
    if ($py) {
        $sibling = Join-Path (Split-Path -Parent $py.Source) "pythonw.exe"
        if (Test-Path -LiteralPath $sibling) {
            return $sibling
        }
        return $py.Source
    }
    return "pythonw.exe"
}

$actions = New-Object System.Collections.Generic.List[string]
$started = $false

if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        $actions.Add("Stop-ScheduledTask -TaskName $TaskName (if running)")
        $actions.Add("Unregister-ScheduledTask -TaskName $TaskName -Confirm:`$false")
        if (-not $DryRun) {
            try {
                Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            } catch {
                # Task may not currently be running.
            }
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        }
    } else {
        $actions.Add("Task '$TaskName' not found; nothing to unregister")
    }

    [PSCustomObject]@{
        ok = $true
        task_name = $TaskName
        actions = @($actions)
        started = $false
        dry_run = [bool]$DryRun
        uninstalled = $true
    } | ConvertTo-Json -Compress
    exit 0
}

$resolvedPython = Resolve-BridgePython -Requested $PythonExe
$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$arguments = "-m local_artifacts.bridge.main"
$workDir = if ($WorkingDirectory) { $WorkingDirectory } else { $env:LOCALAPPDATA }

if ($ConfigPath) {
    # Escape embedded quotes / trailing backslash for Windows argv quoting.
    $escapedConfig = $ConfigPath -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1'
    $arguments = "$arguments --config `"$escapedConfig`""
}

if ($workDir) {
    $actions.Add("Ensure working directory exists: $workDir")
    if (-not $DryRun -and -not (Test-Path -LiteralPath $workDir)) {
        New-Item -ItemType Directory -Path $workDir -Force | Out-Null
    }
}

$actions.Add("Register Scheduled Task '$TaskName' (AtLogOn, RestartCount=999, RestartInterval=PT1M, ExecutionTimeLimit=PT0S, DisallowStartIfOnBatteries=false)")
$actions.Add("Action: $resolvedPython $arguments")

if (-not $DryRun) {
    $taskAction = if ($workDir) {
        New-ScheduledTaskAction -Execute $resolvedPython -Argument $arguments -WorkingDirectory $workDir
    } else {
        New-ScheduledTaskAction -Execute $resolvedPython -Argument $arguments
    }
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
    $principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1) `
        -MultipleInstances IgnoreNew

    # Explicitly assert key XML fields required by cross-platform reliability policy.
    $settings.DisallowStartIfOnBatteries = $false
    $settings.StopIfGoingOnBatteries = $false
    $settings.ExecutionTimeLimit = "PT0S"
    $settings.RestartInterval = "PT1M"
    $settings.RestartCount = 999

    Register-ScheduledTask `
        -TaskName $TaskName `
        -Action $taskAction `
        -Trigger $trigger `
        -Principal $principal `
        -Settings $settings `
        -Description "local-artifacts zero-LLM push bridge daemon" `
        -Force | Out-Null
}

if ($Start) {
    $actions.Add("Restart Scheduled Task '$TaskName' (stop if running, then start)")
    if (-not $DryRun) {
        $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($existingTask -and $existingTask.State -eq "Running") {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            for ($i = 0; $i -lt 15; $i++) {
                $existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
                if (-not $existingTask -or $existingTask.State -ne "Running") {
                    break
                }
                Start-Sleep -Milliseconds 200
            }
        }
        Start-ScheduledTask -TaskName $TaskName
        $started = $true
    }
}

[PSCustomObject]@{
    ok = $true
    task_name = $TaskName
    python = $resolvedPython
    arguments = $arguments
    actions = @($actions)
    started = $started
    dry_run = [bool]$DryRun
    uninstalled = $false
} | ConvertTo-Json -Compress
