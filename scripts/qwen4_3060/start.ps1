[CmdletBinding()]
param(
    [switch]$Publish,
    [ValidateSet('frp', 'cloudflare')][string]$Tunnel = 'frp',
    [ValidateRange(0.01, 100000)][double]$MinTps = 8,
    [ValidateRange(512, 262144)][int]$Context = 4096,
    [ValidateRange(1, 16384)][int]$ReserveMiB = 768,
    [ValidateRange(0, 16384)][int]$CacheRamMiB = 8192,
    [ValidateSet(1, 2)][int]$Parallel = 1,
    [ValidateSet('f16', 'q8_0')][string]$KVType = 'f16',
    [ValidateSet('off', 'cpu', 'gpu')][string]$Vision = 'off',
    [ValidateRange(0, 32)][int]$CtxCheckpoints = 32,
    [switch]$StockTemplate,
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

# A measured profile is local to this checkout. Explicit command-line values win.
$profilePath = Join-Path $work 'profile.json'
if (Test-Path -LiteralPath $profilePath -PathType Leaf) {
    $settings = Get-Content -Raw -Encoding UTF8 -LiteralPath $profilePath | ConvertFrom-Json
    if (!$PSBoundParameters.ContainsKey('Context') -and $null -ne $settings.context) {
        $Context = [int]$settings.context
    }
    if (!$PSBoundParameters.ContainsKey('CacheRamMiB') -and $null -ne $settings.cache_ram_mib) {
        $CacheRamMiB = [int]$settings.cache_ram_mib
    }
    if (!$PSBoundParameters.ContainsKey('ReserveMiB') -and $null -ne $settings.reserve_mib) {
        $ReserveMiB = [int]$settings.reserve_mib
    }
    if (!$PSBoundParameters.ContainsKey('Parallel') -and $null -ne $settings.parallel) {
        $Parallel = [int]$settings.parallel
    }
    if (!$PSBoundParameters.ContainsKey('KVType') -and $null -ne $settings.kv_type) {
        $KVType = [string]$settings.kv_type
    }
    if (!$PSBoundParameters.ContainsKey('Vision') -and $null -ne $settings.vision) {
        $Vision = [string]$settings.vision
    }
    if (!$PSBoundParameters.ContainsKey('CtxCheckpoints') -and $null -ne $settings.ctx_checkpoints) {
        $CtxCheckpoints = [int]$settings.ctx_checkpoints
    }
}

$python = $null
foreach ($candidate in @('python', 'python3', 'py')) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
        $prefix = @()
        if ($candidate -eq 'py') { $prefix = @('-3') }
        # Avoid losing non-ASCII profile names to the current console code page.
        $encoded = & $candidate @prefix -c 'import base64,sys; assert sys.version_info >= (3, 9); print(base64.b64encode(sys.executable.encode()).decode())'
        if ($LASTEXITCODE -eq 0 -and $encoded) {
            $exe = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded))
            if (Test-Path -LiteralPath $exe) {
                $python = $exe
                break
            }
        }
    }
}
if (!$python) { throw 'Install Python 3.9+ (for example: winget install -e --id Python.Python.3.12), reopen PowerShell, and retry.' }
$null = New-Item -ItemType Directory -Path $work -Force
$id = [Guid]::NewGuid().ToString('N').Substring(0, 8)
$stdout = Join-Path $work "deploy-$id.log"
$stderr = Join-Path $work "deploy-$id.err.log"
$argv = @('-u', 'scripts/qwen4_3060/deploy.py', '--context', $Context, '--reserve-mib', $ReserveMiB, '--cache-ram-mib', $CacheRamMiB,
    '--parallel', $Parallel, '--kv-type', $KVType.ToLowerInvariant(), '--ctx-checkpoints', $CtxCheckpoints,
    '--vision', $Vision.ToLowerInvariant(),
    '--min-tps', $MinTps.ToString([Globalization.CultureInfo]::InvariantCulture))
if ($StockTemplate) { $argv += '--stock-template' }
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
