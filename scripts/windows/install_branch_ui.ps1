param(
    # Working data outside the code (issue #5): with -DataDir the task starts the panel service
    # through trends.launch, which sets TRENDS_DATA_DIR for it and its UI.
    [string]$DataDir = ''
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$here = $PSScriptRoot
$icon = Join-Path $root 'trends\panel\static\branch_icon.ico'
$name = 'Google Trends Branches'
$python = [System.IO.Path]::GetFullPath((Join-Path $root '.venv/Scripts/pythonw.exe'))
$plain = '-X utf8 -B -m trends.panel.branch_service'
$arguments = if ($DataDir) { "-X utf8 -B -m trends.launch --data `"$DataDir`" trends.panel.branch_service" } else { $plain }
$legacy = "-X utf8 -B `"$(Join-Path $root 'branch_service.py')`""
foreach ($path in @($python, (Join-Path $root 'trends\panel\branch_service.py'), $icon)) {
    if (!(Test-Path -LiteralPath $path)) { throw "Missing required UI file: $path" }
}
$existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($existing -and ($existing.Actions.Execute -ne $python -or ($existing.Actions.Arguments -ne $plain -and $existing.Actions.Arguments -notlike '-X utf8 -B -m trends.launch --data * trends.panel.branch_service' -and $existing.Actions.Arguments -ne $legacy))) {
    throw 'Task name belongs to another action'
}
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $root
$login = New-ScheduledTaskTrigger -AtLogOn -User $user
$retry = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden
$settings.Priority = 6
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($login, $retry) -Principal $principal -Settings $settings -Force | Out-Null

$desktop = [Environment]::GetFolderPath('DesktopDirectory')
$shortcutPath = Join-Path $desktop 'Google Trends — ветки.lnk'
$shell = New-Object -ComObject WScript.Shell
if (Test-Path -LiteralPath $shortcutPath) {
    $old = $shell.CreateShortcut($shortcutPath)
    if ($old.Arguments -notlike "*open_branches.ps1*") { throw 'Desktop shortcut belongs to another target' }
}
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe'
$shortcut.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$(Join-Path $here 'open_branches.ps1')`""
$shortcut.WorkingDirectory = $root
$shortcut.IconLocation = "$icon,0"
$shortcut.Description = 'Дерево запросов Google Trends: добавление, подрезка и удаление веток'
$shortcut.WindowStyle = 7
$shortcut.Save()
Start-ScheduledTask -TaskName $name
Write-Output "Task: $name"
Write-Output "Shortcut: $shortcutPath"
