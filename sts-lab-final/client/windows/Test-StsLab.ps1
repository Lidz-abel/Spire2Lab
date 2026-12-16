[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$GameDir,
    [switch]$Offline,
    [string]$OutputFile
)
. (Join-Path $PSScriptRoot 'Bridge.Common.ps1')
$packageRoot = Split-Path $PSScriptRoot -Parent
$manifest = Read-VerifiedPackage $packageRoot
$assembly = Find-MatchingGame $GameDir $manifest.model.game_assembly_sha256
$config = Read-VerifiedInstallation $GameDir $manifest
$health = $null
if (-not $Offline) {
    # Explicitly bypass inherited proxies for the SSH loopback endpoint.
    $request = [Net.HttpWebRequest]::Create($config.endpoint.TrimEnd('/') + '/health')
    $request.Proxy = $null
    $request.Timeout = 10000
    $request.ReadWriteTimeout = 10000
    $response = $request.GetResponse()
    try {
        $reader = New-Object IO.StreamReader($response.GetResponseStream())
        try { $health = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
    } finally { $response.Dispose() }
    foreach ($key in @('protocol', 'game_version', 'checkpoint_sha256', 'game_assembly_sha256', 'vocab_sha256', 'aliases_sha256')) {
        if ($health.$key -ne $manifest.model.$key) { throw "Service/package identity mismatch: $key" }
    }
    if ($health.status -ne 'ready' -or $health.device -ne 'cpu' -or $health.obs_format -ne 29 -or
        $health.tier -ne 'fast') { throw 'Service is not the expected ready CPU policy service.' }
    if ($health.search_enabled -and
        ($health.search_budgets_ms.balanced -ne 2000 -or $health.search_budgets_ms.deep -ne 5000)) {
        throw 'The service reported incompatible thinking budgets.'
    }
}
$report = [PSCustomObject]@{ time = (Get-Date).ToUniversalTime().ToString('o'); installation_verified = $true;
    network_checked = (-not $Offline); game_assembly = $assembly; endpoint = $config.endpoint;
    model = $manifest.model; health = $health; live_game_execution = 'NOT TESTED' }
$json = $report | ConvertTo-Json -Depth 8
if ($OutputFile) {
    if (Test-Path -LiteralPath $OutputFile) { throw 'OutputFile already exists; choose a new evidence filename.' }
    [IO.File]::WriteAllText([IO.Path]::GetFullPath($OutputFile), $json, (New-Object Text.UTF8Encoding($false)))
}
$json
