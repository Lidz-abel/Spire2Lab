Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-LowerHash([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Assert-LoopbackEndpoint([string]$Endpoint) {
    $uri = $null
    if (-not [Uri]::TryCreate($Endpoint, [UriKind]::Absolute, [ref]$uri) -or
        $uri.Scheme -ne 'http' -or -not $uri.IsLoopback -or
        $uri.Host -notin @('localhost', '127.0.0.1', '[::1]', '::1') -or
        $uri.UserInfo -ne '' -or $uri.Query -ne '' -or $uri.Fragment -ne '' -or
        $uri.AbsolutePath -ne '/') {
        throw 'Endpoint must be a loopback HTTP address, such as http://127.0.0.1:8770.'
    }
    return $uri
}

function Read-VerifiedPackage([string]$PackageRoot) {
    $manifest = Get-Content -LiteralPath (Join-Path $PackageRoot 'manifest.json') -Raw | ConvertFrom-Json
    if ($manifest.package_schema -ne 2) { throw 'Unsupported package manifest.' }
    $root = [IO.Path]::GetFullPath($PackageRoot).TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    foreach ($entry in $manifest.package_files.PSObject.Properties) {
        $path = [IO.Path]::GetFullPath((Join-Path $PackageRoot $entry.Name))
        if (-not $path.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { throw 'Invalid package path.' }
        if (-not (Test-Path -LiteralPath $path -PathType Leaf) -or (Get-LowerHash $path) -ne $entry.Value) {
            throw "Package file missing or changed: $($entry.Name)"
        }
    }
    return $manifest
}

function Find-MatchingGame([string]$GameDir, [string]$ExpectedHash) {
    if (-not (Test-Path -LiteralPath $GameDir -PathType Container)) { throw 'GameDir is not a directory.' }
    $assemblies = @(Get-ChildItem -LiteralPath $GameDir -File -Recurse -Filter 'sts2.dll' |
        Where-Object { $_.FullName -notmatch '[\\/](mods|mods-backups)[\\/]' })
    if ($assemblies.Count -ne 1) { throw "Expected exactly one game sts2.dll; found $($assemblies.Count). Point GameDir at the game installation." }
    if ((Get-LowerHash $assemblies[0].FullName) -ne $ExpectedHash) { throw 'Game assembly mismatch: the pinned v0.114.0 build is required.' }
    return $assemblies[0].FullName
}

function Read-VerifiedInstallation([string]$GameDir, $Manifest) {
    $mod = Join-Path $GameDir 'mods\StsLabMod'
    foreach ($entry in $Manifest.files.PSObject.Properties) {
        if ($entry.Name -eq 'bridge-config.json') { continue } # Local tunnel port may be changed.
        $path = Join-Path $mod $entry.Name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf) -or (Get-LowerHash $path) -ne $entry.Value) {
            throw "Installed Mod file missing or changed: $($entry.Name)"
        }
    }
    $config = Get-Content -LiteralPath (Join-Path $mod 'bridge-config.json') -Raw | ConvertFrom-Json
    foreach ($key in @('game_assembly_sha256', 'checkpoint_sha256', 'vocab_sha256', 'aliases_sha256')) {
        if ($config.$key -ne $Manifest.model.$key) { throw "Installed configuration mismatch: $key" }
    }
    if ($config.no_downside_relics_sha256 -ne $Manifest.files.'no_downside_relics.txt') {
        throw 'Installed default-relic catalog identity mismatch.'
    }
    $null = Assert-LoopbackEndpoint $config.endpoint
    return $config
}
