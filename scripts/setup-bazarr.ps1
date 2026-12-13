# Configures Bazarr: subtitle languages, providers, and the Radarr and Sonarr connections.
# Keys and logins are read from the nearest .env file. Existing Bazarr settings are kept.
#
#   powershell -ExecutionPolicy Bypass -File scripts\setup-bazarr.ps1 -WhatIf          # preview only
#   powershell -ExecutionPolicy Bypass -File scripts\setup-bazarr.ps1                  # apply
#   powershell -ExecutionPolicy Bypass -File scripts\setup-bazarr.ps1 -Languages vi    # Vietnamese only
#
# Required in .env:  BAZARR_KEY, RADARR_KEY, SONARR_KEY
# Optional in .env:  OPENSUBTITLES_USERNAME and OPENSUBTITLES_PASSWORD, SUBDL_KEY, SUBSOURCE_KEY,
#                    ADDIC7ED_USERNAME and ADDIC7ED_PASSWORD
# A provider is only added when its login or key is filled in (for account-based providers),
# while free/no-auth providers are checked against Bazarr's available providers if supported.

[CmdletBinding(SupportsShouldProcess)]
param(
    # Two-letter codes, most wanted first. Later languages are fallbacks.
    [string[]]$Languages = @("vi", "en"),
    [string]$BaseUrl = "http://localhost:6767",
    [string]$EnvFile,
    # Các provider miễn phí / không bắt buộc API key hoặc login
    [string[]]$FreeProviders = @("podnapisi", "yifysubtitles", "gestdown", "jimaku", "kitsunekko")
)

$ErrorActionPreference = "Stop"
$ProfileName = "Auto subtitles"

# "-File" passes "vi,en" as one string, so split it here.
$Languages = @($Languages | ForEach-Object { $_ -split "," } | ForEach-Object { $_.Trim().ToLower() } | Where-Object { $_ } | Select-Object -Unique)
if (-not $Languages) { throw "Give at least one language, for example -Languages vi,en" }

$FreeProviders = @($FreeProviders | ForEach-Object { $_ -split "," } | ForEach-Object { $_.Trim().ToLower() } | Where-Object { $_ } | Select-Object -Unique)

# --- Read .env ---------------------------------------------------------------
if (-not $EnvFile) {
    $dir = $PSScriptRoot
    while ($dir -and -not (Test-Path -LiteralPath (Join-Path $dir ".env") -PathType Leaf)) {
        $dir = Split-Path $dir -Parent
    }
    if (-not $dir) { throw "No .env file found in $PSScriptRoot or its parent folders." }
    $EnvFile = Join-Path $dir ".env"
}
Write-Host "Using $EnvFile"

$config = @{}
foreach ($line in Get-Content -LiteralPath $EnvFile -Encoding UTF8) {
    if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') {
        $name = $Matches[1]
        $value = $Matches[2].Trim()
        if ($value -match '^"(.*)"$' -or $value -match "^'(.*)'$") { $value = $Matches[1] }
        $config[$name] = $value
    }
}
foreach ($name in "BAZARR_KEY", "RADARR_KEY", "SONARR_KEY") {
    if (-not $config[$name]) { throw "$name is missing or empty in $EnvFile" }
}

# --- Bazarr API --------------------------------------------------------------
function Invoke-Bazarr($Method, $Path, $Form) {
    $request = @{
        Uri        = "$BaseUrl/api/$Path"
        Method     = $Method
        Headers    = @{ "X-API-KEY" = $config.BAZARR_KEY }
        TimeoutSec = 120
    }
    if ($Form) {
        # A list becomes one form field per item, which is how Bazarr expects it.
        $pairs = foreach ($key in $Form.Keys) {
            foreach ($item in @($Form[$key])) {
                [Uri]::EscapeDataString($key) + "=" + [Uri]::EscapeDataString([string]$item)
            }
        }
        $request.Body = $pairs -join "&"
        $request.ContentType = "application/x-www-form-urlencoded"
    }
    try {
        Invoke-RestMethod @request
    }
    catch {
        $detail = $_.ErrorDetails.Message
        if (-not $detail) { $detail = $_.Exception.Message }
        throw "Bazarr request '$Method $Path' failed: $detail"
    }
}

$settings = Invoke-Bazarr Get "system/settings"
$allLanguages = Invoke-Bazarr Get "system/languages"
$existingProfiles = Invoke-Bazarr Get "system/languages/profiles"
$profiles = @($existingProfiles | Where-Object { $_ })

# --- Languages ---------------------------------------------------------------
$languageNames = foreach ($code in $Languages) {
    $match = $allLanguages | Where-Object { $_.code2 -eq $code } | Select-Object -First 1
    if (-not $match) { throw "Bazarr does not know the language code '$code'." }
    $match.name
}
$enabledLanguages = @(@($allLanguages | Where-Object { $_.enabled } | ForEach-Object { $_.code2 }) + $Languages | Select-Object -Unique)

$id = 0
$items = @(foreach ($code in $Languages) {
    $id++
    @{ id = $id; language = $code; hi = "False"; forced = "False"; audio_exclude = "False"; audio_only_include = "False" }
})

# Update our own profile if it exists, and leave every other profile alone.
$current = $profiles | Where-Object { $_.name -eq $ProfileName } | Select-Object -First 1
if ($current) {
    $profileId = [int]$current.profileId
}
else {
    $profileId = 1 + [int]($profiles | ForEach-Object { $_.profileId } | Measure-Object -Maximum).Maximum
}
$newProfile = @{
    profileId      = $profileId
    name           = $ProfileName
    items          = $items
    cutoff         = 1          # stop looking once the first language is found
    mustContain    = @()
    mustNotContain = @()
    originalFormat = $null
    tag            = $null
}
$allProfiles = @($profiles | Where-Object { $_.name -ne $ProfileName }) + $newProfile

# --- Providers ---------------------------------------------------------------
$providerSettings = @{}
$newProviders = @()

# Kiểm tra danh sách provider có sẵn trong Bazarr (nếu endpoint hỗ trợ)
$validProviderIds = @()
try {
    $availableProviders = Invoke-Bazarr Get "providers"
    $validProviderIds = @($availableProviders | ForEach-Object {
        if ($_.id) { ([string]$_.id).ToLower() }
        elseif ($_.name) { ([string]$_.name).ToLower() }
    } | Where-Object { $_ })
}
catch {
    $validProviderIds = @()
}

foreach ($freeId in $FreeProviders) {
    if (-not $validProviderIds -or ($validProviderIds -contains $freeId)) {
        $newProviders += $freeId
    }
    else {
        Write-Warning "Free provider '$freeId' is not available in this Bazarr build; skipping."
    }
}

if ($config.OPENSUBTITLES_USERNAME -and $config.OPENSUBTITLES_PASSWORD) {
    $newProviders += "opensubtitlescom"
    $providerSettings["settings-opensubtitlescom-username"] = $config.OPENSUBTITLES_USERNAME
    $providerSettings["settings-opensubtitlescom-password"] = $config.OPENSUBTITLES_PASSWORD
}
if ($config.SUBDL_KEY) {
    $newProviders += "subdl"
    $providerSettings["settings-subdl-api_key"] = $config.SUBDL_KEY
}
if ($config.SUBSOURCE_KEY) {
    $newProviders += "subsource"
    $providerSettings["settings-subsource-apikey"] = $config.SUBSOURCE_KEY
}
if ($config.ADDIC7ED_USERNAME -and $config.ADDIC7ED_PASSWORD) {
    $newProviders += "addic7ed"
    $providerSettings["settings-addic7ed-username"] = $config.ADDIC7ED_USERNAME
    $providerSettings["settings-addic7ed-password"] = $config.ADDIC7ED_PASSWORD
}

$newProviders = @($newProviders | Select-Object -Unique)
$providers = @(@($settings.general.enabled_providers) + $newProviders | Where-Object { $_ } | Select-Object -Unique)

# --- Apply -------------------------------------------------------------------
Write-Host "Languages: $($languageNames -join ', then ')"
if ($providers) { Write-Host "Providers: $($providers -join ', ')" }
else { Write-Warning "No providers. Add a login or key to .env (see the top of this script), then run it again." }

if (-not $PSCmdlet.ShouldProcess($BaseUrl, "Save languages, providers and the Radarr and Sonarr connections")) { return }

# Languages go first, so movies and shows get the default profile on their first sync.
$form = @{
    "languages-enabled"                      = $enabledLanguages
    "languages-profiles"                     = ConvertTo-Json -InputObject $allProfiles -Depth 10 -Compress
    "settings-general-movie_default_enabled" = "true"
    "settings-general-movie_default_profile" = $profileId
    "settings-general-serie_default_enabled" = "true"
    "settings-general-serie_default_profile" = $profileId
}
if ($newProviders) {
    $form["settings-general-enabled_providers"] = $providers
    foreach ($key in $providerSettings.Keys) { $form[$key] = $providerSettings[$key] }
}
Invoke-Bazarr Post "system/settings" $form | Out-Null

Invoke-Bazarr Post "system/settings" @{
    "settings-radarr-ip"          = "radarr"
    "settings-radarr-port"        = 7878
    "settings-radarr-base_url"    = "/"
    "settings-radarr-ssl"         = "false"
    "settings-radarr-apikey"      = $config.RADARR_KEY
    "settings-general-use_radarr" = "true"
    "settings-sonarr-ip"          = "sonarr"
    "settings-sonarr-port"        = 8989
    "settings-sonarr-base_url"    = "/"
    "settings-sonarr-ssl"         = "false"
    "settings-sonarr-apikey"      = $config.SONARR_KEY
    "settings-general-use_sonarr" = "true"
} | Out-Null
Write-Host "Settings saved." -ForegroundColor Green

# --- Check -------------------------------------------------------------------
# Bazarr only reports a version number once it has really reached the app.
foreach ($attempt in 1..10) {
    $status = (Invoke-Bazarr Get "system/status").data
    if ($status.radarr_version -match '^\d' -and $status.sonarr_version -match '^\d') { break }
    Start-Sleep -Seconds 3
}
foreach ($app in "radarr", "sonarr") {
    $version = $status."${app}_version"
    if ($version -match '^\d') { Write-Host "Connected to $app $version" -ForegroundColor Green }
    else { Write-Warning "Bazarr can't reach $app yet. Check its key in .env and that it is running." }
}