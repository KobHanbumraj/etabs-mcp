<#
Installs etabs-mcp for one Windows user and connects it to Claude.

Run install.cmd (double-click) from the shared folder that holds:
  install.cmd, install.ps1, INSTALL_TH.md and etabs_mcp-<version>-py3-none-any.whl

What it does (nothing needs administrator rights):
  1. Installs uv for this user if it is missing (needs internet).
  2. Installs the newest etabs_mcp-*.whl next to this script as a uv tool.
  3. Adds an "etabs" server to Claude Desktop's claude_desktop_config.json
     (backup first) and, if the `claude` command exists, to Claude Code.
  4. Runs `etabs-mcp doctor`.

Read-only mode (ETABS_MCP_READ_ONLY=1) is on unless -AllowEdit is given.
Run again to update after a new wheel is put in the folder.
#>
[CmdletBinding()]
param(
    [switch]$AllowEdit,
    [string]$WheelDir = '',
    [string]$ClaudeDesktopConfig = (Join-Path $env:APPDATA 'Claude\claude_desktop_config.json'),
    [switch]$SkipClaudeCode,
    [switch]$SkipDoctor
)

$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 leaves $PSScriptRoot empty inside param() defaults.
if (-not $WheelDir) { $WheelDir = Split-Path -Parent $MyInvocation.MyCommand.Path }

function Write-Step([string]$Text) { Write-Host ''; Write-Host "== $Text" -ForegroundColor Cyan }

function Get-NewestWheel([string]$Dir) {
    $wheels = Get-ChildItem -LiteralPath $Dir -Filter 'etabs_mcp-*.whl' -File
    if (-not $wheels) { throw "No etabs_mcp-*.whl found in $Dir" }
    $wheels | Sort-Object { [version](($_.Name -split '-')[1] -replace '[^0-9.].*$', '') } -Descending | Select-Object -First 1
}

function Set-JsonProperty($Object, [string]$Name, $Value) {
    $Object | Add-Member -NotePropertyName $Name -NotePropertyValue $Value -Force
}

# 1. uv --------------------------------------------------------------------
Write-Step '1/4 uv'
$uvBin = Join-Path $env:USERPROFILE '.local\bin'
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    if (Test-Path (Join-Path $uvBin 'uv.exe')) {
        $env:Path = "$uvBin;$env:Path"
    } else {
        Write-Host 'Installing uv for this user...'
        powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
        $env:Path = "$uvBin;$env:Path"
    }
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw 'uv is still missing. Install it with: winget install astral-sh.uv  then run install.cmd again.'
}
Write-Host (uv --version)

# 2. etabs-mcp ---------------------------------------------------------------
Write-Step '2/4 etabs-mcp'
$wheel = Get-NewestWheel $WheelDir
Write-Host "Installing $($wheel.Name)"
uv tool install --force $wheel.FullName
if ($LASTEXITCODE -ne 0) { throw 'uv tool install failed (internet is needed the first time).' }
$exe = Join-Path (uv tool dir --bin) 'etabs-mcp.exe'
if (-not (Test-Path $exe)) { throw "etabs-mcp.exe not found at $exe" }
Write-Host "Installed: $exe"

$serverEnv = [ordered]@{}
if (-not $AllowEdit) { $serverEnv['ETABS_MCP_READ_ONLY'] = '1' }

# 3. Claude ------------------------------------------------------------------
Write-Step '3/4 Claude'
$cfgDir = Split-Path $ClaudeDesktopConfig
if (Test-Path $ClaudeDesktopConfig) {
    $raw = [IO.File]::ReadAllText($ClaudeDesktopConfig)
    $backup = "$ClaudeDesktopConfig.bak-$(Get-Date -Format yyyyMMdd-HHmmss)"
    Copy-Item -LiteralPath $ClaudeDesktopConfig -Destination $backup
    Write-Host "Backup: $backup"
    if ($raw.Trim()) { $cfg = $raw | ConvertFrom-Json } else { $cfg = New-Object psobject }
} else {
    New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
    $cfg = New-Object psobject
}
if (-not $cfg.PSObject.Properties['mcpServers']) { Set-JsonProperty $cfg 'mcpServers' (New-Object psobject) }
$entry = New-Object psobject
Set-JsonProperty $entry 'command' $exe
Set-JsonProperty $entry 'args' @()
Set-JsonProperty $entry 'env' ([pscustomobject]$serverEnv)
Set-JsonProperty $cfg.mcpServers 'etabs' $entry
$json = $cfg | ConvertTo-Json -Depth 64
[IO.File]::WriteAllText($ClaudeDesktopConfig, $json, (New-Object Text.UTF8Encoding $false))
Write-Host "Claude Desktop: $ClaudeDesktopConfig"

if (-not $SkipClaudeCode -and (Get-Command claude -ErrorAction SilentlyContinue)) {
    $envArgs = @()
    foreach ($k in $serverEnv.Keys) { $envArgs += @('-e', "$k=$($serverEnv[$k])") }
    & claude mcp remove etabs --scope user 2>$null | Out-Null
    & claude mcp add etabs --scope user @envArgs -- $exe
    Write-Host 'Claude Code: added (scope user)'
} else {
    Write-Host 'Claude Code CLI not found: skipped (see INSTALL_TH.md).'
}

# 4. doctor ------------------------------------------------------------------
if (-not $SkipDoctor) {
    Write-Step '4/4 doctor (open ETABS first for a full check)'
    & $exe doctor
}

Write-Host ''
Write-Host 'Done. Quit Claude completely (tray icon > Quit) and open it again.' -ForegroundColor Green
if (-not $AllowEdit) { Write-Host 'Mode: READ-ONLY (ETABS_MCP_READ_ONLY=1).' }
