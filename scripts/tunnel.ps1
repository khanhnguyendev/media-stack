# Opens an SSH tunnel to the admin pages on a server. Press Ctrl+C to close it.
# The server comes from -Server and -SshPort, or from VPS_SSH and VPS_SSH_PORT in .env.
param(
    [string]$Server,
    [int]$SshPort
)
$ErrorActionPreference = 'Stop'

$envFile = Join-Path (Split-Path $PSScriptRoot -Parent) '.env'
function Get-EnvValue($name) {
    if (Test-Path $envFile) {
        $line = Get-Content $envFile | Where-Object { $_ -match "^$name=(.*)$" } | Select-Object -Last 1
        if ($line) { return ($line -split '=', 2)[1].Trim() }
    }
}

if (-not $Server) { $Server = Get-EnvValue 'VPS_SSH' }
if (-not $SshPort) { $SshPort = Get-EnvValue 'VPS_SSH_PORT' }
if (-not $SshPort) { $SshPort = 22 }
if (-not $Server) {
    Write-Host 'Add VPS_SSH=user@server-ip to .env, or run: scripts\tunnel.cmd -Server user@server-ip -SshPort 22'
    exit 1
}

$busy = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $_.LocalPort })
$apps = [ordered]@{ Homepage = 3000; Radarr = 7878; Sonarr = 8989; Prowlarr = 9696; Bazarr = 6767; qBittorrent = 5080 }
$sshArgs = @('-N', '-p', $SshPort, '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=30')

Write-Host "Tunnel to $Server. Keep this window open and use these addresses:"
foreach ($app in $apps.Keys) {
    $port = $apps[$app]
    $local = $port
    $bind = 'localhost'
    if ($busy -contains $port) {
        # A stack running on this PC already uses the port.
        if ($app -eq 'qBittorrent') {
            # qBittorrent refuses a different port number, so use another local address.
            $bind = '127.0.0.2'
        } else {
            while ($busy -contains $local) { $local += 10000 }
        }
    }
    $listen = if ($bind -eq 'localhost') { "$local" } else { "${bind}:$local" }
    $sshArgs += @('-L', "${listen}:localhost:$port")
    Write-Host ("  {0,-12} http://{1}:{2}" -f $app, $bind, $local)
}

& ssh @sshArgs $Server
exit $LASTEXITCODE
