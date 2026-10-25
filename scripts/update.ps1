<#
.SYNOPSIS
  toss-auto-trader 업데이트. update.bat을 더블클릭하면 실행된다.
  GitHub에서 최신 코드를 받고(git), 의존성을 맞춘 뒤 서비스를 재시작한다. 설정·비밀값·DB는 그대로 둔다.
#>
[CmdletBinding()]
param([string]$InstallDir = "C:\toss-trader", [string]$Branch = "")

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location $InstallDir
$nssm = Join-Path $InstallDir "tools\nssm\nssm.exe"
$uv = Get-ChildItem -Path (Join-Path $InstallDir "tools\uv") -Filter uv.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
if (-not $uv) { throw "uv가 없습니다. setup.bat을 먼저 실행하세요." }
$env:UV_PYTHON_INSTALL_DIR = Join-Path $InstallDir "tools\python"
$env:UV_CACHE_DIR = Join-Path $InstallDir "tools\uv-cache"

$git = (Get-Command git -ErrorAction SilentlyContinue).Source
if ($git -and (Test-Path (Join-Path $InstallDir ".git"))) {
    Write-Host "최신 코드 받는 중 (git pull)" -ForegroundColor Cyan
    git -C $InstallDir fetch --prune
    if ($Branch) { git -C $InstallDir checkout $Branch }
    git -C $InstallDir pull --ff-only
    if ($LASTEXITCODE -ne 0) { throw "git pull 실패. 직접 수정한 파일이 있는지 확인하세요 (git status)." }
} else {
    Write-Host "git이 없거나 git으로 받은 폴더가 아닙니다." -ForegroundColor Yellow
    Write-Host "GitHub에서 ZIP을 새로 받아 압축을 푼 폴더의 setup.bat을 실행하면 같은 효과입니다 (설정·키·DB는 유지)."
    exit 1
}

Write-Host "의존성 맞추는 중" -ForegroundColor Cyan
& $uv sync --frozen --python 3.13
if ($LASTEXITCODE -ne 0) { throw "의존성 설치 실패" }

Write-Host "서비스 재시작" -ForegroundColor Cyan
& $nssm restart toss-trader | Out-Null
Start-Sleep -Seconds 3
Write-Host "서비스 상태: $(& $nssm status toss-trader)"
Write-Host "업데이트 완료. 대시보드: http://127.0.0.1:8765" -ForegroundColor Green
