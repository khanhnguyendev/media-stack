[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$BaseUrl = "http://localhost:9696",
    [string[]]$IndexerNames = @(
        "Knaben",
        "Magnet Cat",
        "nekoBT",
        "NoName Club",
        "Nyaa.si",
        "The Pirate Bay",
        "RuTor",
        "SubsPlease",
        "TorrentDownload",
        "YTS"
    ),
    [switch]$SkipTest
)

$ErrorActionPreference = "Stop"

# Look for .env next to this script, then in each parent folder.
$dir = $PSScriptRoot
while ($dir -and -not (Test-Path -LiteralPath (Join-Path $dir ".env") -PathType Leaf)) {
    $dir = Split-Path $dir -Parent
}
if (-not $dir) { throw "No .env file found in $PSScriptRoot or its parent folders." }
$envPath = Join-Path $dir ".env"
Write-Host "Using $envPath"

$line = Get-Content -LiteralPath $envPath | Where-Object { $_ -match '^\s*PROWLARR_KEY\s*=' } | Select-Object -Last 1
$apiKey = ($line -replace '^\s*PROWLARR_KEY\s*=', '').Trim().Trim('"', "'")
if (-not $apiKey) { throw "PROWLARR_KEY is missing or empty in $envPath" }

function Invoke-Prowlarr($Method, $Path, $Body) {
    $request = @{
        Uri     = "$BaseUrl/api/v1/$Path"
        Method  = $Method
        Headers = @{ "X-Api-Key" = $apiKey }
    }
    if ($null -ne $Body) {
        $json = $Body | ConvertTo-Json -Depth 20
        $request.Body = [Text.Encoding]::UTF8.GetBytes($json)
        $request.ContentType = "application/json"
    }
    try {
        Invoke-RestMethod @request
    }
    catch {
        $detail = $_.ErrorDetails.Message
        if (-not $detail) { $detail = $_.Exception.Message }
        throw "Prowlarr request '$Method $Path' failed: $detail"
    }
}

$existing = Invoke-Prowlarr Get "indexer"
$existingNames = @{}
foreach ($item in $existing) {
    if ($item.name) {
        $existingNames[$item.name.ToLower()] = $true
    }
}

$schemas = Invoke-Prowlarr Get "indexer/schema"
$profiles = Invoke-Prowlarr Get "appprofile"
$defaultProfileId = ($profiles | Select-Object -First 1).id

foreach ($name in $IndexerNames) {
    $keyLower = $name.ToLower()

    if ($existingNames.ContainsKey($keyLower)) {
        Write-Host "'$name' is already in Prowlarr." -ForegroundColor Yellow
        continue
    }

    $schema = $schemas | Where-Object {
        ($_.name -and $_.name.ToLower() -eq $keyLower) -or
        ($_.implementationName -and $_.implementationName.ToLower() -eq $keyLower)
    } | Select-Object -First 1

    if (-not $schema) {
        Write-Host "[WARN] This Prowlarr version does not offer '$name'." -ForegroundColor Red
        continue
    }

    # Clone schema object để tránh làm biến đổi schema gốc cho các lần sau
    $indexer = $schema | ConvertTo-Json -Depth 20 | ConvertFrom-Json
    $indexer.name = $schema.name
    $indexer.enable = $true
    $indexer.priority = 25
    if ($indexer.PSObject.Properties.Name -contains "appProfileId") {
        $indexer.appProfileId = $defaultProfileId
    }

    if (-not $SkipTest) {
        Write-Host "Testing '$($indexer.name)'..."
        try {
            Invoke-Prowlarr Post "indexer/test" $indexer | Out-Null
            Write-Host "Test passed for '$($indexer.name)'." -ForegroundColor Green
        }
        catch {
            Write-Host "[WARN] Test failed for '$($indexer.name)': $($_.Exception.Message)" -ForegroundColor Yellow
            continue
        }
    }

    if ($PSCmdlet.ShouldProcess("Prowlarr", "Add '$($indexer.name)'")) {
        try {
            $created = Invoke-Prowlarr Post "indexer" $indexer
            Write-Host "Added '$($created.name)' (ID $($created.id)). Prowlarr will sync it to Radarr and Sonarr." -ForegroundColor Green
            $existingNames[$created.name.ToLower()] = $true
        }
        catch {
            Write-Host "[ERR] Failed to add '$($indexer.name)': $($_.Exception.Message)" -ForegroundColor Red
        }
    }
}