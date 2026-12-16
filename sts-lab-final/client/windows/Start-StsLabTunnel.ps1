[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$SshDestination,
    [ValidateRange(1, 65535)][int]$LocalPort = 8770,
    [ValidateRange(1, 65535)][int]$SshPort = 22
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($SshDestination.StartsWith('-') -or $SshDestination -match '\s') { throw 'Use one SSH destination such as user@host.' }
$null = Get-Command ssh -ErrorAction Stop
Write-Host "Keep this window open. Forwarding 127.0.0.1:$LocalPort to server CPU inference on 127.0.0.1:8770."
& ssh -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -N -p $SshPort -L "127.0.0.1:${LocalPort}:127.0.0.1:8770" $SshDestination
if ($LASTEXITCODE -ne 0) { throw "SSH tunnel exited with status $LASTEXITCODE." }
