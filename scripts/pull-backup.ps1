<#
Copies the server's newest settings backup (scripts/backup-config.py) to this PC and keeps the last 14.

    .\scripts\pull-backup.ps1             copy it now
    .\scripts\pull-backup.ps1 -Install    copy it every day at 05:00, or when the PC is next on

Uses VPS_SSH and VPS_SSH_PORT from .env. The backups contain passwords, so keep the folder private.
#>
param(
    [string]$Folder = (Join-Path $env:USERPROFILE 'media-stack-backups'),
    [switch]$Install
)
$ErrorActionPreference = 'Stop'

if ($Install) {
    $arguments = "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Folder `"$Folder`""
    $action = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -Daily -At '05:00'
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)
    Register-ScheduledTask -TaskName 'media-stack backup' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-Host 'The backup will be copied every day at 05:00, or when the PC is next on.'
    return
}

$values = @{}
foreach ($line in Get-Content (Join-Path $PSScriptRoot '..\.env')) {
    if ($line -match '^(VPS_SSH|VPS_SSH_PORT)=(.+)$') { $values[$Matches[1]] = $Matches[2].Trim() }
}
$server = $values['VPS_SSH']
$port = $values['VPS_SSH_PORT']
if (-not $server) { throw 'Set VPS_SSH in .env.' }
if (-not $port) { $port = '22' }
$options = '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=20'

$newest = ssh @options -p $port $server 'ls -1 /root/media-stack-backups/media-stack-*.tar.gz | tail -1'
if ($LASTEXITCODE -ne 0 -or -not $newest) { throw 'No backup found on the server.' }
New-Item -ItemType Directory -Force $Folder | Out-Null
$target = Join-Path $Folder ($newest -split '/')[-1]
if (Test-Path $target) { Write-Host "Already here: $target"; return }
# Copied under another name first, so that a broken copy never looks like a backup.
scp -q @options -P $port "${server}:$newest" "$target.partial"
if ($LASTEXITCODE -ne 0) { throw 'Copying the backup failed.' }
Move-Item "$target.partial" $target
Get-ChildItem $Folder -Filter 'media-stack-*.tar.gz' | Sort-Object Name -Descending | Select-Object -Skip 14 | Remove-Item
Write-Host "Saved $target"
