# Start goose serve (loopback) and acp-mcp (LAN-facing) for the robot to reach.
#   .\scripts\serve.ps1                 # defaults: port 8770, allow "reachy"
#   .\scripts\serve.ps1 -Port 8765 -AllowTools "reachy,write"
# goose serve stays on 127.0.0.1:3284; only acp-mcp binds to all interfaces.
param(
    [int]$Port = 8770,
    [string]$AllowTools = "reachy",
    [string]$SecretKey = "dev-secret",
    [string]$Cwd = "$HOME\reachy-goose-sandbox",
    [string]$Goose = "$HOME\.local\bin\goose-1.47\goose.exe"
)

$ErrorActionPreference = "Stop"
$env:GOOSE_SERVER__SECRET_KEY = $SecretKey
New-Item -ItemType Directory -Force $Cwd | Out-Null

$gooseUp = Get-NetTCPConnection -LocalPort 3284 -State Listen -ErrorAction SilentlyContinue
if (-not $gooseUp) {
    Start-Process -FilePath $Goose -ArgumentList "serve" -WorkingDirectory $Cwd -WindowStyle Minimized
    Write-Host "goose serve starting on 127.0.0.1:3284 (minimized window)"
} else {
    Write-Host "goose serve already listening on 3284"
}

$taken = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($taken) {
    $owner = (Get-Process -Id $taken[0].OwningProcess).ProcessName
    throw "port $Port is already in use by $owner (pid $($taken[0].OwningProcess)); pass -Port"
}

$env:ACP_MCP_HOST = "0.0.0.0"
$env:ACP_MCP_PORT = "$Port"
$env:ACP_MCP_CWD = $Cwd
$env:ACP_MCP_ALLOW_TOOLS = $AllowTools

$ip = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -like "10.*" -or $_.IPAddress -like "192.168.*" } | Select-Object -First 1).IPAddress
Write-Host "acp-mcp on http://${ip}:$Port/mcp  (allow: $AllowTools, cwd: $Cwd)"
Set-Location (Split-Path $PSScriptRoot -Parent)
uv run --no-sync acp-mcp
