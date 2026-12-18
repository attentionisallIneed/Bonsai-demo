# Local presentation only. Latest is a single immutable snapshot from the monitor thread.
function New-HardwareCard($control, $name, $caption, $memory) {
    [void]$control.ApplyTemplate()
    $card = @{}
    foreach ($key in 'Device','Caption','Load','Unit','MemLabel','Memory','MemPercent','Bar','Info','Free',
                     'Axis','Floor','Chart','Stroke','Fill','Dot','Period','SwapMetric','TempIcon','MetricLabel','MetricValue') {
        $card[$key] = $control.Template.FindName($key, $control)
    }
    $card.Device.Text = $name
    $card.Caption.Text = $caption
    $card.MemLabel.Text = $memory
    return $card
}

function Set-GpuMetric($card, [bool]$temperature) {
    $card.ShowTemperature = $temperature
    $card.Period.Visibility = 'Collapsed'
    $card.SwapMetric.Visibility = 'Visible'
    $card.TempIcon.Visibility = if ($temperature) { 'Collapsed' } else { 'Visible' }
    $card.MetricLabel.Text = if ($temperature) { '利用率' } else { '温度' }
    $card.SwapMetric.ToolTip = if ($temperature) { '查看近 60 秒的 GPU 利用率' } else { '查看近 60 秒的 GPU 温度' }
    $card.SwapMetric.Foreground = if ($temperature) { '#48DCC1' } else { '#FFC07A' }
    $card.SwapMetric.Background = if ($temperature) { '#133332' } else { '#322820' }
    $card.SwapMetric.BorderBrush = if ($temperature) { '#27524B' } else { '#57412D' }
    $card.Caption.Text = if ($temperature) { 'GPU 温度' } else { 'GPU 利用率' }
    $card.Caption.ToolTip = if ($temperature) { 'NVIDIA 驱动报告的 GPU 核心温度' } else { '显卡计算负载与显存占用分别统计。' }
    $card.Load.Foreground = $card.Unit.Foreground = if ($temperature) { '#FFC07A' } else { '#48DCC1' }
    $card.Unit.Text = if ($temperature) { '°C' } else { '%' }
}

function Set-CardMemory($card, $used, $total, $free) {
    $card.Free.Text = if ($null -ne $free) { '可用 {0:N1} GiB' -f ($free / 1024) } else { '' }
    if ($null -eq $used -or !$total) {
        $card.Memory.Text = $card.MemPercent.Text = '—'
        $card.Bar.RenderTransform = [Windows.Media.ScaleTransform]::new(0, 1)
        $card.Memory.ToolTip = $null
        return
    }
    $ratio = [Math]::Max(0.0, [Math]::Min(1.0, $used / $total))
    $card.Memory.Text = '{0:N1} / {1:N1} GiB' -f ($used / 1024), ($total / 1024)
    $card.MemPercent.Text = '{0:N0}%' -f (100 * $ratio)
    $card.Bar.RenderTransform = [Windows.Media.ScaleTransform]::new($ratio, 1)
    $card.Memory.ToolTip = '已用 {0:N0} MiB，合计 {1:N0} MiB' -f $used, $total
}

function Set-CardChart($card, $history, $property) {
    $width = $card.Chart.ActualWidth
    $height = $card.Chart.ActualHeight
    $card.Dot.Visibility = 'Hidden'
    $card.Fill.Data = $card.Stroke.Data = $null
    $card.Axis.Text = $card.Floor.Text = ''
    if (!$history.Count -or $width -le 0 -or $height -le 0) { return }

    # Label the vertical scale and draw only observed time. Missing samples break the line.
    $latest = $history[$history.Count - 1]
    if ($property -eq 'TemperatureC') {
        if ($null -eq $card.PeakC) { return }
        $bottom = [Math]::Max(0.0, [Math]::Floor(($card.LowC - 2) / 10) * 10)
        $top = [Math]::Ceiling(($card.PeakC + 2) / 10) * 10
    } else {
        $bottom = 0
        $peak = 0
        foreach ($s in $history) { if ($s.$property -gt $peak) { $peak = $s.$property } }
        $top = if ($peak -le 10) { 10 } elseif ($peak -le 25) { 25 } elseif ($peak -le 50) { 50 } else { 100 }
    }
    $card.Axis.Text = "$top$($card.Unit.Text)"
    $card.Floor.Text = "$bottom$($card.Unit.Text)"
    $line = [Windows.Media.StreamGeometry]::new()
    $area = [Windows.Media.StreamGeometry]::new()
    $stroke = $line.Open()
    $fill = $area.Open()
    $last = $null
    try {
        foreach ($s in $history) {
            if ($last -and ($null -eq $s.$property -or ($s.UtcTime - $last).TotalSeconds -gt 5)) {
                $fill.LineTo([Windows.Point]::new($x, $height), $true, $false)
                $last = $null
            }
            if ($null -eq $s.$property) { continue }
            $x = $width * (1 - ($latest.UtcTime - $s.UtcTime).TotalSeconds / 60)
            $y = $height * (($top - $s.$property) / ($top - $bottom))
            $point = [Windows.Point]::new($x, $y)
            if (!$last) {
                $stroke.BeginFigure($point, $false, $false)
                $fill.BeginFigure([Windows.Point]::new($x, $height), $true, $true)
            } else {
                $stroke.LineTo($point, $true, $false)
            }
            $fill.LineTo($point, $true, $false)
            $last = $s.UtcTime
        }
        if ($last) {
            $fill.LineTo([Windows.Point]::new($x, $height), $true, $false)
            [Windows.Controls.Canvas]::SetLeft($card.Dot, $x - 7)
            [Windows.Controls.Canvas]::SetTop($card.Dot, $y - 7)
            $card.Dot.Visibility = 'Visible'
        }
    } finally {
        $stroke.Close()
        $fill.Close()
    }
    $line.Freeze()
    $area.Freeze()
    $card.Stroke.Data = $line
    $card.Fill.Data = $area
}

function Update-ConsoleHardware {
    $sample = $monitor.Latest
    $now = [DateTime]::UtcNow
    if ($sample -and ($now - $sample.UtcTime).TotalSeconds -gt 6) { $sample = $null }
    $changed = ($sample -ne $hardware.Last)
    if (!$changed -and !$hardware.Resize -and !$hardware.Fallback) { return }
    $hardware.Resize = $false
    $hardware.Fallback = $false
    if ($changed) {
        $hardware.Last = $sample
        if (!$sample -or ($history.Count -and $sample.UtcTime -le $history[$history.Count - 1].UtcTime)) {
            $history.Clear()
        }
        if ($sample) {
            while ($history.Count -and ($sample.UtcTime - $history[0].UtcTime).TotalSeconds -gt 60) {
                $history.RemoveAt(0)
            }
            [void]$history.Add($sample)
        }
    }

    if ($sample.GpuName) { $gpu.Device.Text = $sample.GpuName }
    if ($sample.CpuName) {
        $cpu.Device.ToolTip = $sample.CpuName
        $cpu.Device.Text = $sample.CpuName -replace '^\d+th Gen ', '' -replace '\((R|TM)\)', ''
    }
    $cpu.Load.Text = if ($null -ne $sample.CpuPercent) { '{0:N0}' -f $sample.CpuPercent } else { '—' }
    $gpuLoad = if ($null -ne $sample.GpuPercent) { '{0:N0}' -f $sample.GpuPercent } else { '—' }
    $gpuTemp = if ($null -ne $sample.TemperatureC) { '{0:N0}' -f $sample.TemperatureC } else { '—' }
    $gpu.Load.Text = if ($gpu.ShowTemperature) { $gpuTemp } else { $gpuLoad }
    $gpu.MetricValue.Text = if ($gpu.ShowTemperature) { "$gpuLoad%" } else { "$gpuTemp °C" }
    $gpu.LowC = $gpu.PeakC = $null
    foreach ($s in $history) {
        if ($null -eq $s.TemperatureC) { continue }
        if ($null -eq $gpu.PeakC -or $s.TemperatureC -gt $gpu.PeakC) { $gpu.PeakC = $s.TemperatureC }
        if ($null -eq $gpu.LowC -or $s.TemperatureC -lt $gpu.LowC) { $gpu.LowC = $s.TemperatureC }
    }
    $gpu.Info.Text = @(
        if ($null -ne $gpu.PeakC) { '近 60 秒最高 {0:N0} °C' -f $gpu.PeakC }
        if ($null -ne $sample.PowerWatts) { '功耗 {0:N1} W' -f $sample.PowerWatts }
    ) -join '    ·    '
    $cpu.Info.Text = @(
        if ($sample.CoreCount) { "$($sample.CoreCount) 核心" }
        if ($sample.ThreadCount) { "$($sample.ThreadCount) 线程" }
    ) -join '    ·    '
    $free = if ($sample.RamTotalMiB) { $sample.RamTotalMiB - $sample.RamUsedMiB }
    Set-CardMemory $cpu $sample.RamUsedMiB $sample.RamTotalMiB $free
    if (!$sample.VramTotalMiB -and $now -lt $ui.ValidUntil) {
        Set-CardMemory $gpu $ui.Status.vram_used_mib $ui.Status.vram_total_mib $null
    } else {
        Set-CardMemory $gpu $sample.VramUsedMiB $sample.VramTotalMiB $sample.VramFreeMiB
    }
    $metric = if ($gpu.ShowTemperature) { 'TemperatureC' } else { 'GpuPercent' }
    Set-CardChart $gpu $history $metric
    Set-CardChart $cpu $history 'CpuPercent'
    $sampling.Text = if (!$sample -and $monitor -and $now -lt $hardware.Warmup) { '正在采样…' }
        elseif (!$sample) { '硬件监控暂不可用' }
        elseif ($null -eq $sample.GpuPercent -or $null -eq $sample.CpuPercent -or $null -eq $sample.TemperatureC) { '部分传感器暂不可用' }
        else { '硬件监控   ·   每 2 秒采样' }
}
