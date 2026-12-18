[CmdletBinding()]
param(
    [ValidateRange(4096, 131072)][int]$ContextSize = 131072,
    [ValidateRange(-1, 2147483647)][int]$ReasoningBudget = -1,
    [ValidateRange(0, 2)][double]$Temperature,
    [ValidateRange(0, 3)][int]$MtpDraftTokens = 2,
    [switch]$Stop,
    [switch]$AutoFit
)

$ErrorActionPreference = 'Stop'
if ($AutoFit -and !$PSBoundParameters.ContainsKey('MtpDraftTokens')) { $MtpDraftTokens = 1 }
if (!$PSBoundParameters.ContainsKey('Temperature')) {
    $Temperature = if ($ReasoningBudget -eq 0) { 0.7 } else { 1.0 }
}
$binary = Join-Path $PSScriptRoot 'bin\qwen4-cuda\llama-server.exe'
$modelDir = Join-Path $PSScriptRoot 'models\qwen4-35b-a3b'
$model = Join-Path $modelDir 'Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf'
$ngram = Join-Path $modelDir 'ngram\Qwen4-35B-A3B-ngram-Q8_0.gguf'
$projector = Join-Path $modelDir 'mmproj-Qwen4-35B-A3B-BF16.gguf'
$port = 8081
$url = "http://127.0.0.1:$port"
$aliasName = 'qwen4-35b-a3b'
$configPath = Join-Path $PSScriptRoot '.bonsai-server.local.json'
$config = if (Test-Path -LiteralPath $configPath) { Get-Content -Raw -LiteralPath $configPath | ConvertFrom-Json }
$key = if ($env:BONSAI_API_KEY) { $env:BONSAI_API_KEY } else { $config.ApiKey }
if (!$Stop -and $config.EnableTunnel -and !$key) { throw 'Configure the existing API key before starting Qwen4.' }
$headers = @{}
if ($key) { $headers.Authorization = "Bearer $key" }

$listener = Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($listener) {
    $ownerProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $($listener.OwningProcess)"
    if (!$ownerProcess -or $ownerProcess.ExecutablePath -ne $binary -or
        !$ownerProcess.CommandLine -or !$ownerProcess.CommandLine.Contains($model) -or
        !$ownerProcess.CommandLine.Contains("--alias $aliasName")) {
        throw "Port $port is occupied by another service."
    }
    if ($Stop) {
        Stop-Process -Id $ownerProcess.ProcessId
        Write-Host 'Qwen4 stopped.'
        return
    }
    $props = Invoke-RestMethod "$url/props" -Headers $headers -TimeoutSec 5
    if ($AutoFit -and $ownerProcess.CommandLine -notmatch '(?:^|\s)--fit\s+on(?:\s|$)') {
        throw 'Stop Qwen4 before switching to automatic placement.'
    }
    $activeSize = $props.default_generation_settings.n_ctx
    if ($PSBoundParameters.ContainsKey('ContextSize') -and $ContextSize -ne $activeSize) {
        throw "Qwen4 is running with context $activeSize. Stop it before changing the context."
    }
    if ($PSBoundParameters.ContainsKey('Temperature') -and
        [Math]::Abs($props.default_generation_settings.params.temperature - $Temperature) -gt 0.0001) {
        throw 'Stop Qwen4 before changing the temperature.'
    }
    if ($PSBoundParameters.ContainsKey('ReasoningBudget') -and
        $ownerProcess.CommandLine -notmatch "(?:^|\s)--reasoning-budget\s+$ReasoningBudget(?:\s|$)") {
        throw 'Stop Qwen4 before changing the reasoning budget.'
    }
    $draftArg = [regex]::Match($ownerProcess.CommandLine, '(?:^|\s)--spec-draft-n-max\s+(\d+)(?:\s|$)')
    $activeDraftTokens = if ($draftArg.Success) { [int]$draftArg.Groups[1].Value } else { 0 }
    if ($PSBoundParameters.ContainsKey('MtpDraftTokens') -and $activeDraftTokens -ne $MtpDraftTokens) {
        throw 'Stop Qwen4 before changing the MTP draft length.'
    }
    Write-Host "Qwen4 is already running at $url (context $activeSize)"
    return
}
if ($Stop) {
    Write-Host 'Qwen4 is already stopped.'
    return
}
foreach ($requiredFile in @($binary, $model, $ngram, $projector)) {
    if (!(Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
        throw "Qwen4 needs this file: $requiredFile"
    }
}

$reasoningMode = if ($ReasoningBudget -eq 0) { 'off' } else { 'on' }
$corsOrigins = 'localhost'
if ($config.EnableTunnel -and $config.PublicUrl) {
    $publicOrigin = ([uri]$config.PublicUrl).GetLeftPart([UriPartial]::Authority)
    $corsOrigins = "$url,http://localhost:$port,$publicOrigin"
}
$tempArg = $Temperature.ToString([Globalization.CultureInfo]::InvariantCulture)
$serverArgs = @(
    '-m', $model, '--ple', $ngram, '--mmproj', $projector, '--no-mmproj-offload',
    '--alias', $aliasName, '--host', '127.0.0.1', '--port', $port, '--cors-origins', $corsOrigins,
    '-c', $ContextSize, '-np', '1', '-fa', 'on',
    '--load-mode', 'mmap', '--lazy-mode', 'on', '--cache-ram', '0', '--jinja',
    '--reasoning', $reasoningMode, '--reasoning-budget', $ReasoningBudget,
    '--temp', $tempArg, '--top-k', '20', '--top-p', '0.95', '--min-p', '0.0'
)
if ($AutoFit) {
    $serverArgs += @('--fit', 'on', '--fit-target', '1536', '-b', '256', '-ub', '128')
} else {
    # RTX 5070 Ti 16 GiB: cache the active experts from the first 24 layers on the GPU.
    $serverArgs += @('--fit', 'off', '-ngl', '99', '-ncmoe', '24', '--moe-cache-mib', '3400',
        '-ctk', 'q8_0', '-ctv', 'q8_0', '-b', '1024', '-ub', '512')
}
if ($MtpDraftTokens -gt 0) {
    $serverArgs += @('--spec-type', 'draft-mtp', '--spec-draft-n-max', $MtpDraftTokens)
}
Write-Host "Qwen4 web UI: $url"
$previousKey = $env:LLAMA_API_KEY
try {
    if ($key) { $env:LLAMA_API_KEY = $key }
    & $binary @serverArgs
} finally {
    $env:LLAMA_API_KEY = $previousKey
}
exit $LASTEXITCODE
