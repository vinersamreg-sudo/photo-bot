param(
    [Parameter(Mandatory)][string]$Destination,
    [Parameter(Mandatory)][string]$IdentityFile,
    [Parameter(Mandatory)][string]$JumpHost,
    [ValidateRange(1024,65535)][int]$LocalPort = 8092
)
$ErrorActionPreference = 'Stop'
if ($Destination -notmatch '^[a-zA-Z0-9_.-]+@[a-zA-Z0-9][a-zA-Z0-9.-]*$' -or
    $JumpHost -notmatch '^[a-zA-Z0-9_.-]+@[a-zA-Z0-9][a-zA-Z0-9.-]*$' -or
    $Destination.Split('@')[-1] -eq $JumpHost.Split('@')[-1]) { throw 'Specify distinct user@host targets (RU destination, SSH jump).' }
$key = (Resolve-Path -LiteralPath $IdentityFile).Path
Write-Host "Admin Journal: http://127.0.0.1:$LocalPort/ (after SSH connects; Ctrl+C to close)."
& "$env:SystemRoot\System32\OpenSSH\ssh.exe" -N -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -L "127.0.0.1:${LocalPort}:127.0.0.1:8092" -J $JumpHost -i $key $Destination
exit $LASTEXITCODE
