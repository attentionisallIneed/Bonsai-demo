# No direct worker actions. All transitions and LLM failover go through the same
# versioned controller as the desktop. Only local observations supplement /status.
function Get-AgentStatus {
    $state = Receive-ModeResult (Start-ModeRequest)
    if ($state.role -ne 'living-controller' -or $state.simulation -ne $false -or
        !$state.gateway_epoch -or !$state.updated_at -or !$state.stale_after_ms) {
        throw '无法核对本机控制服务。'
    }
    $stamp = if ($state.updated_at -is [datetime]) { $state.updated_at.ToUniversalTime() }
        else { [DateTimeOffset]::Parse($state.updated_at).UtcDateTime }
    if ([math]::Abs(([DateTime]::UtcNow - $stamp).TotalMilliseconds) -ge $state.stale_after_ms) {
        throw '控制状态已过期，请重新查询。'
    }
    return $state
}

function Test-VideoAdmission {
    # In v0.1 /status verifies the managed video worker but only publishes LLM
    # and image admission. Read the same worker heartbeat without exposing IPC data.
    try {
        $path = Join-Path $env:LOCALAPPDATA 'QwenModeControl\h3-status.json'
        $worker = [IO.File]::ReadAllText($path) | ConvertFrom-Json
        $age = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0 - $worker.updated
        return ($age -ge 0 -and $age -le 8 -and $worker.ready -eq $true -and $worker.accepting -eq $true)
    } catch { return $false }
}

function Test-VideoSlot {
    # AI-movie holds a FIFO ticket from before submitting a shot through retrieval
    # and cleanup. Do not take a lock ahead of a scheduler client or delete tickets.
    $path = Join-Path (Split-Path (Split-Path $PSScriptRoot)) 'AI-movie\output\.h3_scheduler'
    if (!(Test-Path -LiteralPath $path -PathType Container)) { return $false }
    return [bool](Get-ChildItem -LiteralPath $path -File -Filter '*.ticket' -ErrorAction Stop | Select-Object -First 1)
}

function Get-AgentReport($state) {
    $actual = $state.actual_mode
    $switching = $state.transition_state -eq 'running'
    $videoSlot = Test-VideoSlot
    $busy = $switching -or $videoSlot -or $state.queue.running -ne 0 -or $state.queue.queued -ne 0 -or
        $state.in_flight.known -ne $true -or $state.in_flight.count -ne 0
    $tasks = if ($actual -eq 'music') { $state.music } else { $state.queue }
    if ($actual -eq 'music' -and ($tasks.running -ne 0 -or $tasks.queued -ne 0)) {
        # A missing count must not allow an idle transition, even if a peer reports zero in flight.
        $busy = $true
    }
    $accepts = switch ($actual) {
        'inference' { $state.accepting -eq $true }
        'music' { $state.music_accepting -eq $true }
        'image' { $state.image_accepting -eq $true }
        'video' {
            if ($null -ne $state.video_accepting) { $state.video_accepting -eq $true }
            else { Test-VideoAdmission }
        }
        default { $false }
    }
    $available = !$switching -and $state.ready -eq $true -and $accepts
    return [ordered]@{
        ok = $true; actual_mode = $actual; desired_mode = $state.desired_mode
        ready = $state.ready; service_accepting = $available; busy = $busy
        can_submit = $available -and (!$busy -or $actual -eq 'inference')
        in_flight = $state.in_flight.count; video_slot = $videoSlot
        running = $tasks.running; queued = $tasks.queued
        transition_state = $state.transition_state; step = $state.step; last_error = $state.last_error
        warning = $state.warning
        variant = $state.settings.variant; context = $state.settings.context
        endpoint = @{ music='http://127.0.0.1:23765'; image='http://127.0.0.1:8189'; video='http://127.0.0.1:8192' }[$actual]
        changed = $false
    }
}

function Invoke-AgentMode($action, $variant, [int]$waitSeconds = 1800) {
    if ($variant -and $action -ne 'llm') { throw '只有 llm 可以指定 -Variant。' }
    $target = @{ music='music'; idle='idle'; llm='inference'; image='image'; video='video' }[$action]
    $watch = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $before = Get-AgentStatus
        $report = Get-AgentReport $before
        if ($action -eq 'status') { return $report }
        if (!$target -or $target -notin $before.supported_modes) { throw '当前控制服务不支持目标模式。' }

        if ($before.transition_state -ne 'running') {
            if ($before.actual_mode -notin 'idle','inference','image','video','music') {
                throw '当前为游戏模式或服务归属不明，请在桌面确认后切换。'
            }
            # A running job may call this from inside its own workflow. Reuse a
            # healthy target immediately and leave queuing to its scheduler.
            $same = $before.actual_mode -eq $target -and (!$variant -or $variant -eq $before.settings.variant)
            if ($same -and ($report.service_accepting -or ($target -eq 'idle' -and $before.ready))) { return $report }
            if (!$before.ready) { throw '当前模式尚未就绪，请先查询 status。' }
            if (!$report.busy) { break }
        }
        # No POST or startup lock while waiting. Re-read settings, revision and
        # admission on each pass; another client may have met the request.
        $remaining = $waitSeconds * 1000 - $watch.ElapsedMilliseconds
        if ($remaining -le 0) { throw '当前仍有任务、切换或未确认的占用，未提交新切换。请用 status 核对。' }
        Start-Sleep -Milliseconds ([int][Math]::Min(2000L, $remaining))
    }

    $body = New-ModeTransition $target $before
    if ($target -eq 'inference') {
        $body.settings = $before.settings.PSObject.Copy()
        if ($variant) { $body.settings.variant = if ($variant -eq 'Original') { 'Original' } else { 'Uncensored' } }
    }
    $receipt = Receive-ModeResult (Start-ModeRequest $body)
    $limit = [DateTime]::UtcNow.AddMinutes(15)
    do {
        Start-Sleep -Milliseconds 850
        $after = Get-AgentStatus
        if ($after.gateway_epoch -ne $before.gateway_epoch -or $after.transition_id -ne $receipt.transition_id) {
            throw '控制会话或切换编号已变化，请用 status 核对。'
        }
        if ([DateTime]::UtcNow -gt $limit) { throw '切换超时，后台可能仍在运行，请用 status 核对。' }
    } while ($after.transition_state -eq 'running')

    $result = Get-AgentReport $after
    if ($after.transition_state -ne 'succeeded' -or $after.actual_mode -ne $target -or !$after.ready -or
        (!$result.service_accepting -and $target -ne 'idle') -or ($variant -and $result.variant -ne $variant)) {
        if ($after.last_error) { throw $after.last_error }
        throw '未确认目标服务可用，请用 status 核对。'
    }
    $result.changed = $true
    return $result
}
