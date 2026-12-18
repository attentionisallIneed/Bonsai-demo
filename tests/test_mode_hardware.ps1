# Windows PowerShell 5.1 / pwsh. Use -RequireGpu for this machine's NVIDIA sensors.
# Reads local counters only. No controller, running model or network required.
param([switch]$RequireGpu)
$ErrorActionPreference = 'Stop'
if (!('ModeConsole.HardwareMonitor' -as [type])) {
    Add-Type -Path (Join-Path $PSScriptRoot '..\scripts\ModeHardware.cs')
}

function Wait-HardwareSample($monitor, $previous) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    do {
        $sample = $monitor.Latest
        if ($sample -and (!$previous -or $sample.UtcTime -gt $previous.UtcTime)) { return $sample }
        Start-Sleep -Milliseconds 50
    } while ($clock.Elapsed.TotalSeconds -lt 8)
    throw 'Timed out waiting for hardware counters.'
}

$monitor = [ModeConsole.HardwareMonitor]::new()
try {
    if ($monitor.Latest) { throw 'Sample before Start.' }
    $monitor.Start()
    $monitor.Start()
    $first = Wait-HardwareSample $monitor
    $sample = Wait-HardwareSample $monitor $first
    if (!$sample.CpuName -or $sample.CoreCount -lt 1 -or $sample.ThreadCount -lt 1) {
        throw 'Missing processor details.'
    }
    if (!$sample.RamTotalMiB -or $sample.RamUsedMiB -le 0 -or $sample.RamUsedMiB -gt $sample.RamTotalMiB) {
        throw 'Invalid physical memory sample.'
    }
    if ($null -eq $sample.CpuPercent -or $sample.CpuPercent -lt 0 -or $sample.CpuPercent -gt 100) {
        throw 'Invalid processor utilization.'
    }
    if ($RequireGpu) {
        if (!$sample.GpuName -or $null -eq $sample.GpuPercent -or $sample.GpuPercent -lt 0 -or
            $sample.GpuPercent -gt 100 -or $null -eq $sample.PowerWatts -or $null -eq $sample.TemperatureC) {
            throw 'Invalid NVIDIA GPU sample.'
        }
        if (!$sample.VramTotalMiB -or $sample.VramUsedMiB -lt 0 -or $sample.VramFreeMiB -lt 0 -or
            ($sample.VramUsedMiB + $sample.VramFreeMiB) -gt $sample.VramTotalMiB) {
            throw 'Invalid VRAM sample.'
        }
    }
} finally {
    $monitor.Dispose()
}
$monitor.Dispose()
$monitor.Start()
$last = $monitor.Latest
Start-Sleep -Milliseconds 2200
if ($monitor.Latest -ne $last) { throw 'Monitor still sampling after disposal.' }
'Hardware monitor passed.'
