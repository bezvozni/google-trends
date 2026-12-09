$ErrorActionPreference = 'Stop'
$url = 'http://127.0.0.1:8766/'
Start-ScheduledTask -TaskName 'Google Trends Branches'
for ($attempt = 0; $attempt -lt 40; $attempt++) {
    try {
        $status = Invoke-RestMethod ($url + 'api/health') -TimeoutSec 2
        if ($status.service -eq 'google-trends-branches') {
            Start-Process $url
            exit 0
        }
    } catch { }
    Start-Sleep -Milliseconds 500
}
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.MessageBox]::Show('Интерфейс ещё запускается. Повторите открытие через несколько секунд. Журнал: google-trends/data/ui/service.log', 'Google Trends — ветки') | Out-Null
exit 1
