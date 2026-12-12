#Requires -Version 5.1
<#
.SYNOPSIS
  一键启动前后端本地调试环境（各开一个控制台窗口），并探测服务是否就绪。

.PARAMETER BackendOnly
  只启动后端

.PARAMETER FrontendOnly
  只启动前端

.PARAMETER SameWindow
  在当前窗口前台串行等待（不新开窗口；适合只看一侧日志时）

.PARAMETER SkipCheck
  启动后不探测健康状态
#>
[CmdletBinding()]
param(
  [switch]$BackendOnly,
  [switch]$FrontendOnly,
  [switch]$SameWindow,
  [switch]$SkipCheck
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$BackendDir = Join-Path $Root "backend"
$FrontendDir = Join-Path $Root "frontend"
$VenvPython = Join-Path $BackendDir ".venv\Scripts\python.exe"
$BackendPort = 8000
$FrontendPort = 5173
$BackendHealthUrl = "http://127.0.0.1:$BackendPort/api/health"
$FrontendUrl = "http://127.0.0.1:$FrontendPort/"

$userLocal = Join-Path $env:USERPROFILE ".local"
$userLocalBin = Join-Path $env:USERPROFILE ".local\bin"
$env:Path = "$userLocal;$userLocalBin;$env:Path"

function Write-Step([string]$Message) {
  Write-Host "[dev] $Message" -ForegroundColor Cyan
}

function Write-Ok([string]$Message) {
  Write-Host "[dev] $Message" -ForegroundColor Green
}

function Write-Fail([string]$Message) {
  Write-Host "[dev] $Message" -ForegroundColor Red
}

function Write-Warn([string]$Message) {
  Write-Host "[dev] $Message" -ForegroundColor Yellow
}

function Test-PortInUse([int]$Port) {
  try {
    $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    $listener.Start()
    $listener.Stop()
    return $false
  } catch {
    return $true
  }
}

function Ensure-BackendEnv {
  $envFile = Join-Path $BackendDir ".env"
  $example = Join-Path $BackendDir ".env.example"
  if (-not (Test-Path $envFile) -and (Test-Path $example)) {
    Copy-Item $example $envFile
    Write-Step "已从 .env.example 生成 backend/.env"
  }
}

function Ensure-BackendReady {
  if (-not (Test-Path $VenvPython)) {
    Write-Step "未找到 backend/.venv，正在用 uv 创建 Python 3.13 ..."
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
      Write-Fail "未安装 uv。请执行: irm https://astral.sh/uv/install.ps1 | iex"
      exit 1
    }
    Push-Location $BackendDir
    try {
      uv python install 3.13
      uv venv --python 3.13 .venv
      uv pip install -r requirements.txt
      if (Test-Path ".\requirements-dev.txt") {
        uv pip install -r requirements-dev.txt
      }
    } finally {
      Pop-Location
    }
  }
}

function Ensure-FrontendReady {
  if (-not (Get-Command pnpm -ErrorAction SilentlyContinue)) {
    Write-Fail "未找到 pnpm。可执行: npm install -g pnpm --prefix `"$env:USERPROFILE\.local`""
    exit 1
  }
  if (-not (Test-Path (Join-Path $FrontendDir "node_modules"))) {
    Write-Step "安装前端依赖 (pnpm install) ..."
    Push-Location $FrontendDir
    try {
      pnpm install --frozen-lockfile
    } finally {
      Pop-Location
    }
  }
}

function Start-BackendWindow {
  $py = $VenvPython
  $cmd = @"
`$Host.UI.RawUI.WindowTitle = 'CASX Backend :$BackendPort'
`$env:Path = '$userLocal;$userLocalBin;' + `$env:Path
Set-Location -LiteralPath '$BackendDir'
Write-Host '[backend] http://127.0.0.1:$BackendPort  docs: /docs' -ForegroundColor Green
& '$py' -m uvicorn app.main:app --reload --host 127.0.0.1 --port $BackendPort
Write-Host '[backend] 已退出，按任意键关闭窗口' -ForegroundColor Yellow
pause
"@
  Start-Process powershell -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $cmd) | Out-Null
}

function Start-FrontendWindow {
  $cmd = @"
`$Host.UI.RawUI.WindowTitle = 'CASX Frontend :$FrontendPort'
`$env:Path = '$userLocal;$userLocalBin;' + `$env:Path
Set-Location -LiteralPath '$FrontendDir'
Write-Host '[frontend] http://127.0.0.1:$FrontendPort  (/api -> :$BackendPort)' -ForegroundColor Green
pnpm dev --host 127.0.0.1 --port $FrontendPort
Write-Host '[frontend] 已退出，按任意键关闭窗口' -ForegroundColor Yellow
pause
"@
  Start-Process powershell -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $cmd) | Out-Null
}

function Test-HttpOk([string]$Url, [int]$TimeoutSec = 3) {
  try {
    $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec
    return ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 500)
  } catch {
    return $false
  }
}

function Wait-Service([string]$Name, [string]$Url, [int]$Retries = 40, [int]$DelayMs = 750) {
  Write-Step "探测 $Name ..."
  for ($i = 1; $i -le $Retries; $i++) {
    if (Test-HttpOk $Url) {
      Write-Ok "$Name 正常  $Url"
      return $true
    }
    Start-Sleep -Milliseconds $DelayMs
  }
  Write-Fail "$Name 未就绪  $Url"
  return $false
}

# ---- main ----
Ensure-BackendEnv

$startBackend = -not $FrontendOnly
$startFrontend = -not $BackendOnly
$backendAlready = $false
$frontendAlready = $false

if ($startBackend) {
  if (Test-PortInUse $BackendPort) {
    Write-Warn "端口 $BackendPort 已被占用，跳过启动后端（将直接探测）"
    $backendAlready = $true
  } else {
    Ensure-BackendReady
  }
}

if ($startFrontend) {
  if (Test-PortInUse $FrontendPort) {
    Write-Warn "端口 $FrontendPort 已被占用，跳过启动前端（将直接探测）"
    $frontendAlready = $true
  } else {
    Ensure-FrontendReady
  }
}

if ($SameWindow) {
  if ($BackendOnly -and -not $FrontendOnly) {
    Set-Location $BackendDir
    & $VenvPython -m uvicorn app.main:app --reload --host 127.0.0.1 --port $BackendPort
    exit $LASTEXITCODE
  }
  if ($FrontendOnly -and -not $BackendOnly) {
    Set-Location $FrontendDir
    pnpm dev --host 127.0.0.1 --port $FrontendPort
    exit $LASTEXITCODE
  }
  Write-Fail "SameWindow 仅支持配合 -BackendOnly 或 -FrontendOnly 使用；默认会开两个窗口。"
  exit 1
}

if ($startBackend -and -not $backendAlready) {
  Write-Step "启动后端窗口 :$BackendPort"
  Start-BackendWindow
}

if ($startFrontend -and -not $frontendAlready) {
  Write-Step "启动前端窗口 :$FrontendPort"
  Start-FrontendWindow
}

Write-Host ""
Write-Host "========================================" -ForegroundColor Green
Write-Host "  调试环境已在新窗口启动" -ForegroundColor Green
if ($startBackend) {
  Write-Host "  后端 API : http://127.0.0.1:$BackendPort/docs"
  Write-Host "  健康检查 : $BackendHealthUrl"
}
if ($startFrontend) {
  Write-Host "  前端页面 : $FrontendUrl"
  Write-Host "  /api 已由 Vite 代理到后端"
}
Write-Host "  关闭对应窗口即可停止该服务"
Write-Host "========================================" -ForegroundColor Green

if ($SkipCheck) {
  exit 0
}

Write-Host ""
$ok = $true
if ($startBackend) {
  if (-not (Wait-Service "后端" $BackendHealthUrl)) { $ok = $false }
}
if ($startFrontend) {
  if (-not (Wait-Service "前端" $FrontendUrl)) { $ok = $false }
}

Write-Host ""
if ($ok) {
  Write-Ok "验证通过：前后端服务正常"
  if ($startFrontend) {
    Write-Host "  打开页面: $FrontendUrl" -ForegroundColor Green
  }
  exit 0
}

Write-Fail "验证失败：请查看对应控制台窗口日志"
exit 1
