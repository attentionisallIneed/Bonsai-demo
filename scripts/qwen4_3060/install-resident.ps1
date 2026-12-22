$ErrorActionPreference='Stop'
Set-Location (Join-Path $PSScriptRoot '../..')
$python="$HOME\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
$action=New-ScheduledTaskAction -Execute $python -Argument '-X utf8 scripts/qwen4_3060/resident.py' -WorkingDirectory "$PWD"
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([timespan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
$principal=New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName StudyQwen3060 -Principal $principal -Action $action -Trigger (New-ScheduledTaskTrigger -AtStartup) -Settings $settings
