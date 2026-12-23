# Compact, non-interactive entry point for local render workflows.
[CmdletBinding()]
param(
    [Parameter(Position=0)]
    [ValidateSet('status','video','image','llm','music','idle')]
    [string]$Mode = 'status',
    [ValidateRange(0,86400)][int]$WaitSeconds = 1800,
    [ValidateSet('Original','Uncensored')][string]$Variant
)
$ErrorActionPreference = 'Stop'
if ([Console]::IsOutputRedirected) { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) }
. (Join-Path $PSScriptRoot 'scripts\mode_client.ps1')
. (Join-Path $PSScriptRoot 'scripts\mode_agent.ps1')
try {
    & (Join-Path $PSScriptRoot 'scripts\start_mode_control.ps1')
    $result = Invoke-AgentMode $Mode -variant $Variant -waitSeconds $WaitSeconds
    $result | ConvertTo-Json -Depth 5 -Compress
} catch {
    [ordered]@{ ok=$false; error=$_.Exception.Message } | ConvertTo-Json -Compress
    exit 1
} finally {
    $client.Dispose()
}
