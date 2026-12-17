[CmdletBinding()]
param(
    [ValidateSet('Qwen4', 'Stop')][string]$Action,
    [ValidateSet('Original', 'Uncensored')][string]$Variant,
    [ValidateRange(4096, 131072)][int]$ContextSize,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$interactive = !$Action
if ($interactive) { $host.UI.RawUI.WindowTitle = '本地模型启动台' }

$defaults = @{ Context = 131072; Budget = -1; Temperature = 1.0; Sizes = @(4096,8192,16384,32768,65536,131072) }
$packs = [ordered]@{ Original = 'Qwen4-35B-A3B-NVFP4.basalt'; Uncensored = 'Qwen4-35B-A3B-Uncensored-NVFP4.basalt' }
$selectionFile = Join-Path $root '.cache\desktop-launcher\qwen4-model.txt'
if (!$Variant) {
    $saved = if (Test-Path -LiteralPath $selectionFile) { [IO.File]::ReadAllText($selectionFile).Trim() }
    $Variant = if ($saved -eq $packs.Uncensored) { 'Uncensored' } else { 'Original' }
}

function Select-LaunchSettings {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    [Windows.Forms.Application]::EnableVisualStyles()
    $form = New-Object Windows.Forms.Form
    try {
        $form.Text = '本地模型启动台'
        $form.Font = New-Object Drawing.Font('Microsoft YaHei UI', 10)
        $form.AutoScaleMode = 'Dpi'
        $form.StartPosition = 'CenterScreen'
        $form.FormBorderStyle = 'FixedDialog'
        $form.MaximizeBox = $false
        $form.MinimizeBox = $false
        $form.ClientSize = New-Object Drawing.Size(455, 340)

        function Add-Field($label, $control, $y) {
            $caption = New-Object Windows.Forms.Label
            $caption.Text = $label
            $caption.SetBounds(20, ($y + 3), 125, 28)
            $control.AccessibleName = $label
            $control.SetBounds(152, $y, 279, 28)
            $form.Controls.Add($caption)
            $form.Controls.Add($control)
        }

        $model = New-Object Windows.Forms.ComboBox
        $model.DropDownStyle = 'DropDownList'
        $model.Items.AddRange(@('Qwen4-35B-A3B · 原版', 'Qwen4-35B-A3B · Uncensored'))
        Add-Field '模型' $model 20
        $context = New-Object Windows.Forms.ComboBox
        $context.DropDownStyle = 'DropDownList'
        Add-Field '上下文长度' $context 65
        $budget = New-Object Windows.Forms.ComboBox
        $budget.DropDownStyle = 'DropDownList'
        $budgets = @(0,512,768,2048,-1)
        $budget.Items.AddRange(@('关闭思考', '512 token', '768 token', '2048 token', '不限'))
        Add-Field '思考预算' $budget 110
        $temp = New-Object Windows.Forms.ComboBox
        $temp.DropDownStyle = 'DropDownList'
        $temperatures = @(0.0,0.3,0.5,0.8,1.0,1.2)
        $temperatureLabels = @('0.0 · 确定性采样', '0.3', '0.5', '0.8', '1.0', '1.2 · 更多变化')
        Add-Field '采样温度' $temp 155
        $web = New-Object Windows.Forms.CheckBox
        $web.Text = '服务就绪后打开网页'
        $web.SetBounds(152, 197, 265, 30)
        $form.Controls.Add($web)

        $note = New-Object Windows.Forms.Label
        $note.Text = '修改推理配置会重启服务，当前生成将中断。'
        $note.SetBounds(20, 241, 415, 28)
        $form.Controls.Add($note)
        $reset = New-Object Windows.Forms.Button
        $reset.Text = '恢复默认值'
        $reset.SetBounds(20, 285, 132, 36)
        $form.Controls.Add($reset)
        $start = New-Object Windows.Forms.Button
        $start.Text = '启动 / 应用配置'
        $start.SetBounds(261, 285, 170, 36)
        $start.DialogResult = 'OK'
        $form.Controls.Add($start)
        $form.AcceptButton = $start

        $resetFields = {
            $preset = $defaults
            $model.SelectedIndex = 0
            $context.Items.Clear()
            foreach ($size in $preset.Sizes) { [void]$context.Items.Add(('{0}K' -f ($size / 1024))) }
            $context.SelectedIndex = [array]::IndexOf($preset.Sizes, $preset.Context)
            $budget.SelectedIndex = [array]::IndexOf($budgets, $preset.Budget)
            $temp.Items.Clear()
            $temp.Items.AddRange(@('官方推荐（思考 1.0 / 关闭 0.7）') + $temperatureLabels)
            $temp.SelectedIndex = 0
            $web.Checked = $true
        }
        $reset.Add_Click($resetFields)
        & $resetFields
        $model.SelectedIndex = if ($Variant -eq 'Uncensored') { 1 } else { 0 }
        if ($form.ShowDialog() -eq 'OK') {
            $selectedBudget = $budgets[$budget.SelectedIndex]
            $selectedTemperature = if ($temp.SelectedIndex -gt 0) {
                $temperatures[$temp.SelectedIndex - 1]
            } elseif ($selectedBudget -eq 0) {
                0.7
            } else {
                $defaults.Temperature
            }
            return @{
                Variant = @('Original', 'Uncensored')[$model.SelectedIndex]
                Context = $defaults.Sizes[$context.SelectedIndex]
                Budget = $selectedBudget
                Temperature = $selectedTemperature
                OpenBrowser = $web.Checked
            }
        }
    } finally {
        $form.Dispose()
    }
}

function Get-PortConnection([int]$Port) {
    Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalAddress -in @('127.0.0.1', '0.0.0.0', '::') } | Select-Object -First 1
}

function Get-PortListener([int]$Port) {
    $tcp = Get-PortConnection $Port
    if (!$tcp) { return }

    # Windows can report the listening socket before its process details are available.
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId = $($tcp.OwningProcess)" -ErrorAction SilentlyContinue
    if (!$owner.Name -or !$owner.ExecutablePath -or !$owner.CommandLine) { $owner = $null }
    [pscustomobject]@{ Owner = $owner }
}

function Wait-PortReleased([int]$Port) {
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    while (Get-PortConnection $Port) {
        if ([DateTime]::UtcNow -ge $deadline) { throw "端口 $Port 在停止服务后未释放。" }
        Start-Sleep -Milliseconds 250
    }
}

function Test-ComfyQueueIdle {
    $queue = Invoke-RestMethod 'http://127.0.0.1:8192/queue' -TimeoutSec 5 -ErrorAction Stop
    return ($queue.queue_running -is [array] -and $queue.queue_running.Count -eq 0 -and
            $queue.queue_pending -is [array] -and $queue.queue_pending.Count -eq 0)
}

function Stop-IdleComfyUI {
    $process = $null
    try {
        $listener = Get-PortListener 8192
        if (!$listener) { return }
        $server = $listener.Owner
        if (!$server -or $server.Name -ne 'python.exe' -or
            $server.CommandLine -notmatch '(?:^|[\s"\\/])ComfyUI[\\/]main\.py(?=["\s]|$)') {
            Write-Warning '无法确认 8192 端口属于 ComfyUI，跳过清理。'
            return
        }
        # Keep a handle to the original listener even if the PID is later reused.
        $process = Get-Process -Id $server.ProcessId -ErrorAction Stop
        $null = $process.Handle
        # CIM timestamps have microsecond precision.
        if ([Math]::Abs(($process.StartTime - $server.CreationDate).Ticks) -ge 10) {
            throw '监听进程已更换。'
        }
        if (!(Test-ComfyQueueIdle)) {
            Write-Host 'ComfyUI 有任务或队列状态不明，保留运行。'
            return
        }
        Write-Host 'ComfyUI 空闲，正在释放模型缓存…'
        $null = Invoke-RestMethod 'http://127.0.0.1:8192/free' -Method Post -TimeoutSec 5 -ErrorAction Stop -ContentType 'application/json' -Body '{"unload_models":true,"free_memory":true}'
        # /free schedules cleanup on the worker. Check for new jobs just before exit.
        if ($process.WaitForExit(2000)) { return }
        if ((Get-PortConnection 8192).OwningProcess -ne $process.Id -or !(Test-ComfyQueueIdle)) {
            Write-Warning 'ComfyUI 进程或队列状态发生变化，跳过关闭。'
            return
        }
        if (!$process.HasExited) { $process.Kill() }
        if (!$process.WaitForExit(10000)) { throw '等待 ComfyUI 退出超时。' }
        Write-Host '已关闭空闲的 ComfyUI。'
    } catch {
        Write-Warning "ComfyUI 清理未完成，继续启动 Basalt。$($_.Exception.Message)"
    } finally {
        if ($process) { $process.Dispose() }
    }
}

function Get-BasaltOwner {
    $listener = Get-PortListener 8082
    if (!$listener) { return }
    $owner = $listener.Owner
    if (!$owner -or $owner.Name -ne 'python.exe' -or
        $owner.CommandLine -notmatch [regex]::Escape((Join-Path $root 'run_qwen4_basalt.py'))) {
        throw '8082 端口被其他服务占用。'
    }
    return $owner
}

function Test-BasaltSettings($owner) {
    try {
        $models = Invoke-RestMethod "$baseUrl/v1/models" -Headers $headers -TimeoutSec 5
        $details = Invoke-RestMethod "$baseUrl/props" -Headers $headers -TimeoutSec 5
        $props = $details.default_generation_settings
    } catch {
        if ([int]$_.Exception.Response.StatusCode -eq 401) { return $false }
        throw
    }
    if (!($models.data | Where-Object { $_.id -eq 'qwen4-35b-a3b' -and $_.owned_by -eq 'basalt' })) {
        throw '8082 未返回预期的 Basalt 模型。'
    }
    if ($key) {
        try {
            $null = Invoke-RestMethod "$baseUrl/v1/models" -TimeoutSec 3
            return $false
        } catch {
            if ([int]$_.Exception.Response.StatusCode -ne 401) { throw }
        }
    }
    $budget = -1
    if ($owner.CommandLine -match '--reasoning-effort\s+none\b') { $budget = 0 }
    elseif ($owner.CommandLine -match '--reasoning-budget-tokens\s+(\d+)') { $budget = [int]$Matches[1] }
    return ($details.model_path -eq $modelPath -and $props.n_ctx -eq $settings.Context -and $budget -eq $settings.Budget -and
        [math]::Abs($props.params.temperature - $settings.Temperature) -lt 0.0001)
}

function Wait-Basalt($worker) {
    $deadline = [DateTime]::UtcNow.AddSeconds(180)
    do {
        if ($worker -and $worker.HasExited) {
            $log = Join-Path $logDir 'Basalt.out.log'
            $oom = Get-Content -LiteralPath $log -Tail 20 -ErrorAction SilentlyContinue |
                Select-String 'RAM ran out loading \((\d+) MiB free\)' | Select-Object -Last 1
            if ($oom) {
                throw "Basalt 加载失败，系统可用内存仅剩 $($oom.Matches[0].Groups[1].Value) MiB。请释放内存后重试（例如卸载空闲的 ComfyUI 模型）。日志见 $log"
            }
            throw "Basalt 已退出。请查看 $logDir。"
        }
        $health = $null
        try { $health = Invoke-RestMethod "$baseUrl/health" -Headers $headers -TimeoutSec 3 } catch {}
        if ($health.service -eq 'basalt' -and $health.loaded) { return }
        Start-Sleep -Milliseconds 500
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Basalt 未完成加载，请查看 $logDir。"
}

if ($interactive) {
    $settings = Select-LaunchSettings
    if (!$settings) { return }
    $Action = 'Qwen4'
} elseif ($Action -ne 'Stop') {
    $settings = $defaults.Clone()
    $settings.Variant = $Variant
    if ($PSBoundParameters.ContainsKey('ContextSize')) { $settings.Context = $ContextSize }
    $settings.OpenBrowser = $true
}

$mutex = New-Object Threading.Mutex($false, 'Local\BonsaiQwen4DesktopLauncher')
$locked = $false
try {
    try { $locked = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked = $true }
    if (!$locked) {
        Write-Host '正在等待上一次启动或关闭操作完成……'
        try { $locked = $mutex.WaitOne(180000) } catch [Threading.AbandonedMutexException] { $locked = $true }
        if (!$locked) { throw '上一次操作仍在进行，请稍后重试。' }
    }
    $baseUrl = 'http://127.0.0.1:8082'
    $chatUrl = 'http://127.0.0.1:8081'
    $logDir = Join-Path $root '.cache\desktop-launcher'
    $webExe = Join-Path $root 'bin\qwen4-chat\caddy.exe'
    $webConfig = Join-Path $root 'scripts\qwen4-chat.Caddyfile'
    $basalt = Join-Path $root 'run_qwen4_basalt.py'
    $python = Join-Path $root '.venv-basalt\Scripts\python.exe'
    $legacy = Join-Path $root 'bin\qwen4-cuda\llama-server.exe'
    $front = Get-PortListener 8081
    if ($Action -eq 'Stop') {
        if ($front.Owner -and $front.Owner.ExecutablePath -eq $webExe) { Stop-Process -Id $front.Owner.ProcessId }
        if (Get-BasaltOwner) {
            & $python $basalt --stop
            if ($LASTEXITCODE -ne 0) { throw 'Basalt 关闭失败。' }
        }
        & (Join-Path $root 'stop_server.ps1')
        Write-Host '本地模型服务已关闭。' -ForegroundColor Green
        return
    }

    $filename = $packs[$settings.Variant]
    $modelPath = Join-Path (Join-Path $root 'models\qwen4-basalt') $filename
    if (!(Test-Path -LiteralPath $modelPath -PathType Leaf)) { throw "找不到所选模型 $modelPath" }
    $configPath = Join-Path $root '.bonsai-server.local.json'
    $config = if (Test-Path $configPath) { Get-Content $configPath -Raw | ConvertFrom-Json }
    $key = if ($env:BONSAI_API_KEY) { $env:BONSAI_API_KEY } else { $config.ApiKey }
    if ($config.EnableTunnel -and !$key) { throw '请先配置公网 API 密钥。' }
    $headers = @{}
    if ($key) { $headers.Authorization = "Bearer $key" }
    $owner = Get-BasaltOwner
    if ($front -and $front.Owner.ExecutablePath -ne $webExe) {
        if (!$front.Owner -or $front.Owner.ExecutablePath -ne $legacy) { throw '8081 端口被其他服务占用。' }
        $slots = Invoke-RestMethod "$chatUrl/slots" -Headers $headers -TimeoutSec 5
        if ($slots | Where-Object is_processing) { throw 'llama.cpp 正在生成，请在本轮回答结束后切换。' }
        & (Join-Path $root 'run_qwen4.ps1') -Stop
        Wait-PortReleased 8081
        $front = $null
    }
    [void][IO.Directory]::CreateDirectory($logDir)
    if ($owner) {
        Wait-Basalt $null
        if (!(Test-BasaltSettings $owner)) {
            & $python $basalt --stop
            if ($LASTEXITCODE -ne 0) { throw 'Basalt 关闭失败。' }
            Wait-PortReleased 8082
            $owner = $null
        }
    }
    if (!$owner) {
        Stop-IdleComfyUI
        $tempArg = ([decimal]$settings.Temperature).ToString([Globalization.CultureInfo]::InvariantCulture)
        $argv = @('-u', ('"' + $basalt + '"'), '--model', ('"' + $modelPath + '"'), '--max-context', $settings.Context, '--temperature', $tempArg)
        if ($settings.Budget -eq 0) { $argv += @('--reasoning-effort', 'none') }
        elseif ($settings.Budget -gt 0) { $argv += @('--reasoning-budget-tokens', $settings.Budget) }
        $worker = Start-Process $python -ArgumentList $argv -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logDir 'Basalt.out.log') -RedirectStandardError (Join-Path $logDir 'Basalt.err.log')
        Wait-Basalt $worker
        if (!(Test-BasaltSettings (Get-BasaltOwner))) { throw 'Basalt 的生效参数与所选配置不一致。' }
    }
    if (!$front) {
        $web = Start-Process $webExe -ArgumentList @('run', '--config', ('"' + $webConfig + '"'), '--adapter', 'caddyfile') -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardError (Join-Path $logDir 'Chat.err.log')
        if ($web.WaitForExit(1200)) { throw "聊天页面启动失败，请查看 $logDir\Chat.err.log。" }
    }
    $viaChat = Invoke-RestMethod "$chatUrl/v1/models" -Headers $headers -TimeoutSec 5
    if (!($viaChat.data | Where-Object { $_.owned_by -eq 'basalt' -and $_.id -eq 'qwen4-35b-a3b' })) {
        throw '聊天页面未连接到 Basalt。'
    }
    if ($config.EnableTunnel) {
        $frpc = Join-Path $root 'frp\frpc.exe'
        $toml = Join-Path $root 'frp\frpc.toml'
        if (!(Test-Path -LiteralPath $toml)) { throw "找不到隧道配置 $toml" }
        $existing = Get-Process -Name frpc -ErrorAction SilentlyContinue | Where-Object Path -eq $frpc
        if (!$existing) {
            $tunnel = Start-Process $frpc -ArgumentList @('-c', ('"' + $toml + '"')) -WorkingDirectory $root -WindowStyle Hidden -PassThru
            if ($tunnel.WaitForExit(1200)) { throw 'FRP 启动失败，请检查隧道配置和网络。' }
        }
    }
    [IO.File]::WriteAllText($selectionFile, $filename)
    if ($settings.OpenBrowser -and !$NoBrowser) { Start-Process $chatUrl }
    Write-Host "Basalt $($settings.Variant) 已就绪，聊天页面 $chatUrl ，API $baseUrl/v1" -ForegroundColor Green
} catch {
    if ($locked) {
        $mutex.ReleaseMutex()
        $locked = $false
    }
    Write-Host $_.Exception.Message -ForegroundColor Red
    if ($interactive) { [void](Read-Host '按回车关闭') }
    exit 1
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
