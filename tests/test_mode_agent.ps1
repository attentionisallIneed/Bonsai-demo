# Windows PowerShell 5.1 / pwsh. No controller, credentials, worker files or network.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\scripts\mode_client.ps1')
$client.Dispose()
$tokenPath = $null
. (Join-Path $PSScriptRoot '..\scripts\mode_agent.ps1')

# Keep New-ModeTransition from the shared client. Replace all I/O with scripted replies.
$rig = @{ slot = $false; admission = $true; reads = [Collections.Queue]::new(); posts = [Collections.ArrayList]::new() }
function Test-VideoSlot { $rig.slot }
function Start-Sleep([int]$Milliseconds) {
    if (!$rig.posts.Count) { $rig.waits++ }
}
function Test-VideoAdmission { $rig.admission }
function Start-ModeRequest($body) {
    if ($body) {
        [void]$rig.posts.Add($body)
        return @{ transition_id = $rig.receipt }
    }
    if (!$rig.reads.Count) { throw 'Unexpected GET' }
    return $rig.reads.Dequeue()
}
function Receive-ModeResult($pending) { return $pending }
function New-TestState($mode, $revision = 1) {
    [pscustomobject]@{
        role = 'living-controller'; simulation = $false; gateway_epoch = 'epoch'
        state_version = $revision; transition_id = "op-$revision"; transition_state = 'succeeded'
        updated_at = [DateTime]::UtcNow.ToString('o'); stale_after_ms = 5000
        actual_mode = $mode; desired_mode = $mode; supported_modes = @('idle','game','inference','image','video','music')
        ready = $true; accepting = $mode -eq 'inference'; image_accepting = $mode -eq 'image'
        music_accepting = $mode -eq 'music'
        music = $(if ($mode -eq 'music') { @{ running = 0; queued = 0 } })
        queue = @{ queued = 0; running = 0 }; in_flight = @{ known = $true; count = 0 }
        settings = [pscustomobject]@{ variant = 'Original'; context = 65536; budget = 512; temperature = 0.8 }
    }
}
function Set-TestReplies($states) {
    $rig.waits = 0
    $rig.posts.Clear()
    $rig.reads.Clear()
    foreach ($state in $states) { $rig.reads.Enqueue($state) }
    $rig.receipt = @($states)[-1].transition_id
}
function Assert-TestRefused($command, $expectedPosts = 0) {
    $refused = $false
    try { [void](Invoke-AgentMode $command -waitSeconds 0) }
    catch {
        if ($_.Exception.Message -eq 'Unexpected GET') { throw }
        $refused = $true
    }
    if (!$refused -or $rig.posts.Count -ne $expectedPosts) { throw "Unsafe $command request" }
}

foreach ($mode in 'video','image','music') {
    $state = New-TestState $mode
    Set-TestReplies $state
    $reuse = Invoke-AgentMode $mode
    if (!$reuse.can_submit -or $reuse.changed -or $rig.posts.Count) { throw "Bad reuse of $mode" }
    $state.in_flight.count = 1
    Set-TestReplies $state
    $active = Invoke-AgentMode $mode
    if (!$active.busy -or $active.can_submit -or $active.changed -or $rig.posts.Count) { throw "Busy $mode appeared idle" }
    Set-TestReplies $state
    Assert-TestRefused 'llm'
    $state.in_flight = @{ known = $false; count = $null }
    Set-TestReplies $state
    Assert-TestRefused 'llm'
}
foreach ($field in 'running','queued') {
    $song = New-TestState 'music'
    $song.music[$field] = 1
    Set-TestReplies $song
    $report = Invoke-AgentMode 'music'
    if (!$report.busy -or $report.can_submit -or $report[$field] -ne 1 -or $rig.posts.Count) {
        throw "Music $field was ignored"
    }
    Set-TestReplies $song
    Assert-TestRefused 'idle'
    $song.music.Remove($field)
    Set-TestReplies $song
    Assert-TestRefused 'image'
}
$song = New-TestState 'music'
$song.music = $null
Set-TestReplies $song
$report = Invoke-AgentMode 'status'
if (!$report.busy -or $report.can_submit -or $null -ne $report.queued) { throw 'Bad unknown music state' }
$idle = New-TestState 'idle'
Set-TestReplies $idle
if ((Invoke-AgentMode 'idle').changed -or $rig.posts.Count) { throw 'Retried idle' }
$idle.ready = $false
Set-TestReplies $idle
Assert-TestRefused 'idle'
Set-TestReplies @((New-TestState 'idle'), (New-TestState 'music' 2))
$started = Invoke-AgentMode 'music'
if (!$started.can_submit -or !$started.changed -or $rig.posts[0].desired_mode -ne 'music') {
    throw 'Invalid music transition'
}
$song = New-TestState 'music' 3
$song.music.queued = 1
Set-TestReplies @($song, (New-TestState 'music' 4), (New-TestState 'idle' 5))
$stopped = Invoke-AgentMode 'idle'
if (!$stopped.changed -or $stopped.service_accepting -or $stopped.can_submit -or $rig.waits -ne 1 -or
    $rig.posts.Count -ne 1 -or $rig.posts[0].state_version -ne 4 -or $rig.posts[0].desired_mode -ne 'idle') {
    throw 'Invalid music to idle transition'
}
$rig.admission = $false
Set-TestReplies (New-TestState 'video')
if ((Invoke-AgentMode 'status').service_accepting) { throw 'Ignored video admission' }
$rig.admission = $true
$rig.slot = $true
Set-TestReplies (New-TestState 'video')
Assert-TestRefused 'image'
$rig.slot = $false
foreach ($field in 'running','queued') {
    $state = New-TestState 'video'
    $state.queue[$field] = 1
    Set-TestReplies $state
    Assert-TestRefused 'image'
}
foreach ($mode in 'unknown','game') {
    Set-TestReplies (New-TestState $mode)
    Assert-TestRefused 'video'
}
$stale = New-TestState 'idle'
$stale.updated_at = [DateTime]::UtcNow.AddSeconds(-30).ToString('o')
Set-TestReplies $stale
Assert-TestRefused 'image'

# The CLI never starts a second transition to revert a completed task.
$initial = New-TestState 'inference'
Set-TestReplies $initial
if ((Invoke-AgentMode 'llm' -variant Original).changed -or $rig.posts.Count) { throw 'Reloaded a healthy LLM' }
$loading = New-TestState 'idle' 2
$loading.desired_mode = 'image'
$loading.transition_state = 'running'
Set-TestReplies $loading
Assert-TestRefused 'video'
Set-TestReplies @($initial, $loading, (New-TestState 'image' 2))
$image = Invoke-AgentMode 'image'
$sent = $rig.posts[0]
if (!$image.changed -or !$image.can_submit -or $image.Contains('restore_ticket') -or $rig.posts.Count -ne 1 -or
    $sent.desired_mode -ne 'image' -or $sent.state_version -ne 1 -or $sent.gateway_epoch -ne 'epoch' -or
    $sent.ContainsKey('settings') -or $rig.reads.Count) { throw 'Invalid image transition' }

# A different workload waits (including active LLM requests and H3 retrieval)
# without posting. Only use the latest free revision and its current settings.
foreach ($source in 'inference','image','video') {
    $target = if ($source -eq 'video') { 'image' } else { 'video' }
    $busy = New-TestState $source 3
    $busy.in_flight.count = 1
    $queued = New-TestState $source 4
    $queued.queue.queued = 1
    $free = New-TestState $source 5
    Set-TestReplies @($busy, $queued, $free, (New-TestState $target 6))
    $done = Invoke-AgentMode $target
    if ($rig.waits -ne 2 -or $rig.posts.Count -ne 1 -or $rig.posts[0].state_version -ne 5 -or
        $done.actual_mode -ne $target -or !$done.changed) { throw "Did not wait for $source" }
}
Set-TestReplies @($loading, (New-TestState 'image' 4))
if ((Invoke-AgentMode 'image').changed -or $rig.waits -ne 1 -or $rig.posts.Count) {
    throw 'Duplicate switch after another client finished'
}
Set-TestReplies @($busy, (New-TestState 'game' 8))
try { [void](Invoke-AgentMode 'image') } catch {}
if ($rig.posts.Count -or $rig.waits -ne 1 -or $rig.reads.Count) { throw 'Overrode protected game mode' }
$free = New-TestState 'image' 9
Set-TestReplies @($free, (New-TestState 'inference' 10))
$llm = Invoke-AgentMode 'llm'
$sent = $rig.posts[0]
if (!$llm.changed -or !$llm.can_submit -or $sent.desired_mode -ne 'inference' -or
    $sent.settings.variant -ne 'Original' -or $sent.settings.context -ne 65536 -or
    $sent.settings.budget -ne 512 -or $sent.settings.temperature -ne 0.8) { throw 'Lost LLM configuration' }

$old = New-TestState 'inference'
$new = New-TestState 'inference' 2
$new.settings.variant = 'Uncensored'
Set-TestReplies @($old, $new)
$updated = Invoke-AgentMode 'llm' -variant Uncensored
if (!$updated.changed -or $rig.posts[0].settings.variant -ne 'Uncensored' -or
    $old.settings.variant -ne 'Original') { throw 'Variant change mutated original state' }
$failed = New-TestState 'inference' 5
$failed.transition_state = 'failed'
Set-TestReplies @((New-TestState 'inference' 4), $failed)
Assert-TestRefused 'image' -expectedPosts 1
Set-TestReplies @((New-TestState 'idle'), (New-TestState 'video' 2))
$rig.receipt = 'superseded'
Assert-TestRefused 'video' -expectedPosts 1
'Agent mode checks passed.'
