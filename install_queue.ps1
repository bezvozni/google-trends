$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$name = 'Google Trends Queue'
$python = Join-Path $root '.venv\Scripts\pythonw.exe'
$script = Join-Path $root 'queue_worker.py'
if (!(Test-Path -LiteralPath $python)) { throw 'Missing project pythonw.exe' }
$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($existing -and ($existing.Actions.Execute -ne $python -or $existing.Actions.Arguments -ne "-B `"$script`"")) { throw 'Task name belongs to another action' }
$action = New-ScheduledTaskAction -Execute $python -Argument "-B `"$script`"" -WorkingDirectory $root
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
# The worker exits nonzero on a stall or lost progress. Task Scheduler does not restart a
# task for a nonzero exit code, so a repeating trigger relaunches it (IgnoreNew keeps one).
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 4 -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($trigger, $repeat) -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
Get-ScheduledTask -TaskName $name | Select-Object TaskName,State
