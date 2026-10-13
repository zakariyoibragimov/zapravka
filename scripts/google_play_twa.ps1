param(
  [ValidateSet('check', 'init', 'build')]
  [string]$Action = 'check',

  [string]$BaseUrl = '',

  [string]$ProjectDir = 'android-twa',

  [switch]$AllowInsecureLocal
)

$ErrorActionPreference = 'Stop'

function Read-EnvFile {
  param([string]$Path)

  $result = @{}
  if (-not (Test-Path $Path)) {
    return $result
  }

  foreach ($line in Get-Content $Path) {
    $trimmed = $line.Trim()
    if (-not $trimmed -or $trimmed.StartsWith('#')) {
      continue
    }
    $parts = $trimmed.Split('=', 2)
    if ($parts.Count -ne 2) {
      continue
    }
    $result[$parts[0].Trim()] = $parts[1].Trim()
  }

  return $result
}

function Require-Command {
  param(
    [string]$Name,
    [string]$InstallHint
  )

  $command = Get-Command $Name -ErrorAction SilentlyContinue
  if ($null -eq $command) {
    throw "$Name not found. $InstallHint"
  }
  return $command
}

function Get-ResponseJson {
  param([string]$Url)

  $response = Invoke-WebRequest -Uri $Url -UseBasicParsing
  return $response.Content | ConvertFrom-Json
}

function Get-BaseUrl {
  param([hashtable]$EnvMap, [string]$BaseUrlOverride)

  if ($BaseUrlOverride) {
    return $BaseUrlOverride.TrimEnd('/')
  }

  if ($EnvMap.ContainsKey('PUBLIC_APP_URL') -and $EnvMap.PUBLIC_APP_URL) {
    return $EnvMap.PUBLIC_APP_URL.TrimEnd('/')
  }

  return ''
}

function Test-PublicHttpsUrl {
  param([string]$Url)

  if (-not $Url) {
    return $false
  }

  if (-not $Url.StartsWith('https://')) {
    return $false
  }

  if ($Url -match 'localhost|127\.0\.0\.1') {
    return $false
  }

  return $true
}

function Test-LocalUrl {
  param([System.Uri]$Uri)

  return @('localhost', '127.0.0.1', '::1').Contains($Uri.Host)
}

function Test-DnsResolvable {
  param([string]$HostName)

  try {
    $null = Resolve-DnsName -Name $HostName -ErrorAction Stop
    return $true
  }
  catch {
    return $false
  }
}

$repoRoot = Split-Path -Parent $PSScriptRoot
$envMap = Read-EnvFile -Path (Join-Path $repoRoot '.env')
$resolvedBaseUrl = Get-BaseUrl -EnvMap $envMap -BaseUrlOverride $BaseUrl
$manifestUrl = if ($resolvedBaseUrl) { "$resolvedBaseUrl/manifest.webmanifest" } else { '' }
$privacyUrl = if ($resolvedBaseUrl) { "$resolvedBaseUrl/privacy" } else { '' }
$assetLinksUrl = if ($resolvedBaseUrl) { "$resolvedBaseUrl/.well-known/assetlinks.json" } else { '' }

if (-not $resolvedBaseUrl) {
  throw 'Set PUBLIC_APP_URL in .env or pass -BaseUrl.'
}

$baseUri = [System.Uri]$resolvedBaseUrl
if ((-not (Test-LocalUrl -Uri $baseUri)) -and (-not (Test-DnsResolvable -HostName $baseUri.Host))) {
  Write-Warning "DNS lookup failed for host: $($baseUri.Host). The environment may not be able to resolve public DNS; continuing with direct HTTP checks."
}

Write-Host "Base URL: $resolvedBaseUrl"
Write-Host "Action: $Action"

try {
  $manifest = Get-ResponseJson -Url $manifestUrl
} catch {
  throw "Cannot load manifest: $manifestUrl. Check HTTPS certificate, TLS settings, reverse proxy, and route availability."
}

try {
  $privacyResponse = Invoke-WebRequest -Uri $privacyUrl -UseBasicParsing
} catch {
  throw "Cannot open privacy policy: $privacyUrl"
}

try {
  $assetLinks = Get-ResponseJson -Url $assetLinksUrl
} catch {
  throw "Cannot load assetlinks: $assetLinksUrl"
}

if ($manifest.start_url -ne '/mobile') {
  throw "Manifest start_url must be /mobile, got: $($manifest.start_url)"
}

if ($manifest.display -ne 'standalone') {
  throw "Manifest display must be standalone, got: $($manifest.display)"
}

if (-not $manifest.icons -or $manifest.icons.Count -lt 1) {
  throw 'Manifest has no app icons.'
}

if ($privacyResponse.StatusCode -ne 200) {
  throw "Privacy policy returned status $($privacyResponse.StatusCode)"
}

$packageName = if ($envMap.ContainsKey('ANDROID_APP_PACKAGE')) { $envMap.ANDROID_APP_PACKAGE } else { '' }
$fingerprints = if ($envMap.ContainsKey('ANDROID_SHA256_CERT_FINGERPRINTS')) { $envMap.ANDROID_SHA256_CERT_FINGERPRINTS } else { '' }

Write-Host "Manifest OK: $manifestUrl"
Write-Host "Privacy OK: $privacyUrl"
Write-Host "AssetLinks entries: $($assetLinks.Count)"
Write-Host "Android package: $packageName"

if ($Action -eq 'check') {
  if (-not (Test-PublicHttpsUrl -Url $resolvedBaseUrl)) {
    Write-Warning 'Real Play release requires a public HTTPS URL, not localhost/http.'
  }
  if (-not $packageName) {
    Write-Warning 'ANDROID_APP_PACKAGE is empty.'
  }
  if (-not $fingerprints) {
    Write-Warning 'ANDROID_SHA256_CERT_FINGERPRINTS is empty. TWA validation is incomplete until signing key is configured.'
  }
  Write-Host 'PWA/TWA readiness check completed.'
  exit 0
}

$isPublicHttps = Test-PublicHttpsUrl -Url $resolvedBaseUrl
$isLocalUrl = Test-LocalUrl -Uri $baseUri

if (-not $isPublicHttps) {
  if (-not ($AllowInsecureLocal -and $isLocalUrl)) {
    throw 'init/build require a public HTTPS URL in PUBLIC_APP_URL. For local dry-run use -AllowInsecureLocal with localhost/127.0.0.1.'
  }
  Write-Warning 'Running init/build in local insecure mode. Output is for dry-run only and not Play-publishable.'
}

if (-not $packageName) {
  throw 'Set ANDROID_APP_PACKAGE in .env before TWA init/build.'
}

Require-Command -Name 'npm' -InstallHint 'Install Node.js with npm.' | Out-Null
Require-Command -Name 'bubblewrap' -InstallHint 'Install Bubblewrap: npm install -g @bubblewrap/cli' | Out-Null

$projectPath = Join-Path $repoRoot $ProjectDir
$dangerousProjectDirs = @('.', '.\\', '/', 'app', '.\\app')
if ($dangerousProjectDirs -contains $ProjectDir.ToLowerInvariant()) {
  throw "Unsafe -ProjectDir '$ProjectDir'. Use a dedicated folder like 'android-twa-local' to avoid overwriting backend files."
}
if (-not (Test-Path $projectPath)) {
  New-Item -ItemType Directory -Path $projectPath | Out-Null
}

Push-Location $projectPath
try {
  $hasFiles = (Get-ChildItem -Force | Measure-Object).Count -gt 0

  if ($Action -eq 'init') {
    if ($hasFiles) {
      throw "Folder $ProjectDir is not empty. Clean it or pass another -ProjectDir."
    }

    Write-Host 'Starting bubblewrap init. Bubblewrap may ask questions about Android SDK/JDK and signing.'
    bubblewrap init --manifest=$manifestUrl
    Write-Host "Android TWA project initialized in $projectPath"
  }

  if ($Action -eq 'build') {
    if (-not $hasFiles) {
      throw "Folder $ProjectDir is empty. Run init first: ./scripts/google_play_twa.ps1 -Action init"
    }

    Write-Host 'Starting bubblewrap build...'
    bubblewrap build
    Write-Host 'Bubblewrap build completed. Check Android project output for .aab/.apk.'
  }
}
finally {
  Pop-Location
}