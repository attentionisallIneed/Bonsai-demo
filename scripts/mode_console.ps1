# Dot-sourced by model_launcher.ps1. All workload changes go through the controller.
. (Join-Path $PSScriptRoot 'mode_monitor.ps1')

function Show-ConsoleWindow($window) {
    [void]$window.ShowDialog()
}

function Copy-ConsoleCommand($text) {
    [Windows.Clipboard]::SetText($text)
}

function New-ConsoleMonitor {
    if (!('ModeConsole.HardwareMonitor' -as [type])) {
        Add-Type -Path (Join-Path $PSScriptRoot 'ModeHardware.cs')
    }
    return [ModeConsole.HardwareMonitor]::new()
}

function Show-ModeConsole {
    Add-Type -AssemblyName PresentationFramework
    $xaml = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'ModeConsole.xaml'))
    $form = [Windows.Markup.XamlReader]::Parse($xaml)
    # Keep the dashboard itself out of the GPU workload we are measuring.
    $form.Add_SourceInitialized({
        [Windows.PresentationSource]::FromVisual($form).CompositionTarget.RenderMode = 'SoftwareOnly'
    })
    $timer = [Windows.Threading.DispatcherTimer]::new()
    $form.Height = [Math]::Min($form.Height, [Windows.SystemParameters]::WorkArea.Height)
    $form.Width = [Math]::Min($form.Width, [Windows.SystemParameters]::WorkArea.Width)
    $accent = '#89B8FF'
    $muted = '#A6B7D0'
    $errorColor = '#FF9394'
    $ui = @{
        Status = $null; Read = $null; Write = $null; ReadAfter = [DateTime]::MinValue
        Seeded = $false; Edited = $false; OpenAfter = ''; Problem = ''; Active = $false
        ValidUntil = [DateTime]::MinValue; Syncing = $false; CopiedUntil = $null
    }
    foreach ($name in 'Current','Detail','Updated','Refresh','Badge','BadgeBg','Requests','Running','Queued',
             'Ai','Image','Video','Music','Game','Stop','OpenPage','OpenLabel','Web','Hint','Sampling',
             'ModelBox','ContextBox','BudgetBox','TempBox','Edited','Reset','Apply') {
        Set-Variable -Name $name -Value $form.FindName($name)
    }
    $modeButtons = @{ inference = $ai; image = $image; video = $video; music = $music; game = $game; idle = $stop }
    $boxes = @($modelBox, $contextBox, $budgetBox, $tempBox)
    $gpu = New-HardwareCard ($form.FindName('Gpu')) '显卡' 'GPU 利用率' '显存'
    $cpu = New-HardwareCard ($form.FindName('Cpu')) '处理器' 'CPU 利用率' '系统内存'
    $gpu.Free.ToolTip = '可用显存由 NVIDIA 驱动报告，不包含驱动保留的空间。'
    Set-GpuMetric $gpu $false
    $cpu.Caption.ToolTip = '全机在采样间隔内的 CPU 非空闲时间占比'
    foreach ($card in @($cpu, $gpu)) {
        $card.Chart.ToolTip = '最近 60 秒的利用率。纵轴按这段时间的峰值自动调整。'
    }
    $history = [Collections.ArrayList]::new()
    $hardware = @{ Last = $null; Resize = $true; Fallback = $false; Warmup = [DateTime]::UtcNow.AddSeconds(6) }
    $monitor = $null

    function Set-ConsoleSettings($settings) {
        # SelectionChanged also fires for updates from the controller.
        $ui.Syncing = $true
        try {
            Set-ConsoleValues $settings
        } finally {
            $ui.Syncing = $false
        }
    }

    function Set-ConsoleValues($settings) {
        $modelBox.SelectedIndex = [array]::IndexOf($variants, [string]$settings.variant)
        $size = [int]$settings.context
        if ($size -notin $sizes) {
            [void]$sizes.Add($size)
            [void]$contextBox.Items.Add("$size tokens")
        }
        $contextBox.SelectedIndex = $sizes.IndexOf($size)
        $budget = [int]$settings.budget
        if ($budget -notin $budgets) {
            [void]$budgets.Add($budget)
            [void]$budgetBox.Items.Add("$budget token")
        }
        $budgetBox.SelectedIndex = $budgets.IndexOf($budget)
        $temperature = [double]$settings.temperature
        if ($temperature -notin $temperatures) {
            [void]$temperatures.Add($temperature)
            [void]$tempBox.Items.Add([string]$temperature)
        }
        $recommended = if ($settings.budget -eq 0) { 0.7 } else { 1.0 }
        $tempBox.SelectedIndex = if ($temperature -eq $recommended) { 0 }
            else { 1 + $temperatures.IndexOf($temperature) }
    }

    function Get-ConsoleSettings {
        if ($modelBox.SelectedIndex -lt 0 -or $contextBox.SelectedIndex -lt 0 -or $budgetBox.SelectedIndex -lt 0) {
            throw '请先选择完整的推理设置。'
        }
        $budget = $budgets[$budgetBox.SelectedIndex]
        $temperature = if ($tempBox.SelectedIndex -gt 0) {
            $temperatures[$tempBox.SelectedIndex - 1]
        } elseif ($budget -eq 0) { 0.7 } else { 1.0 }
        return @{
            variant = $variants[$modelBox.SelectedIndex]; context = $sizes[$contextBox.SelectedIndex]
            budget = $budget; temperature = $temperature
        }
    }

    function Set-ConsoleEnabled([bool]$enabled, [bool]$allowMusicPage = $false) {
        $ui.Active = $enabled
        foreach ($key in $modeButtons.Keys) {
            $button = $modeButtons[$key]
            $selected = $key -eq $ui.Status.actual_mode -and [DateTime]::UtcNow -lt $ui.ValidUntil
            $button.Tag = if ($selected) { 'Active' } else { '' }
            $button.IsEnabled = $enabled -and !($selected -and $ui.Status.ready)
            if ($key -eq 'music' -and ($ui.Status.supported_modes -notcontains 'music' -or
                $ui.Status.actual_mode -eq 'game' -or $ui.Status.queue.queued -ne 0)) {
                $button.IsEnabled = $false
            }
        }
        foreach ($control in $boxes + @($reset, $apply)) { $control.IsEnabled = $enabled }
        $openPage.IsEnabled = !$NoBrowser -and ($enabled -or $allowMusicPage) -and $ui.Status.ready -and
            $pageNames.ContainsKey([string]$ui.Status.actual_mode)
    }

    function Set-ConsoleUnavailable($reason) {
        $ui.ValidUntil = [DateTime]::MinValue
        $hardware.Fallback = $true
        Set-ConsoleEnabled $false
        $current.Text = '状态未知'
        $badge.Text = '等待刷新'
        $badge.Foreground = $errorColor
        $badgeBg.Background = '#382431'
        $requests.Text = $running.Text = $queued.Text = '—'
        $updated.Text = ''
        $detail.Foreground = $errorColor
        $detail.Text = $detail.ToolTip = $reason
    }

    function Open-ConsolePage {
        if (!$openPage.IsEnabled -or [DateTime]::UtcNow -ge $ui.ValidUntil) { return }
        try {
            Open-ModePage $ui.Status
        } catch {
            $ui.Problem = $_.Exception.Message
            $detail.Text = $ui.Problem
            $detail.Foreground = $errorColor
        }
    }

    function Show-ConsoleStatus($data) {
        $ui.ValidUntil = [DateTime]::UtcNow.AddMilliseconds(5000)
        if (!$ui.Seeded) {
            $settings = $data.settings.PSObject.Copy()
            if ($Variant) {
                $settings.variant = if ($Variant -eq 'Original') { 'Original' } else { 'Uncensored' }
                $ui.Edited = $true
            }
            if ($ContextSize) { $settings.context = $ContextSize; $ui.Edited = $true }
            Set-ConsoleSettings $settings
            $ui.Seeded = $true
        } elseif (!$ui.Edited -and $data.state_version -ne $ui.Status.state_version) {
            # Follow changes made from another console unless this form has unsaved edits.
            Set-ConsoleSettings $data.settings
        }
        $ui.Status = $data
        $busy = $data.transition_state -eq 'running'
        $isMusic = $data.actual_mode -eq 'music'
        $musicKnown = $data.in_flight.known -eq $true -and $null -ne $data.in_flight.count -and
            $null -ne $data.music.running -and $null -ne $data.music.queued
        $musicIdle = $musicKnown -and $data.in_flight.count -eq 0 -and
            $data.music.running -eq 0 -and $data.music.queued -eq 0
        $current.Text = $modeNames[$data.actual_mode]
        $badge.Text = if ($busy) { '切换中' } elseif ($data.queue.running) { '视频生成中' }
            elseif ($data.actual_mode -eq 'image' -and $data.ready) { '图像就绪' }
            elseif ($data.actual_mode -eq 'video' -and $data.ready) { '视频就绪' }
            elseif ($isMusic -and !$musicKnown) { '队列未知' }
            elseif ($isMusic -and $data.music.running) { '创作中' }
            elseif ($isMusic -and $data.music.queued) { '音乐排队中' }
            elseif ($isMusic -and $data.ready -and $data.music_accepting) { '音乐就绪' }
            elseif ($data.accepting) { '正在接单' } elseif ($data.ready -and $data.actual_mode -in 'game','idle') { '已就绪' }
            else { '暂停接单' }
        $healthy = $data.ready -and ($data.actual_mode -ne 'inference' -or $data.accepting) -and
            (!$isMusic -or ($musicKnown -and $data.music_accepting))
        $badge.Foreground = if ($busy) { $accent } elseif ($healthy) { '#55E3B3' } else { '#F3C67F' }
        $badgeBg.Background = if ($busy) { '#1B2C43' } elseif ($healthy) { '#12332F' } else { '#352B24' }
        $requests.Text = if ($data.in_flight.known) { [string]$data.in_flight.count } else { '—' }
        $running.Text = [string]$data.queue.running
        $queued.Text = [string]$data.queue.queued
        if ($isMusic) {
            $running.Text = if ($musicKnown) { [string]$data.music.running } else { '—' }
            $queued.Text = if ($musicKnown) { [string]$data.music.queued } else { '—' }
        }
        $message = if ($ui.Problem) { $ui.Problem } else { $data.last_error }
        $target = $modeNames[$data.desired_mode]
        $detail.Text = if ($message) { "$($data.step)  ·  $message" }
            elseif ($busy -or $data.actual_mode -ne $data.desired_mode) { "目标 $target   ·   $($data.step)" }
            elseif ($data.warning) { $data.warning }
            elseif ($data.actual_mode -eq 'inference' -and $data.ready) {
                $size = $data.settings.context
                $context = if ($size % 1024) { "$size tokens" } else { '{0}K' -f ($size / 1024) }
                "Qwen4-35B-A3B   ·   $context 上下文   ·   $($data.step)"
            } else { $data.step }
        $detail.Foreground = if ($message) { $errorColor } elseif ($data.warning) { '#F8C172' } else { $muted }
        $detail.ToolTip = [Windows.Controls.TextBlock]@{
            Text = "目标 $target    $($detail.Text)`n$($data.transition_id)"
            TextWrapping = 'Wrap'; MaxWidth = 500
        }
        $updated.Text = (Get-Date -Format 'HH:mm:ss') + '  更新'
        $openLabel.Text = if ($pageNames[$data.actual_mode]) { $pageNames[$data.actual_mode] } else { '打开工作台' }
        $apply.Content = if ($data.actual_mode -eq 'inference') { '应用推理设置' } else { '应用并切到 AI' }
        $hint.Text = switch ($data.actual_mode) {
            'image' { $imagenHint }
            'music' { 'ACE Music V1 Flash · BF16 · 打开工作台创作或取消任务' }
            'game' { '游戏结束后，请手动切回 AI 推理。' }
            default { '关闭窗口后，后台服务继续运行。' }
        }
        $edited.Visibility = if ($ui.Edited) { 'Visible' } else { 'Collapsed' }
        if (!$hardware.Last.VramTotalMiB) { $hardware.Fallback = $true }
        # Do not lock users out of the workbench they need to inspect or cancel a song.
        $stable = !$busy -and $data.queue.running -eq 0 -and $data.actual_mode -ne 'unknown'
        Set-ConsoleEnabled ($stable -and (!$isMusic -or ($data.ready -and $musicIdle))) ($stable -and $isMusic)
        if ($ui.OpenAfter -and !$busy) {
            $id = $ui.OpenAfter
            $ui.OpenAfter = ''
            if ($id -eq $data.transition_id -and $data.transition_state -eq 'succeeded' -and
                $data.desired_mode -eq $data.actual_mode -and $web.IsChecked) {
                Open-ConsolePage
            }
        }
    }

    function Submit-ConsoleMode($mode) {
        if (!$ui.Active -or [DateTime]::UtcNow -ge $ui.ValidUntil) { return }
        try {
            $body = New-ModeTransition $mode $ui.Status
            if ($mode -eq 'inference') { $body.settings = Get-ConsoleSettings }
            $ui.Problem = ''
            $ui.OpenAfter = ''
            $ui.Write = Start-ModeRequest $body
            Set-ConsoleEnabled $false
            $detail.Text = "正在请求切换到$($modeNames[$mode])…"
            $detail.Foreground = $accent
        } catch {
            $ui.Problem = $_.Exception.Message
            $detail.Text = $ui.Problem
            $detail.Foreground = $errorColor
        }
    }

    # Poll the buffered HTTP tasks on the UI thread. A stale GET from before a
    # switch must never re-enable the buttons or replace its acknowledgement.
    function Update-ConsoleTick {
        try {
            if ($ui.Status -and !$ui.Write -and $ui.ValidUntil -gt [DateTime]::MinValue -and
                [DateTime]::UtcNow -ge $ui.ValidUntil) {
                Set-ConsoleUnavailable '状态已过期，正在核对本机服务。'
            }
            if ($ui.Read -and $ui.Read.Task.IsCompleted) {
                $read = $ui.Read
                $ui.Read = $null
                if ($ui.Write) {
                    try { [void](Receive-ModeResult $read) } catch {}
                } else {
                    Show-ConsoleStatus (Receive-ModeResult $read)
                    $delay = if ($ui.Status.transition_state -eq 'running') { 0.6 } else { 2 }
                    $ui.ReadAfter = [DateTime]::UtcNow.AddSeconds($delay)
                }
            }
            if ($ui.Write -and !$ui.Read -and $ui.Write.Task.IsCompleted) {
                $write = $ui.Write
                $ui.Write = $null
                try {
                    $receipt = Receive-ModeResult $write
                    if ($receipt.desired_mode -eq 'inference') { $ui.Edited = $false }
                    if ($web.IsChecked) { $ui.OpenAfter = $receipt.transition_id }
                } catch {
                    $ui.Problem = $_.Exception.Message
                }
                $ui.ReadAfter = [DateTime]::MinValue
            }
            if (!$ui.Write -and !$ui.Read -and [DateTime]::UtcNow -ge $ui.ReadAfter) {
                $ui.Read = Start-ModeRequest
            }
        } catch {
            Set-ConsoleUnavailable $_.Exception.Message
            $ui.ReadAfter = [DateTime]::UtcNow.AddSeconds(3)
        }
    }

    function Set-ConsoleEdited {
        if (!$ui.Syncing) {
            $ui.Edited = $true
            $edited.Visibility = 'Visible'
        }
    }

    try {
        $variants = @('Original', 'Uncensored')
        $sizes = [Collections.ArrayList]@(4096, 8192, 16384, 32768, 65536, 131072)
        $budgets = [Collections.ArrayList]@(0, 512, 768, 2048, -1)
        $temperatures = [Collections.ArrayList]@(0.0, 0.3, 0.5, 0.7, 0.8, 1.0, 1.2)
        @('Qwen4-35B-A3B · 原版', 'Qwen4-35B-A3B · Uncensored') | ForEach-Object { [void]$modelBox.Items.Add($_) }
        $sizes | ForEach-Object { [void]$contextBox.Items.Add(('{0}K' -f ($_ / 1024))) }
        @('关闭思考', '512 token', '768 token', '2048 token', '不限') | ForEach-Object { [void]$budgetBox.Items.Add($_) }
        @('自动（思考 1.0 / 关闭 0.7）', '0.0 · 确定性采样', '0.3', '0.5', '0.7', '0.8', '1.0', '1.2') |
            ForEach-Object { [void]$tempBox.Items.Add($_) }
        $web.IsChecked = $web.IsEnabled = !$NoBrowser
        $image.ToolTip = $imagenHint
        $commandLabel = $form.FindName('CommandLabel')
        $commandMenu = $form.FindName('CommandMenu')
        $form.FindName('Commands').Add_Click({ $commandMenu.IsOpen = $true })
        $entry = (Join-Path (Split-Path $PSScriptRoot) 'ai-mode.ps1').Replace("'", "''")
        foreach ($item in 'CopyStatus','CopyLlm','CopyImage','CopyVideo','CopyMusic','CopyIdle') {
            $button = $form.FindName($item)
            $button.ToolTip = "& '$entry' $($button.Tag)"
            $button.Add_Click({
                $commandMenu.IsOpen = $false
                try {
                    Copy-ConsoleCommand $this.ToolTip
                    $commandLabel.Text = '已复制'
                } catch {
                    $commandLabel.Text = '复制失败'
                }
                $ui.CopiedUntil = [DateTime]::UtcNow.AddSeconds(2)
                [void]$form.FindName('Commands').Focus()
            })
        }
        $refresh.Add_Click({ $ui.Problem = ''; $ui.ReadAfter = [DateTime]::MinValue })
        foreach ($box in $boxes) { $box.Add_SelectionChanged({ Set-ConsoleEdited }) }
        $reset.Add_Click({
            Set-ConsoleSettings @{ variant = 'Original'; context = 131072; budget = -1; temperature = 1.0 }
            Set-ConsoleEdited
        })
        $apply.Add_Click({ Submit-ConsoleMode 'inference' })
        $ai.Add_Click({ Submit-ConsoleMode 'inference' })
        $image.Add_Click({ Submit-ConsoleMode 'image' })
        $video.Add_Click({ Submit-ConsoleMode 'video' })
        $music.Add_Click({ Submit-ConsoleMode 'music' })
        $game.Add_Click({ Submit-ConsoleMode 'game' })
        $stop.Add_Click({ Submit-ConsoleMode 'idle' })
        $openPage.Add_Click({ Open-ConsolePage })
        $form.FindName('CloseWindow').Add_Click({ $form.Close() })
        $form.FindName('Minimize').Add_Click({ $form.WindowState = 'Minimized' })
        $form.FindName('Maximize').Add_Click({
            $form.WindowState = if ($form.WindowState -eq 'Maximized') { 'Normal' } else { 'Maximized' }
        })
        $form.Add_StateChanged({
            $max = $form.WindowState -eq 'Maximized'
            $form.FindName('Root').Margin = if ($max) { '8' } else { '0' }
            $form.FindName('MaxIcon').Data = if ($max) { 'M1,4 H9 V12 H1 Z M4,4 V1 H12 V9 H9' } else { 'M1,1 H11 V11 H1 Z' }
        })
        $gpu.SwapMetric.Add_Click({
            Set-GpuMetric $gpu (!$gpu.ShowTemperature)
            $hardware.Resize = $true
            Update-ConsoleHardware
        })
        $gpu.Chart.Add_SizeChanged({ $hardware.Resize = $true })
        $cpu.Chart.Add_SizeChanged({ $hardware.Resize = $true })
        Set-ConsoleEnabled $false
        try {
            $monitor = New-ConsoleMonitor
            $monitor.Start()
        } catch {
            $sampling.Text = '硬件监控暂不可用'
        }
        $timer.Interval = [TimeSpan]::FromMilliseconds(150)
        $timer.Add_Tick({
            if ($ui.CopiedUntil -and [DateTime]::UtcNow -ge $ui.CopiedUntil) {
                $ui.CopiedUntil = $null
                $commandLabel.Text = '复制指令'
            }
            Update-ConsoleTick
            try { Update-ConsoleHardware } catch { $sampling.Text = '硬件数据暂不可用' }
        })
        $timer.Start()
        Show-ConsoleWindow $form
    } finally {
        $timer.Stop()
        if ($monitor) { $monitor.Dispose() }
    }
}
