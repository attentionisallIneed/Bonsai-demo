param([switch]$SelfTest)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationFramework,System.Net.Http
. "$PSScriptRoot\mode_monitor.ps1"
$work=[IO.Path]::GetFullPath("$PSScriptRoot\..\..\.cache\qwen4-3060")
$form=[Windows.Markup.XamlReader]::Parse([IO.File]::ReadAllText("$PSScriptRoot\StudyConsole.xaml"))
$form.Add_SourceInitialized({[Windows.PresentationSource]::FromVisual($form).CompositionTarget.RenderMode='SoftwareOnly'})
$form.Height=[Math]::Min($form.Height,[Windows.SystemParameters]::WorkArea.Height)
foreach($name in 'Badge','Detail','Tunnel','Study','Living','Route','Hint','Sampling','Updated','Copy','Llm','ImageMode','Idle','LlmStatus','H3Status','Queue','Current','ConfigTitle','Profile','Params','Results','OpenPage','OpenImage'){
    Set-Variable -Name $name -Value $form.FindName($name)
}
$scripts = Get-Item -LiteralPath (Split-Path -Parent $PSScriptRoot)
$physical = if ($scripts.LinkType -eq 'Junction') { [string]($scripts.Target | Select-Object -First 1) } else { $scripts.FullName }
$imagen = [IO.Path]::GetFullPath("$physical\..\..\imagen")
$python = "$imagen\.runtime\venv\Scripts\python.exe"
$muted = '#9AAAC3'
$cfg=Get-Content "$work\profile.json" -Raw | ConvertFrom-Json
$profileText='上下文 {0:N0} tokens    ·    {1} 个槽位    ·    KV {2}    ·    提示缓存 {3:N0} MiB    ·    {4} 个检查点' -f $cfg.context,$cfg.parallel,$cfg.kv_type.ToUpper(),$cfg.cache_ram_mib,$cfg.ctx_checkpoints
$paramsBase="CUDA    ·    Flash Attention    ·    Batch 128 / 64    ·    显存预留目标 $($cfg.reserve_mib) MiB"
$ui=@{ValidUntil=[datetime]::MinValue;Next=[datetime]::MinValue;Local=[datetime]::MinValue;Started=Get-Date}
$timer=New-Object Windows.Threading.DispatcherTimer
$http=[Net.Http.HttpClient]::new()
$http.Timeout=[timespan]::FromSeconds(5)
$green='#48DCC1'
$amber='#FFC07A'
$gateway='https://llm.fate-gpt.com'
function Update-Gateway {
    if($ui.Pending -and $ui.Pending.IsCompleted){
        try {
            $data=$ui.Pending.GetAwaiter().GetResult() | ConvertFrom-Json
            foreach($pair in @(@($Study,'qwen4-3060'),@($Living,'qwen4-5070ti'))){
                $node=$data.nodes | Where-Object id -eq $pair[1]
                if($null -eq $node.online){throw 'missing node'}
                $pair[0].Text=if($node.online){'在线'}else{'离线'}
                $pair[0].Foreground=if($node.online){$green}else{$amber}
            }
            $Route.Text=switch($data.preferred){'qwen4-3060'{'书房 3060'} 'qwen4-5070ti'{'客厅 5070 Ti'} default{'暂无'}}
            $Updated.Text='网关更新  '+(Get-Date -Format HH:mm:ss)
        } catch {
            foreach($label in $Study,$Living,$Route){$label.Text='未知';$label.Foreground=$amber}
            $Updated.Text='网关查询失败'
        }
        $ui.Pending=$null
    }
    if(!$ui.Pending -and (Get-Date) -ge $ui.Next){
        $ui.Pending=$http.GetStringAsync("$gateway/gateway/status")
        $ui.Next=(Get-Date).AddSeconds(10)
    }
}
function Start-ModeWorker([string]$Verb) {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $python
    $info.WorkingDirectory = $PSScriptRoot
    $info.Arguments = '-u -X utf8 -B "' + "$PSScriptRoot\study_mode.py" + '" ' + $Verb
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $proc = [Diagnostics.Process]::Start($info)
    return @{ Process=$proc; Line=$proc.StandardOutput.ReadLineAsync(); Verb=$Verb }
}

function Show-LocalState($state) {
    $mode = $state.mode
    $ll = $state.llm
    $img = $state.image
    $ui.State = $state
    $blocked = $ui.Action -or $ll.busy -or $img.active -or $img.batches
    $stable = $state.ok -and $mode -in 'llm','image','idle'
    $recover = $state.ok -and $mode -eq 'unknown' -and !$ll.listening -and $img.state -eq 'stopped'
    $Llm.IsEnabled = !$blocked -and (($stable -and $mode -ne 'llm') -or $recover)
    $ImageMode.IsEnabled = !$blocked -and $stable -and $mode -ne 'image'
    $Idle.IsEnabled = !$blocked -and $stable -and $mode -ne 'idle'
    $Llm.Tag = if ($mode -eq 'llm') {'Active'} else {''}
    $ImageMode.Tag = if ($mode -eq 'image') {'Active'} else {''}
    $Idle.Tag = if ($mode -eq 'idle') {'Active'} else {''}
    $OpenPage.Background = if ($mode -eq 'llm') {'#2866D9'} else {'#171F2F'}
    $OpenImage.Background = if ($mode -eq 'image') {'#2866D9'} else {'#171F2F'}
    $LlmStatus.Text = switch ($ll.state) {
        'ready' {if ($ll.busy) {'推理中'} else {'已就绪'}}
        'paused' {'已暂停'}
        'loading' {'加载中'}
        'pausing' {'暂停中'}
        default {'未知'}
    }
    $H3Status.Text = switch ($img.state) {
        'running' {if ($img.active) {'处理中'} else {'已就绪'}}
        'starting' {'启动中'}
        'stopped' {'未运行'}
        default {'未知'}
    }
    $Queue.Text = if ($img.state -in 'running','stopped') {"$($img.running)  /  $($img.pending)"} else {'—'}
    $Tunnel.Text = if ($ll.frp) {'FRP 运行中'} elseif ($ll.state -in 'ready','paused') {'未运行'} else {'—'}
    $Tunnel.Foreground = if ($ll.frp) {$green} else {$muted}
    $Badge.Foreground = if ($stable -and !$blocked) {$green} else {$amber}
    $Current.Text = '书房服务'
    $Badge.Text = '待核实'
    $Detail.Text = if ($state.message) {$state.message} else {'状态过期或端口被占用，请检查书房任务和日志。'}
    switch ($mode) {
        'llm' {
            $Current.Text = 'Qwen4-35B-A3B'
            $Badge.Text = if ($ll.busy) {'推理中 · 1 / 1'} else {'就绪 · 空闲'}
            $Detail.Text = "qwen4-3060    ·    llama.cpp    ·    PID $($ll.pid)    ·    127.0.0.1:18081"
        }
        'image' {
            $Current.Text = 'MiniMax H3'
            $Badge.Text = if ($img.active) {'正在处理'} else {'服务就绪'}
            $Detail.Text = "Imagen    ·    ComfyUI    ·    127.0.0.1:8189    ·    活动批次 $($img.batches)"
        }
        'idle' {
            $Current.Text = '书房待机'
            $Badge.Text = '模型已停止'
            $Detail.Text = '控制中心保持运行。需要恢复公网推理时，点击 LLM 推理。'
        }
        'loading' { $Badge.Text = '加载或重试中'; $Detail.Text = '等待 Qwen4 图文自检和 FRP 就绪。' }
        'pausing' { $Badge.Text = '暂停中'; $Detail.Text = '等待后台确认推理已退出。' }
        'starting' { $Badge.Text = 'H3 启动中'; $Detail.Text = '等待本地 ComfyUI 就绪并读取队列。' }
        'conflict' { $Badge.Text = '状态冲突'; $Detail.Text = 'H3 已检测到，但无法确认 LLM 已暂停。请检查日志。' }
    }
    if ($mode -eq 'image' -or $mode -eq 'starting') {
        $ConfigTitle.Text = '生图配置   ·   MiniMax H3 Image'
        $Profile.Text = 'W4A8    ·    ComfyUI    ·    本地生图    ·    工作台 127.0.0.1:3000'
        $Params.Text = '打开 Imagen，选择「本地 H3」。生图和取图完成后，可切回 LLM 恢复书房推理。'
    } else {
        $ConfigTitle.Text = '推理配置   ·   ExpertsFirst IQ2 Mixed'
        $Profile.Text = $profileText
        $vision = if ($ll.state -eq 'ready') {$ll.vision} else {$cfg.vision}
        $label = switch ($vision) { 'cpu' {'视觉 CPU'} 'gpu' {'视觉 GPU'} default {'仅文本'} }
        $Params.Text = "$paramsBase    ·    $label"
    }
    if ($ui.Action) {
        $Current.Text = switch ($ui.Action.Verb) { 'image' {'切到 H3 生图'} 'llm' {'恢复 LLM 推理'} 'idle' {'停止并待机'} default {'检查服务'} }
        $Detail.Text = $ui.Progress
        $Badge.Text = '切换中'
    }
    $Detail.ToolTip = $Detail.Text
}

function Update-Worker {
    $now = Get-Date
    if (!$ui.Watch -and $now -ge $ui.Local) {
        $ui.Local = $now.AddSeconds(6)
        try { $ui.Watch = Start-ModeWorker 'watch' }
        catch { Show-LocalState @{mode='unknown'; message='找不到 Imagen 的 Python 环境，请检查安装。'} }
    }
    foreach ($name in 'Watch','Action') {
        $w = $ui[$name]
        while ($w -and $w.Line.IsCompleted) {
            $line = $w.Line.GetAwaiter().GetResult()
            if ($null -eq $line) {
                $w.Process.Dispose()
                $ui[$name] = $null
                if ($name -eq 'Watch') {
                    $ui.Local = $now.AddSeconds(5)
                    Show-LocalState @{mode='unknown'; message='状态读取中断，正在尝试重新连接…'}
                } else {
                    $Hint.Text = if ($w.Result) {$w.Result.message} else {'操作中断，请检查切换日志。'}
                    $Hint.Foreground = if ($w.Result.ok) {$green} else {$amber}
                    $ui.Next = [datetime]::MinValue
                    Show-LocalState @{mode='refresh'; message='正在核对本机状态…'}
                    if (!$SelfTest -and $w.Result.ok -and $form.FindName('OpenAfter').IsChecked) {
                        if ($w.Verb -eq 'image') { Open-ImagenPage }
                        if ($w.Verb -eq 'llm') { Start-Process "$gateway/" }
                    }
                }
                break
            }
            $w.Line = $w.Process.StandardOutput.ReadLineAsync()
            $data = $line | ConvertFrom-Json
            if ($name -eq 'Watch') {
                $ui.LastSample = $now
                if ($data.ok -and [Math]::Abs([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $data.at) -gt 8) {
                    Show-LocalState @{mode='unknown'; message='状态已过期，等待新数据…'}
                } else { Show-LocalState $data }
            } elseif ($data.progress) {
                $ui.Progress = $data.progress
                $Detail.Text = $data.progress
                $Detail.ToolTip = $data.progress
            } else { $w.Result = $data }
        }
    }
    if ($ui.Action) {
        $Badge.Text = '已用 {0:N0} 秒' -f [Math]::Floor(($now - $ui.TransitionStarted).TotalSeconds)
    }
    if ($ui.LastSample -and ($now - $ui.LastSample).TotalSeconds -gt 9) {
        Show-LocalState @{mode='unknown'; message='状态刷新超时，请检查运行日志。'}
        $ui.LastSample = $null
    }
}

function Request-Mode([string]$Target) {
    if ($SelfTest -or $ui.Action -or !$ui.State.ok) {return}
    $source = $ui.State.mode
    $title = switch ($Target) { 'llm' {'恢复 LLM 推理'} 'image' {'切到 H3 生图'} 'idle' {'停止并待机'} }
    $question = switch ($source) {
        'llm' {
            $impact = if ($Living.Text -eq '在线') {'自动路由可优先使用客厅。'} else {'客厅未确认在线，切换期间公网推理可能不可用。'}
            "将暂停书房推理和 FRP。$impact 重启后仍会暂停，需手动切回 LLM。"
        }
        'image' {'将关闭书房 H3 服务并释放显存，已生成的图片会保留。'}
        default {''}
    }
    if ($question -and [Windows.MessageBox]::Show($form,"$question 是否继续？",$title,'YesNo','Warning','No') -ne 'Yes') {return}
    if ($source -ne $ui.State.mode -or $ui.Action -or $ui.State.llm.busy -or $ui.State.image.active) {
        $Hint.Text = '状态已变化，请重新选择。'
        return
    }
    try {
        $ui.Action = Start-ModeWorker $Target
        $ui.TransitionStarted = Get-Date
        $ui.Progress = "正在$title…"
        $Hint.Text = '正在切换本机服务，请等待就绪。'
        $Hint.Foreground = $amber
        Show-LocalState $ui.State
    } catch { $Hint.Text = '无法调用本机控制脚本，请检查 Imagen 环境。' }
}

function Open-StudyLog($path) {
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        Start-Process notepad.exe -ArgumentList ('"'+$path+'"')
    } else { $Hint.Text = '暂时没有这项日志。' }
}
$Llm.Add_Click({Request-Mode 'llm'})
$ImageMode.Add_Click({Request-Mode 'image'})
$Idle.Add_Click({Request-Mode 'idle'})
$form.FindName('Logs').Add_Click({Open-StudyLog "$work\resident\service.log"})
$form.FindName('ImageLogs').Add_Click({Open-StudyLog "$imagen\.runtime\logs\comfy.log"})
$form.FindName('ModeLogs').Add_Click({Open-StudyLog "$work\resident\modes.log"})
$form.FindName('OpenPage').Add_Click({Start-Process "$gateway/"})
$Results.Add_Click({
    $outputDir = "$imagen\.runtime\output\imagen"
    if (Test-Path -LiteralPath $outputDir) {Start-Process explorer.exe -ArgumentList ('"'+$outputDir+'"')}
    else { $Hint.Text = '未找到生图目录，请先在 Imagen 生成图片。' }
})
function Open-ImagenPage {
    try {
        Start-Process "$imagen\.runtime\venv\Scripts\pythonw.exe" -WindowStyle Hidden -WorkingDirectory $imagen -ArgumentList ('"'+$imagen+'\scripts\open_imagen.py"')
        $Hint.Foreground = $muted
        $Hint.Text = '正在打开 Imagen 工作台，首次启动可能需要一些时间。'
    } catch { $Hint.Text = '无法打开 Imagen，请检查本机安装。' }
}
$OpenImage.Add_Click({Open-ImagenPage})
$Copy.Add_Click({try{[Windows.Clipboard]::SetText("$gateway/v1");$Hint.Text="已复制 $gateway/v1"}catch{$Hint.Text='剪贴板忙，请重试。'}})
$form.FindName('Refresh').Add_Click({$ui.Next=$ui.Local=[datetime]::MinValue
    if ($ui.Watch) {$ui.Watch.Process.StandardOutput.Close(); $ui.Watch.Process.Dispose(); $ui.Watch=$null}
    Show-LocalState @{mode='refresh'; message='正在刷新本机状态…'}})
$form.FindName('Minimize').Add_Click({$form.WindowState='Minimized'})
$form.FindName('Maximize').Add_Click({$form.WindowState=if($form.WindowState -eq 'Maximized'){'Normal'}else{'Maximized'}})
$form.FindName('CloseWindow').Add_Click({$form.Close()})
# Hardware cards from Bonsai-demo 9bbb502.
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
        $gpu.SwapMetric.Add_Click({
            Set-GpuMetric $gpu (!$gpu.ShowTemperature)
            $hardware.Resize = $true
            Update-ConsoleHardware
        })
        $gpu.Chart.Add_SizeChanged({ $hardware.Resize = $true })
        $cpu.Chart.Add_SizeChanged({ $hardware.Resize = $true })
        try {
            if (!('ModeConsole.HardwareMonitor' -as [type])) {
                Add-Type -Path (Join-Path $PSScriptRoot 'ModeHardware.cs')
            }
            $monitor = [ModeConsole.HardwareMonitor]::new()
            $monitor.Start()
        } catch {
            $sampling.Text = '硬件监控暂不可用'
        }
$timer.Interval=[TimeSpan]::FromMilliseconds(250)
$timer.Add_Tick({
    try{
        Update-Worker
        Update-Gateway
        Update-ConsoleHardware
    }catch{$Hint.Text='刷新失败，请重新打开控制台。';$ui.Error=$_.Exception.Message}
    if($SelfTest -and (Get-Date) -gt $ui.Started.AddSeconds(6)){
        $form.UpdateLayout()
        $bmp=[Windows.Media.Imaging.RenderTargetBitmap]::new([int]$form.ActualWidth,[int]$form.ActualHeight,96,96,[Windows.Media.PixelFormats]::Pbgra32)
        $bmp.Render($form)
        $encoder=[Windows.Media.Imaging.PngBitmapEncoder]::new()
        $encoder.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($bmp))
        $out=[IO.File]::Create("$work\study-mode-preview.png")
        $encoder.Save($out)
        $out.Dispose()
        $form.Close()
    }
})
try{
    if($SelfTest){$form.ShowInTaskbar=$false;$form.ShowActivated=$false;$form.WindowStartupLocation='Manual';$form.Left=-5000}
    $timer.Start()
    [void]$form.ShowDialog()
}finally{
    $timer.Stop()
    if($monitor){$monitor.Dispose()}
    foreach ($worker in $ui.Watch,$ui.Action) {
        if ($worker) {$worker.Process.StandardOutput.Close();$worker.Process.Dispose()}
    }
    $http.Dispose()
}
if($SelfTest){
    $ui.Error; $Current.Text; $Badge.Text; $Study.Text; $Sampling.Text; $history.Count; $ui.State.mode; $imagen
    if($ui.Error -or !$history.Count -or !$ui.State.ok){exit 1}
}


