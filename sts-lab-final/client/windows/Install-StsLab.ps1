[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$GameDir,
    [string]$Endpoint = 'http://127.0.0.1:8770'
)
. (Join-Path $PSScriptRoot 'Bridge.Common.ps1')
$packageRoot = Split-Path $PSScriptRoot -Parent
$manifest = Read-VerifiedPackage $packageRoot
$null = Assert-LoopbackEndpoint $Endpoint
$null = Find-MatchingGame $GameDir $manifest.model.game_assembly_sha256
$destination = Join-Path $GameDir 'mods\StsLabMod'
$backup = $null
if ($PSCmdlet.ShouldProcess($destination, 'Install verified STS Lab Mod; back up any existing installation')) {
    if (Test-Path -LiteralPath $destination) {
        $backupRoot = Join-Path $GameDir 'mods-backups'
        $null = New-Item -ItemType Directory -Path $backupRoot -Force
        $backup = Join-Path $backupRoot ('StsLabMod-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
        Move-Item -LiteralPath $destination -Destination $backup
    }
    $null = New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force
    Copy-Item -LiteralPath (Join-Path $packageRoot 'StsLabMod') -Destination $destination -Recurse
    $configPath = Join-Path $destination 'bridge-config.json'
    $config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
    $config.endpoint = $Endpoint.TrimEnd('/')
    # Write UTF-8 without BOM for System.Text.Json on all supported PowerShell versions.
    [IO.File]::WriteAllText($configPath, ($config | ConvertTo-Json), (New-Object Text.UTF8Encoding($false)))
    $null = Read-VerifiedInstallation $GameDir $manifest
    [PSCustomObject]@{ installed = $destination; previous_installation = $backup; endpoint = $config.endpoint; live_acceptance = 'PENDING' } | ConvertTo-Json
}
