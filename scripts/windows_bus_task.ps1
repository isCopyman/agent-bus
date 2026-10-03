param(
    [ValidateSet('Install','Start','Stop','Status','Uninstall')]
    [string]$Action = 'Status',
    [string]$DataDir = (Join-Path ([Environment]::GetFolderPath('UserProfile')) '.agent-bus'),
    [string]$Pythonw = '',
    [ValidateRange(1,65535)][int]$Port = 7777
)
$ErrorActionPreference = 'Stop'
$taskName = 'AgentBus-Background'
$marker = 'Agent Bus independent Windows background task v1'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$DataDir = [IO.Path]::GetFullPath($DataDir)
$deployDir = Join-Path $DataDir 'windows'
$worker = Join-Path $deployDir 'windows_bus_worker.py'

function Get-OwnedTask {
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
    if ($task) {
        $owner = $task.Principal.UserId
        if ($owner -notlike 'S-1-*') {
            $owner = ([Security.Principal.NTAccount]$owner).Translate([Security.Principal.SecurityIdentifier]).Value
        }
        if ($task.Description -ne $marker -or $owner -ne $sid) {
            throw "Task $taskName belongs to another configuration; not modifying it."
        }
    }
    return $task
}

function Get-Listener {
    @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Get-BusStatus {
    $task = Get-OwnedTask
    $listener = @(Get-Listener)
    $health = $false
    if ($listener.Count -gt 0) {
        try {
            $token = [IO.File]::ReadAllText((Join-Path $DataDir 'token')).Trim()
            $reply = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/health" -Headers @{Authorization="Bearer $token"} -TimeoutSec 3
            $health = ($reply.ok -eq $true -and $reply.backend -eq 'http-server')
        } catch { $health = $false }
    }
    $lastResult = $null
    if ($task) {$lastResult = (Get-ScheduledTaskInfo -TaskName $taskName -TaskPath '\').LastTaskResult}
    [pscustomobject]@{
        TaskName=$taskName; Installed=[bool]$task; State=$(if($task){[string]$task.State}else{'Not installed'})
        Healthy=$health; ListenerPids=@($listener.OwningProcess | Sort-Object -Unique)
        LastTaskResult=$lastResult; Log=(Join-Path $DataDir 'windows-background.log')
    }
}

function New-OwnerTokenIfMissing {
    $path=Join-Path $DataDir 'admin-token'
    if (Test-Path -LiteralPath $path -PathType Leaf) {return}
    $bytes=New-Object byte[] 32
    $rng=[Security.Cryptography.RandomNumberGenerator]::Create()
    try {$rng.GetBytes($bytes)} finally {$rng.Dispose()}
    $token=[BitConverter]::ToString($bytes).Replace('-','').ToLowerInvariant()
    $utf8NoBom=New-Object Text.UTF8Encoding($false)
    [IO.File]::WriteAllText($path,$token,$utf8NoBom)
}

switch ($Action) {
    'Install' {
        $existing = Get-OwnedTask
        if ($existing -and $existing.State -eq 'Running') {throw 'Stop the task before installing/updating its launcher.'}
        foreach ($name in @('bus.db','token')) {
            if (!(Test-Path -LiteralPath (Join-Path $DataDir $name) -PathType Leaf)) {throw "Existing $name is required; no new database/token will be created."}
        }
        New-OwnerTokenIfMissing
        if (!$Pythonw) {$Pythonw=(Get-Command pythonw.exe -ErrorAction Stop).Source}
        $Pythonw=(Resolve-Path -LiteralPath $Pythonw).Path
        if ([IO.Path]::GetFileName($Pythonw) -ine 'pythonw.exe') {throw 'Use pythonw.exe from the environment where agent-bus is installed.'}
        New-Item -ItemType Directory -Path $deployDir -Force | Out-Null
        foreach ($name in @('windows_bus_task.ps1','windows_bus_worker.py','start_bus_background.cmd','stop_bus_background.cmd','status_bus_background.cmd')) {
            $source=Join-Path $PSScriptRoot $name
            $destination=Join-Path $deployDir $name
            if ([IO.Path]::GetFullPath($source) -ne [IO.Path]::GetFullPath($destination)) {
                if ((Test-Path -LiteralPath $destination) -and !$existing -and
                    (Get-FileHash -LiteralPath $source).Hash -ne (Get-FileHash -LiteralPath $destination).Hash) {
                    throw "Unmanaged launcher already exists: $destination"
                }
                Copy-Item -LiteralPath $source -Destination $destination -Force
            }
        }
        $arguments='"'+$worker+'" --data-dir "'+$DataDir+'" --port '+$Port
        $taskAction=New-ScheduledTaskAction -Execute $Pythonw -Argument $arguments -WorkingDirectory $DataDir
        # S4U: no password, no console, no elevation; suitable for this local HTTP daemon.
        $principal=New-ScheduledTaskPrincipal -UserId $sid -LogonType S4U -RunLevel Limited
        $settings=New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $taskAction -Principal $principal -Settings $settings -Description $marker -Force -ErrorAction Stop | Out-Null
        # Deliberately no trigger: manual start, not automatic logon/boot execution.
        Get-BusStatus
    }
    'Start' {
        $task=Get-OwnedTask
        if (!$task) {throw 'Install the task first.'}
        if ($task.State -eq 'Running') {
            $status=Get-BusStatus
            if (!$status.Healthy) {throw 'Task is running but health check failed; inspect windows-background.log.'}
            $status
            break
        }
        if (@(Get-Listener).Count -gt 0) {throw "Port $Port is already occupied by an unmanaged process; not starting or killing anything."}
        Start-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction Stop
        $deadline=(Get-Date).AddSeconds(20)
        do {
            Start-Sleep -Milliseconds 500
            $status=Get-BusStatus
            if ($status.State -eq 'Running' -and $status.Healthy) {$status; break}
        } while ((Get-Date) -lt $deadline)
        if ($status.State -ne 'Running' -or !$status.Healthy) {throw "Startup health check failed. See $($status.Log); task result $($status.LastTaskResult)."}
    }
    'Stop' {
        $task=Get-OwnedTask
        if ($task) {
            Stop-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction Stop
            $deadline=(Get-Date).AddSeconds(10)
            do {
                Start-Sleep -Milliseconds 250
                $task=Get-OwnedTask
                $remaining=@(Get-Listener)
            } while (($task.State -eq 'Running' -or $remaining.Count -gt 0) -and (Get-Date) -lt $deadline)
            if ($task.State -eq 'Running') {throw 'Task has not stopped; no unrelated processes were terminated.'}
            if ($remaining.Count -gt 0) {throw 'Task stopped but the port is still occupied; no other process was terminated.'}
        }
        Get-BusStatus
    }
    'Status' {Get-BusStatus}
    'Uninstall' {
        $task=Get-OwnedTask
        if ($task -and $task.State -eq 'Running') {throw 'Stop the task before unregistering it.'}
        if ($task) {Unregister-ScheduledTask -TaskName $taskName -TaskPath '\' -Confirm:$false -ErrorAction Stop}
        # Keep scripts, logs, database, token, contacts and attachments.
        Get-BusStatus
    }
}
