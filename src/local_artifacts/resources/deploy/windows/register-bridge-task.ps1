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

function Wait-BridgeProcessExit {
    param(
        [string]$ConfigPath = "",
        [int]$MaxAttempts = 25,
        [int]$SleepMs = 200
    )
    $configNeedle = if ($ConfigPath) { [regex]::Escape($ConfigPath) } else { "" }
    for ($attempt = 0; $attempt -lt $MaxAttempts; $attempt++) {
        $alive = @()
        try {
            $procs = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe' OR Name = 'python.exe'" -ErrorAction Stop
            if ($procs) {
                $alive = @(
                    $procs | Where-Object {
                        $cmd = $_.CommandLine
                        if (-not $cmd -or ($cmd -notmatch 'local_artifacts\.bridge\.main')) {
                            return $false
                        }
                        if ($configNeedle) {
                            return ($cmd -match $configNeedle)
                        }
                        return $true
                    }
                )
            }
        } catch {
            # Restricted CIM environments may block Win32_Process queries.
            return $true
        }
        if ($alive.Count -eq 0) {
            return $true
        }
        if ($attempt -lt ($MaxAttempts - 1)) {
            Start-Sleep -Milliseconds $SleepMs
        }
    }
    return $false
}

$actions = New-Object System.Collections.Generic.List[string]
$started = $false

if ($Uninstall) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        $actions.Add("Stop-ScheduledTask -TaskName $TaskName (if running)")
        $actions.Add("Wait for local_artifacts.bridge.main process exit (up to 5s)")
        $actions.Add("Unregister-ScheduledTask -TaskName $TaskName -Confirm:`$false")
        if (-not $DryRun) {
            try {
                Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            } catch {
                # Task may not currently be running.
            }
            [void](Wait-BridgeProcessExit -ConfigPath $ConfigPath -MaxAttempts 25 -SleepMs 200)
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
    $actions.Add("Restart Scheduled Task '$TaskName' (stop if running, wait for bridge process exit, then start)")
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
        $exited = Wait-BridgeProcessExit -ConfigPath $ConfigPath -MaxAttempts 25 -SleepMs 200
        if (-not $exited) {
            throw "Timed out waiting for existing local_artifacts.bridge.main process to exit after stopping '$TaskName'; refusing to start a duplicate instance that would race on bridge.lock."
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
