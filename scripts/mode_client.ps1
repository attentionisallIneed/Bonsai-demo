# Shared local client. Callers must dispose $client after they finish polling.
Add-Type -AssemblyName System.Net.Http
$tokenPath = Join-Path $env:LOCALAPPDATA 'QwenModeControl\control.token'
$baseUrl = 'http://127.0.0.1:17863/control/v1'
$handler = [Net.Http.HttpClientHandler]::new()
$handler.UseProxy = $false
$handler.AllowAutoRedirect = $false
$handler.UseCookies = $false
$client = [Net.Http.HttpClient]::new($handler)
$client.Timeout = [TimeSpan]::FromSeconds(8)
$client.MaxResponseContentBufferSize = 1048576

function Start-ModeRequest($body) {
    $token = [IO.File]::ReadAllText($tokenPath).Trim()
    if (!$token) { throw '本地控制凭据为空。' }
    $request = if ($body) {
        [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Post, "$baseUrl/transitions")
    } else {
        [Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::Get, "$baseUrl/status")
    }
    try {
        $request.Headers.Authorization = [Net.Http.Headers.AuthenticationHeaderValue]::new('Bearer', $token)
        if ($body) {
            $request.Headers.Add('Idempotency-Key', [guid]::NewGuid().ToString())
            $request.Content = [Net.Http.StringContent]::new(
                ($body | ConvertTo-Json -Compress), [Text.Encoding]::UTF8, 'application/json')
        }
        return @{ Task = $client.SendAsync($request); Request = $request }
    } catch {
        $request.Dispose()
        throw '无法向本地控制服务发送请求。'
    }
}

function Receive-ModeResult($pending) {
    $response = $null
    try {
        try {
            $response = $pending.Task.GetAwaiter().GetResult()
            $bytes = $response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
            $result = [Text.Encoding]::UTF8.GetString($bytes) | ConvertFrom-Json
        } catch {
            throw '未收到有效回执，请刷新并核对实际模式。'
        }
        if (!$response.IsSuccessStatusCode) {
            $reason = if ($result.error.message) { $result.error.message } else { '控制服务拒绝了请求。' }
            throw ("{0}  {1}" -f $reason, $result.error.code)
        }
        if ($pending.Request.Method.Method -eq 'GET') {
            if ($null -eq $result.state_version -or !$result.actual_mode) { throw '状态不完整，暂时无法切换。' }
        } elseif (!$result.transition_id) {
            throw '缺少切换编号，请刷新并核对实际模式。'
        }
        return $result
    } finally {
        if ($response) { $response.Dispose() }
        $pending.Request.Dispose()
    }
}

function New-ModeTransition($mode, $status) {
    $body = @{ desired_mode = $mode; state_version = $status.state_version }
    if ($status.gateway_epoch) { $body.gateway_epoch = $status.gateway_epoch }
    return $body
}
