param(
    # Working data outside the code (issue #5): with -DataDir the task starts the supervisor
    # through trends.launch, which sets TRENDS_DATA_DIR for it and its workers.
    [string]$DataDir = ''
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$name = 'Google Trends Queue'
$python = Join-Path $root '.venv\Scripts\pythonw.exe'
# The supervisor keeps N workers (setting worker_slots, default 1), one per slot (issue #31).
$plain = '-B -m trends.collector.queue_supervisor'
$arguments = if ($DataDir) { "-B -m trends.launch --data `"$DataDir`" trends.collector.queue_supervisor" } else { $plain }
# Actions of earlier layouts (scripts in the repository root) are replaced too.
$legacy = @("-B `"$(Join-Path $root 'queue_supervisor.py')`"", "-B `"$(Join-Path $root 'queue_worker.py')`"")
if (!(Test-Path -LiteralPath $python)) { throw 'Missing project pythonw.exe' }
$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
# Re-registering replaces the single-worker action; any other action is someone else's task.
if ($existing -and ($existing.Actions.Execute -ne $python -or ($existing.Actions.Arguments -ne $plain -and $existing.Actions.Arguments -notlike '-B -m trends.launch --data * trends.collector.queue_supervisor' -and $legacy -notcontains $existing.Actions.Arguments))) { throw 'Task name belongs to another action' }
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $root
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
# The supervisor restarts workers that exit on a stall. If the supervisor itself ends,
# the repeating trigger relaunches it (IgnoreNew keeps one; slot locks keep workers single).
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4 -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($trigger, $repeat) -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
Get-ScheduledTask -TaskName $name | Select-Object TaskName,State
