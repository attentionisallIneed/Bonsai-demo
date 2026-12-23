[CmdletBinding()]
param(
    [ValidateSet('Qwen4', 'Image', 'Video', 'Music', 'Game', 'Stop', 'Status')][string]$Action,
    [ValidateSet('Original', 'Uncensored')][string]$Variant,
    [ValidateRange(4096, 131072)][int]$ContextSize,
    [switch]$NoBrowser
)

# Desktop and CLI are clients of the same controller. Closing this window never
# stops a worker or cancels an accepted switch.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'scripts\mode_client.ps1')
$pageNames = @{ inference = '打开聊天网页'; image = '打开 Imagen'; video = '打开 H3 视频' }
$modeNames = @{ inference = 'AI 推理'; image = 'H3 图像'; video = 'H3 视频'; game = '游戏模式'; idle = '待机'; unknown = '未知' }
$pageNames.music = '打开音乐工作台'
$modeNames.music = '音乐生成'
$imagenHint = '生成图片时，请在 Imagen 中选择「本地 H3」，避免使用云端模型。'

function Open-ModePage($status) {
    if ($NoBrowser -or !$status.ready -or $status.transition_state -eq 'running') { return }
    switch ($status.actual_mode) {
        'inference' { Start-Process 'http://127.0.0.1:8081' }
        'video' { Start-Process 'http://127.0.0.1:8192' }
        'music' { Start-Process 'http://127.0.0.1:23765/' }
        'image' {
            # Imagen's own desktop launcher owns its browser sign-in.
            $imagen = 'C:\projects\imagen'
            $pythonw = Join-Path $imagen '.runtime\venv\Scripts\pythonw.exe'
            $opener = Join-Path $imagen 'scripts\open_imagen.py'
            if (!(Test-Path -LiteralPath $pythonw -PathType Leaf) -or !(Test-Path -LiteralPath $opener -PathType Leaf)) {
                throw '找不到 Imagen 桌面启动器，请检查本机安装。'
            }
            Start-Process -FilePath $pythonw -ArgumentList @($opener) -WorkingDirectory $imagen -WindowStyle Hidden
        }
    }
}

function Invoke-ModeCommand {
    $status = Receive-ModeResult (Start-ModeRequest)
    if ($Action -eq 'Status') { return ($status | ConvertTo-Json -Depth 8) }
    $mode = @{ Qwen4 = 'inference'; Image = 'image'; Video = 'video'; Music = 'music'; Game = 'game'; Stop = 'idle' }[$Action]
    $body = New-ModeTransition $mode $status
    if ($mode -eq 'inference') {
        $settings = $status.settings
        if ($Variant) { $settings.variant = if ($Variant -eq 'Original') { 'Original' } else { 'Uncensored' } }
        if ($ContextSize) { $settings.context = $ContextSize }
        $body.settings = $settings
    }
    $receipt = Receive-ModeResult (Start-ModeRequest $body)
    Write-Host "目标模式 $($modeNames[$mode])    切换编号 $($receipt.transition_id)"
    $deadline = [DateTime]::UtcNow.AddMinutes(15)
    $previous = $null
    do {
        Start-Sleep -Milliseconds 850
        $status = Receive-ModeResult (Start-ModeRequest)
        if ($previous -ne $status.step) { Write-Host $status.step; $previous = $status.step }
        if ($status.transition_id -ne $receipt.transition_id) { throw '当前切换编号已变更，请检查最新状态。' }
        if ([DateTime]::UtcNow -ge $deadline) { throw '等待超时。后台任务仍可能在执行，请查看状态。' }
    } while ($status.transition_state -eq 'running')

    if ($status.transition_state -ne 'succeeded' -or $status.actual_mode -ne $mode -or !$status.ready) {
        if ($status.last_error) { throw $status.last_error }
        throw '未确认目标模式，请查看控制台。'
    }
    Write-Host "当前模式 $($modeNames[$mode])" -ForegroundColor Green
    if ($status.warning) { Write-Host $status.warning -ForegroundColor Yellow }
    if ($mode -eq 'image') { Write-Host $imagenHint }
    Open-ModePage $status
}

try {
    & (Join-Path $PSScriptRoot 'scripts\start_mode_control.ps1')
    if ($Action) {
        Invoke-ModeCommand
    } else {
        . (Join-Path $PSScriptRoot 'scripts\mode_console.ps1')
        Show-ModeConsole
    }
} catch {
    if ($Action) {
        Write-Host $_.Exception.Message -ForegroundColor Red
    } else {
        Add-Type -AssemblyName System.Windows.Forms
        [void][Windows.Forms.MessageBox]::Show($_.Exception.Message, '本地模型控制台', 'OK', 'Error')
    }
    exit 1
} finally {
    $client.Dispose()
}
