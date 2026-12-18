[CmdletBinding()]
param(
    [switch]$Publish,
    [ValidateSet('frp', 'cloudflare')][string]$Tunnel = 'frp',
    [ValidateRange(0.01, 100000)][double]$MinTps = 8,
    [ValidateRange(512, 262144)][int]$Context = 4096,
    [ValidateRange(1, 16384)][int]$ReserveMiB = 768,
    [ValidateRange(0, 32768)][int]$CacheRamMiB,
    [switch]$Stop
)

$ErrorActionPreference = 'Stop'
$root = (Get-Item -LiteralPath "$PSScriptRoot\..\..").FullName
$work = Join-Path $root '.cache\qwen4-3060'
$ready = Join-Path $work 'ready.json'
if ($Stop) {
    if (Test-Path -LiteralPath $work) {
        [IO.File]::WriteAllText((Join-Path $work 'stop'), '')
    }
    Write-Host 'Shutdown requested for this checkout.'
    return
}

$python = $null
foreach ($candidate in @('python', 'python3', 'py')) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
        $prefix = @()
        if ($candidate -eq 'py') { $prefix = @('-3') }
        $exe = & $candidate @prefix -c 'import sys; assert sys.version_info >= (3, 9); print(sys.executable)'
        if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path -LiteralPath $exe)) {
            $python = $exe
            break
        }
    }
}
if (!$python) { throw 'Install Python 3.9+ (for example: winget install -e --id Python.Python.3.12), reopen PowerShell, and retry.' }
$null = New-Item -ItemType Directory -Path $work -Force
$id = [Guid]::NewGuid().ToString('N').Substring(0, 8)
$stdout = Join-Path $work "deploy-$id.log"
$stderr = Join-Path $work "deploy-$id.err.log"
$argv = @('-u', 'scripts/qwen4_3060/deploy.py', '--context', $Context, '--reserve-mib', $ReserveMiB,
    '--min-tps', $MinTps.ToString([Globalization.CultureInfo]::InvariantCulture))
if ($PSBoundParameters.ContainsKey('CacheRamMiB')) { $argv += @('--cache-ram-mib', $CacheRamMiB) }
if ($Publish) { $argv += @('--publish', '--tunnel', $Tunnel.ToLowerInvariant()) }
$worker = Start-Process -FilePath $python -ArgumentList $argv -WorkingDirectory $root -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $stdout -RedirectStandardError $stderr
Write-Host "Supervisor PID $($worker.Id). Follow setup and benchmark progress in $stdout"
while (!$worker.HasExited) {
    if (Test-Path -LiteralPath $ready) {
        $state = Get-Content -Raw -LiteralPath $ready -Encoding UTF8 | ConvertFrom-Json
        if ($state.supervisor_pid -eq $worker.Id) {
            $state | ConvertTo-Json
            return
        }
    }
    Start-Sleep -Seconds 2
    $worker.Refresh()
}
if (Test-Path -LiteralPath $stderr) { Get-Content -Tail 14 -LiteralPath $stderr }
throw "Deployment ended before readiness. See $stdout and $stderr"
