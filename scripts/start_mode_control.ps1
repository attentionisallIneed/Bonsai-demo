[CmdletBinding()]
param([switch]$InstallAtLogon, [switch]$RemoveAtLogon, [switch]$StopController)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$private = Join-Path $env:LOCALAPPDATA 'QwenModeControl'
$launcher = Join-Path $root '.venv-basalt\Scripts\python.exe'
$shortcut = Join-Path ([Environment]::GetFolderPath('Startup')) 'QwenModeControl.lnk'
$owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
if ($RemoveAtLogon) {
    if (Test-Path -LiteralPath $shortcut) {
        $old = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
        if ($old.Arguments -notlike "*$PSCommandPath*") { throw 'Unrelated startup shortcut.' }
        Remove-Item -LiteralPath $shortcut
    }
    if (!$StopController) { return }
}
if ($StopController) {
    if ((Test-Path -LiteralPath $private) -and
        (Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -LocalPort 17863 -ErrorAction SilentlyContinue)) {
        [IO.File]::WriteAllText((Join-Path $private 'stop-controller'), 'idle only')
        $deadline = [DateTime]::UtcNow.AddSeconds(12)
        while (Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -LocalPort 17863 -ErrorAction SilentlyContinue) {
            if ([DateTime]::UtcNow -gt $deadline) { throw 'Controller still running. Return to idle before stopping.' }
            Start-Sleep -Milliseconds 400
        }
    }
    return
}
if (!(Test-Path -LiteralPath $launcher)) { throw 'Missing Basalt Python environment.' }
if (!(Test-Path -LiteralPath $private)) {
    [void][IO.Directory]::CreateDirectory($private)
}
if ((Get-Item -LiteralPath $private -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'Refusing redirected controller directory.'
}
if (!(Test-Path -LiteralPath (Join-Path $private 'control.token'))) {
    $acl = Get-Acl -LiteralPath $private
    $acl.SetAccessRuleProtection($true,$false)
    foreach ($id in @($owner, [Security.Principal.SecurityIdentifier]::new('S-1-5-18'))) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $id,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
    }
    Set-Acl -LiteralPath $private -AclObject $acl
}
function Test-ControllerOwner {
    $sock = Get-NetTCPConnection -State Listen -LocalPort 17863 -LocalAddress 127.0.0.1 -ErrorAction SilentlyContinue
    if (!$sock) { return $false }
    $worker = Get-CimInstance Win32_Process -Filter "ProcessId=$($sock.OwningProcess)"
    if (!$worker -or $worker.CommandLine -notmatch '(?:^|\s)-m\s+scripts\.mode_control\.server(?:$|\s)' -or
        $worker.CommandLine -notmatch [regex]::Escape($launcher)) {
        throw 'Port 17863 is owned by a different process.'
    }
    return $true
}
if (!(Test-ControllerOwner)) {
    $process = Start-Process -FilePath $launcher -ArgumentList '-B -u -m scripts.mode_control.server' -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardError (Join-Path $private 'controller.err.log')
    $deadline = [DateTime]::UtcNow.AddSeconds(18)
    while (!(Test-ControllerOwner)) {
        if ([DateTime]::UtcNow -gt $deadline) { throw 'Mode controller failed to start. See controller.err.log.' }
        Start-Sleep -Milliseconds 350
    }
}
if ($InstallAtLogon) {
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    if ((Test-Path -LiteralPath $shortcut) -and $link.Arguments -notlike "*$PSCommandPath*") {
        throw 'Unrelated startup shortcut.'
    }
    $link.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $link.Arguments = '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"'
    $link.WorkingDirectory = $root
    $link.WindowStyle = 7
    $link.Description = 'Start the private Qwen mode controller without loading GPU models'
    $link.Save()
}
