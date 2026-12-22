# Dynamic tests for the installed PC. No mode switch or generation request is sent.
$ErrorActionPreference='Stop'
. "$PSScriptRoot\..\scripts\qwen4_3060\console.ps1" -SelfTest
function Assert-Panel([bool]$condition, [string]$why) {
    if (!$condition) {throw $why}
}
$fixture=@{ok=$true; mode='image';llm=@{state='paused'};image=@{state='running';active=$true;running=1;pending=2;batches=1}}
Show-LocalState $fixture
Assert-Panel ($Current.Text -eq 'MiniMax H3' -and $Queue.Text -eq '1  /  2') 'H3 metrics'
Assert-Panel (!$Idle.IsEnabled -and !$Llm.IsEnabled -and !$ImageMode.IsEnabled) 'busy protection'
$fixture.image=@{state='running';running=0;pending=0;batches=0}
Show-LocalState $fixture
Assert-Panel ($Idle.IsEnabled -and $Llm.IsEnabled -and !$ImageMode.IsEnabled -and $ImageMode.Tag -eq 'Active') 'image mode'
$fixture.mode='idle'
$fixture.image.state='stopped'
Show-LocalState $fixture
Assert-Panel (!$Idle.IsEnabled -and $Llm.IsEnabled -and $ImageMode.IsEnabled) 'standby'
$fixture.mode='llm'
$fixture.llm=@{state='ready';busy=$false;frp=$true}
Show-LocalState $fixture
Assert-Panel ($Idle.IsEnabled -and !$Llm.IsEnabled -and $ImageMode.IsEnabled) 'LLM ready'
$fixture.llm.busy=$true
Show-LocalState $fixture
Assert-Panel (!$Idle.IsEnabled -and !$ImageMode.IsEnabled) 'LLM busy'
Show-LocalState @{mode='unknown'}
Assert-Panel (!$Idle.IsEnabled -and !$Llm.IsEnabled -and !$ImageMode.IsEnabled) 'stale status'
# Execute the same asynchronous process/JSON reader as the buttons, using status only.
$ui.Watch=$null
$ui.Local=[datetime]::MaxValue
$ui.LastSample=$null
$ui.TransitionStarted=Get-Date
$ui.Action=Start-ModeWorker 'status'
$testWorker=$ui.Action
$until=(Get-Date).AddSeconds(10)
while ($ui.Action -and (Get-Date) -lt $until) {
    Update-Worker
    Start-Sleep -Milliseconds 100
}
Assert-Panel (!$ui.Action -and $testWorker.Result.ok) 'asynchronous worker did not complete'
'PASS: six UI states and read-only asynchronous action'