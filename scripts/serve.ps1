# Start goose serve (loopback) and acp-mcp (LAN-facing) for the robot to reach.
#   .\scripts\serve.ps1                 # defaults: port 8770, allow "reachy"
#   .\scripts\serve.ps1 -Port 8765 -AllowTools "reachy,write"
# goose serve stays on 127.0.0.1:3284; only acp-mcp binds to all interfaces.
# acp-mcp requires a bearer token: ACP_MCP_TOKEN, or the file at -TokenFile (created on first run).
param(
    [int]$Port = 8770,
    [string]$AllowTools = "reachy",
    # smart_approve: goose asks before any tool that is not read-only, and acp-mcp answers from -AllowTools.
    # auto: goose never asks, so the allow list does nothing.
    [string]$GooseMode = "smart_approve",
    [string]$SecretKey = "dev-secret",
    [string]$Cwd = "$HOME\reachy-goose-sandbox",
    [string]$Goose = "$HOME\.local\bin\goose-1.64\goose-package\goose.exe",
    [string]$TokenFile = "$HOME\.acp-mcp-token"
)

$ErrorActionPreference = "Stop"
$env:GOOSE_SERVER__SECRET_KEY = $SecretKey
$env:GOOSE_MODE = $GooseMode
New-Item -ItemType Directory -Force $Cwd | Out-Null

if (-not $env:ACP_MCP_TOKEN) {
    if (-not (Test-Path $TokenFile)) {
        $bytes = [byte[]]::new(32)
        [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        Set-Content -Path $TokenFile -Value (-join ($bytes | ForEach-Object { $_.ToString("x2") })) -NoNewline
        Write-Host "wrote a new token to $TokenFile"
    }
    $env:ACP_MCP_TOKEN = (Get-Content $TokenFile -Raw).Trim()
}

$gooseUp = Get-NetTCPConnection -LocalPort 3284 -State Listen -ErrorAction SilentlyContinue
if (-not $gooseUp) {
    Start-Process -FilePath $Goose -ArgumentList "serve" -WorkingDirectory $Cwd -WindowStyle Minimized
    Write-Host "goose serve starting on 127.0.0.1:3284 (minimized window, mode $GooseMode)"
} else {
    Write-Host "goose serve already listening on 3284 (its mode was set when it started)"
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
Write-Host "acp-mcp on http://${ip}:$Port/mcp  (allow: $AllowTools, cwd: $Cwd, token: $TokenFile)"
Set-Location (Split-Path $PSScriptRoot -Parent)
uv run --no-sync acp-mcp
