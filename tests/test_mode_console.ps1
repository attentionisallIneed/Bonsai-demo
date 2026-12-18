# Run under Windows PowerShell -STA. Off-screen WPF with a stub controller, no mode writes.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\scripts\mode_console.ps1')
$modeNames = @{inference='AI 推理'; image='H3 图像'; video='H3 视频'; game='游戏模式'; idle='待机'}
$pageNames = @{inference='打开聊天网页'; image='打开 Imagen'; video='打开 H3 视频'}
$imagenHint = '本地 H3'
$NoBrowser = $false
$sent = [Collections.ArrayList]::new()
$copies = [Collections.ArrayList]::new()
function Copy-ConsoleCommand($text) { [void]$copies.Add($text) }

function New-ModeTransition($mode, $status) { return @{desired_mode=$mode; state_version=$status.state_version} }
function Start-ModeRequest($body) {
    if (!$body) { throw 'Unexpected status call' }
    [void]$sent.Add($body)
    return @{Task=@{IsCompleted=$false}}
}
function Open-ModePage { throw 'Unexpected browser launch' }
function Invoke-TestClick($button) {
    if (!$button.IsEnabled) { throw "Unexpected disabled button $($button.Name)" }
    $button.RaiseEvent([Windows.RoutedEventArgs]::new([Windows.Controls.Button]::ClickEvent))
}
function Show-ConsoleWindow($window) {
    $timer.Stop()
    $monitor.Dispose()
    $monitor = @{Latest=$null}
    $view = $window.Content
    $rect = [Windows.Rect]::new(0,0,972,734)
    $view.Measure($rect.Size)
    $view.Arrange($rect)
    $view.UpdateLayout()
    foreach ($key in 'Status','Video','Image','Llm') {
        Invoke-TestClick ($form.FindName("Copy$key"))
        $path = (Resolve-Path (Join-Path $PSScriptRoot '..\ai-mode.ps1')).Path.Replace("'", "''")
        if ($copies[-1] -ne "& '$path' $key" -or $sent.Count -or $commandLabel.Text -ne '已复制') {
            throw "Unexpected copy action for $key"
        }
    }
    $state = @{
        state_version=1; actual_mode='inference'; desired_mode='inference'; transition_state='succeeded'
        ready=$true; accepting=$true; queue=@{running=0;queued=2}; in_flight=@{known=$true;count=1}
        settings=@{variant='Uncensored'; context=131072; budget=-1; temperature=1.0}
        vram_used_mib=1000; vram_total_mib=2000; step='已就绪'
    }
    Show-ConsoleStatus $state
    if ($ai.IsEnabled -or !$image.IsEnabled -or !$openPage.IsEnabled -or $ui.Edited -or
        $modelBox.SelectedIndex -ne 1 -or $requests.Text -ne '1' -or $queued.Text -ne '2') { throw 'Bad initial controls' }

    $utc = [DateTime]::UtcNow
    foreach ($age in 63,58) {
        [void]$history.Add(@{UtcTime=$utc.AddSeconds(-$age); GpuPercent=0; CpuPercent=80; TemperatureC=$age})
    }
    foreach ($age in 4,2,0) {
        $monitor.Latest = @{
            UtcTime=$utc.AddSeconds(-$age); GpuPercent=0; CpuPercent=90
            VramUsedMiB=8192; VramTotalMiB=16384; VramFreeMiB=7680
            RamUsedMiB=1024; RamTotalMiB=4096; PowerWatts=16; TemperatureC=32
        }
        Update-ConsoleHardware
    }
    if ($history.Count -ne 4 -or $gpu.Load.Text -ne '0' -or $gpu.Dot.Visibility -ne 'Visible' -or
        $cpu.Axis.Text -ne '100%' -or $gpu.MemPercent.Text -ne '50%' -or $cpu.MemPercent.Text -ne '25%' -or
        $cpu.Stroke.Data.Bounds.Width -le 0) { throw 'Bad live history or card data' }
    if ($gpu.MetricValue.Text -ne '32 °C' -or $gpu.PeakC -ne 58 -or $gpu.Info.Text -notmatch '58 °C' -or
        $cpu.SwapMetric.Visibility -ne 'Collapsed') { throw 'Bad live temperature or rolling peak' }
    Invoke-TestClick $gpu.SwapMetric
    if ($gpu.Load.Text -ne '32' -or $gpu.Unit.Text -ne '°C' -or $gpu.MetricValue.Text -ne '0%' -or
        $gpu.Floor.Text -ne '30°C' -or $gpu.Axis.Text -ne '60°C' -or $gpu.Dot.Visibility -ne 'Visible' -or
        $gpu.Stroke.Data.Bounds.Width -le 0 -or $history.Count -ne 4 -or $sent.Count) { throw 'Bad temperature chart' }
    Invoke-TestClick $gpu.SwapMetric
    if ($gpu.Load.Text -ne '0' -or $gpu.Unit.Text -ne '%' -or $gpu.Axis.Text -ne '10%' -or $sent.Count) {
        throw 'Did not restore utilization view'
    }
    $monitor.Latest = @{UtcTime=$utc.AddSeconds(1); CpuPercent=19}
    Update-ConsoleHardware
    if ($gpu.Load.Text -ne '—' -or $gpu.Dot.Visibility -ne 'Hidden' -or $gpu.MemPercent.Text -ne '50%' -or
        $cpu.Load.Text -ne '19') { throw 'Bad sensor fallback' }
    if ($gpu.MetricValue.Text -ne '— °C' -or $gpu.PeakC -ne 58) { throw 'Missing temperature shown as real' }
    $monitor.Latest = @{UtcTime=$utc.AddSeconds(-10); CpuPercent=99}
    Update-ConsoleHardware
    if ($cpu.Load.Text -ne '—' -or $history.Count -or $null -ne $gpu.PeakC) { throw 'Stale sensor retained' }

    $contextBox.SelectedIndex = 4
    $budgetBox.SelectedIndex = 0
    if (!$ui.Edited) { throw 'Missing edit indication' }
    Invoke-TestClick $apply
    if ($sent.Count -ne 1 -or $sent[0].settings.context -ne 65536 -or
        $sent[0].settings.temperature -ne 0.7 -or $image.IsEnabled) { throw 'Bad submitted settings' }
    $ui.Write = $null
    Show-ConsoleStatus $state
    Invoke-TestClick $reset
    if ($modelBox.SelectedIndex -ne 0 -or $contextBox.SelectedIndex -ne 5) { throw 'Bad reset' }

    foreach ($key in 'image','video','game','idle','inference') {
        Invoke-TestClick $modeButtons[$key]
        if ($sent[-1].desired_mode -ne $key -or $ui.Active) { throw "Bad switch for $key" }
        $ui.Write = $null
        $state.actual_mode = $state.desired_mode = $key
        $state.accepting = $key -eq 'inference'
        Show-ConsoleStatus $state
        if ($modeButtons[$key].IsEnabled -or $current.Text -ne $modeNames[$key]) { throw "Bad current mode $key" }
        if ($key -eq 'image' -and ($openLabel.Text -ne '打开 Imagen' -or $hint.Text -ne $imagenHint)) {
            throw 'Missing Imagen controls'
        }
    }
    $state.transition_state = 'running'
    Show-ConsoleStatus $state
    if ($ui.Active -or $apply.IsEnabled -or $openPage.IsEnabled) { throw 'Controls enabled while switching' }
    $state.transition_state = 'succeeded'
    $state.queue.running = 1
    Show-ConsoleStatus $state
    if ($ui.Active -or $image.IsEnabled) { throw 'Enabled during queue activity' }
    Set-ConsoleUnavailable 'Disconnected'
    Update-ConsoleHardware
    if ($gpu.Memory.Text -ne '—' -or $ai.Tag -eq 'Active' -or $apply.IsEnabled) { throw 'Stale controls' }
    $window.Close()
}
Show-ModeConsole
'WPF console checks passed.'
