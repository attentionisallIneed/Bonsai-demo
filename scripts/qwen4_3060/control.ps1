param([ValidateSet('Start','Stop','Status')][string]$Action='Status')
$ErrorActionPreference='Stop'
$work=Join-Path $PSScriptRoot '..\..\.cache\qwen4-3060'
$flag=Join-Path $work 'stop'
$status=Join-Path $work 'resident\status.json'
$task='StudyQwen3060'
if ($Action -ne 'Status') {
    # Older desktop shortcuts may enter via a junction under Documents.
    $scripts = Get-Item -LiteralPath (Split-Path -Parent $PSScriptRoot)
    $physical = if ($scripts.LinkType -eq 'Junction') { [string]($scripts.Target | Select-Object -First 1) } else { $scripts.FullName }
    $python = [IO.Path]::GetFullPath("$physical\..\..\imagen\.runtime\venv\Scripts\python.exe")
    if (!(Test-Path -LiteralPath $python)) { throw '找不到 Imagen 运行环境，无法核实 H3 状态。' }
    $verb = if ($Action -eq 'Start') {'start-llm'} else {'stop-llm'}
    $result = $null
    & $python -B -X utf8 "$PSScriptRoot\study_mode.py" $verb | ForEach-Object {
        $eventData = $_ | ConvertFrom-Json
        if ($eventData.progress) { Write-Host $eventData.progress }
        else { $result = $eventData }
    }
    if (!$result) { throw '模式控制异常，请检查切换日志。' }
    if ($LASTEXITCODE -ne 0 -or !$result.ok) { throw $result.message }
}
$state = Get-ScheduledTask $task
$s = $null
if (Test-Path -LiteralPath $status) { $s = Get-Content -LiteralPath $status -Raw | ConvertFrom-Json }
$age = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $s.at
$fresh = $state.State -eq 'Running' -and $s -and $age -ge -2 -and $age -lt 15
[pscustomobject]@{Task=$state.State; StopRequested=(Test-Path $flag); LocalState=$s.state; Fresh=$fresh; Busy=$s.busy; Context=$s.context; Server=$s.pid; FRP=$s.frpc; Error=$s.error} | Format-List
