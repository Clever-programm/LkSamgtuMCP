param(
    [Parameter(Mandatory=$true)]
    [string]$Domain,
    [ValidateRange(1, 65535)][int]$HttpPort = 80,
    [ValidateRange(1, 65535)][int]$HttpsPort = 443
)

$ErrorActionPreference = 'Stop'
$Domain = $Domain.Trim().ToLowerInvariant()
$temp = $null
$isIp = [System.Net.IPAddress]::TryParse($Domain, [ref]$temp)
if ($isIp -and $temp.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) {
    throw 'Only public IPv4 is supported by this setup script.'
}
$envFile = Join-Path $PSScriptRoot '.mcp-public.env'
$existingDomain = $null
if (Test-Path $envFile) {
    $entry = Get-Content $envFile | Where-Object { $_ -like 'MCP_PUBLIC_DOMAIN=*' } | Select-Object -First 1
    if ($entry) { $existingDomain = $entry.Substring('MCP_PUBLIC_DOMAIN='.Length) }
    if ($existingDomain -and $existingDomain -ne $Domain) {
        throw "The address differs from the saved address in $envFile. Stop the deployment and update the file deliberately."
    }
} else {
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $tokenBytes = New-Object byte[] 32
    try { $rng.GetBytes($tokenBytes) } finally { $rng.Dispose() }
    $token = [Convert]::ToBase64String($tokenBytes).TrimEnd('=').Replace('+','-').Replace('/','_')
    @("MCP_PUBLIC_DOMAIN=$Domain", "MCP_ACCESS_TOKEN=$token") | Set-Content -LiteralPath $envFile -Encoding ascii
}

$settings = Get-Content -LiteralPath $envFile | Where-Object { $_ -notmatch '^MCP_PUBLIC_(HTTP|HTTPS)_PORT=' }
@($settings) + @("MCP_PUBLIC_HTTP_PORT=$HttpPort", "MCP_PUBLIC_HTTPS_PORT=$HttpsPort") |
    Set-Content -LiteralPath $envFile -Encoding ascii

Push-Location $PSScriptRoot
try {
    docker compose --env-file $envFile -f compose.yaml -f compose.public.yaml up --build -d
    if ($LASTEXITCODE -ne 0) { throw "Docker Compose failed with exit code $LASTEXITCODE" }
} finally {
    Pop-Location
}
Write-Host "MCP URL: https://$Domain`:$HttpsPort/mcp"
Write-Host "Bearer token stored in $envFile"
