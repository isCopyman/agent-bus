param(
    [string]$ListenAddress = "127.0.0.1",
    [int]$Port = 7777,
    [string]$TokenFile = (Join-Path $HOME ".agent-bus\token"),
    [string]$AdminTokenFile = (Join-Path $HOME ".agent-bus\admin-token"),
    [string]$Db = "",
    [string]$TlsCert = "",
    [string]$TlsKey = ""
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$busPy = Join-Path $repoRoot "bus.py"
function New-TokenFile([string]$Path, [string]$Label) {
    $tokenDir = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $tokenDir -PathType Container)) {
        New-Item -ItemType Directory -Path $tokenDir -Force | Out-Null
    }
    if (Test-Path -LiteralPath $Path -PathType Leaf) { return }
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    }
    finally {
        $rng.Dispose()
    }
    $token = [BitConverter]::ToString($bytes).Replace("-", "").ToLowerInvariant()
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $token, $utf8NoBom)
    Write-Host "Created agent-bus $Label token file: $Path"
}

New-TokenFile $TokenFile "network"
New-TokenFile $AdminTokenFile "owner UI"

if (($TlsCert -and -not $TlsKey) -or ($TlsKey -and -not $TlsCert)) {
    throw "TlsCert and TlsKey must be provided together."
}

$arguments = @($busPy)
$arguments += @("serve")
if ($Db) {
    $arguments += @("--db", $Db)
}
$arguments += @("--listen", $ListenAddress, "--port", $Port,
               "--token-file", $TokenFile,
               "--admin-token-file", $AdminTokenFile)
if ($TlsCert) {
    $arguments += @("--tls-cert", $TlsCert, "--tls-key", $TlsKey)
}

$env:PYTHONUTF8 = "1"
Write-Host "Starting agent-bus on ${ListenAddress}:$Port (token contents are not printed)."
& python @arguments
exit $LASTEXITCODE
