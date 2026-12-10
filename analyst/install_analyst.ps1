# Runs the analyst every hour as a scheduled task (issue #48, ADR-0013).
# Without regular runs each new generation of nodes waits for a verdict and
# collection beyond depth 1 stops. Run this once by hand; it does not start a run.
# The Jev key is read by the run from the user environment variable
# TYPESAFE_API_KEY; this script never reads or stores it.
param(
    [int]$Minutes = 60,
    [double]$BudgetUsd = 0.10,
    # Working data outside the code (issue #5); otherwise TRENDS_DATA_DIR, otherwise data\.
    [string]$DataDir = ''
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$name = 'Google Trends Analyst'
$python = Join-Path $root 'analyst\.venv\Scripts\pythonw.exe'
# Same places as trends/paths.py: TRENDS_DATA_DIR and TRENDS_DB move them (issue #4).
$data = if ($DataDir) { $DataDir } elseif ($env:TRENDS_DATA_DIR) { $env:TRENDS_DATA_DIR } else { Join-Path $root 'data' }
$db = if ($env:TRENDS_DB) { $env:TRENDS_DB } else { Join-Path $data 'queue\trends.sqlite' }
# Hidden pythonw has no console: each run appends its result or error here (data\ is outside git).
$log = Join-Path $data 'analyst.log'
if (!(Test-Path -LiteralPath $python)) { throw 'Missing analyst\.venv: see analyst\README.md' }
if (!(Test-Path -LiteralPath $db)) { throw "Missing database $db" }
$arguments = "-B -m analyst --db `"$db`" --budget-usd $($BudgetUsd.ToString([Globalization.CultureInfo]::InvariantCulture)) --log `"$log`""
$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
# Re-registering replaces only our own analyst run; any other action is someone else's task.
if ($existing -and ($existing.Actions.Execute -ne $python -or $existing.Actions.Arguments -notlike '-B -m analyst --db *')) { throw 'Task name belongs to another action' }
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $root
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
# IgnoreNew: a long run (the first one over the whole base) is never doubled.
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 7 -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden
Register-ScheduledTask -TaskName $name -Action $action -Trigger $repeat -Principal $principal -Settings $settings -Force | Out-Null
Get-ScheduledTask -TaskName $name | Select-Object TaskName,State
