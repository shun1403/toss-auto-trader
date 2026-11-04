<#
.SYNOPSIS
  toss-auto-trader 업데이트. update.bat을 더블클릭하면 실행된다.
  GitHub에서 최신 코드를 받고(git), 의존성을 맞추고, 설정의 옛 기본값을 새 기본값으로 바꾸고(직접 바꾼 값은 유지),
  서비스·예약 작업을 다시 등록한 뒤 서비스를 시작한다. 비밀값·DB는 그대로 둔다. 이것 하나만 실행하면 된다.
#>
[CmdletBinding()]
param([string]$InstallDir = "C:\toss-trader", [string]$Branch = "", [switch]$AfterPull)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location $InstallDir
$nssm = Join-Path $InstallDir "tools\nssm\nssm.exe"
$uv = Get-ChildItem -Path (Join-Path $InstallDir "tools\uv") -Filter uv.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
if (-not $uv) { throw "uv가 없습니다. setup.bat을 먼저 실행하세요." }
$env:UV_PYTHON_INSTALL_DIR = Join-Path $InstallDir "tools\python"
$env:UV_CACHE_DIR = Join-Path $InstallDir "tools\uv-cache"

$self = Join-Path $InstallDir "scripts\update.ps1"
$git = (Get-Command git -ErrorAction SilentlyContinue).Source
if ($AfterPull) {
    Write-Host "새 업데이트 스크립트로 이어서 진행합니다" -ForegroundColor Cyan
} elseif ($git -and (Test-Path (Join-Path $InstallDir ".git"))) {
    $before = (Get-FileHash $self).Hash
    Write-Host "최신 코드 받는 중 (git pull)" -ForegroundColor Cyan
    git -C $InstallDir fetch --prune
    if ($Branch) { git -C $InstallDir checkout $Branch }
    git -C $InstallDir pull --ff-only
    if ($LASTEXITCODE -ne 0) { throw "git pull 실패. 직접 수정한 파일이 있는지 확인하세요 (git status)." }
    if ((Get-FileHash $self).Hash -ne $before) {
        # 이 스크립트 자체가 바뀌었으면 새 버전으로 나머지 단계를 실행한다(지금 도는 것은 옛 버전)
        & powershell -NoProfile -ExecutionPolicy Bypass -File $self -InstallDir $InstallDir -AfterPull
        exit $LASTEXITCODE
    }
} else {
    Write-Host "git이 없거나 git으로 받은 폴더가 아닙니다." -ForegroundColor Yellow
    Write-Host "GitHub에서 ZIP을 새로 받아 압축을 푼 폴더의 setup.bat을 실행하면 같은 효과입니다 (설정·키·DB는 유지)."
    exit 1
}

Write-Host "의존성 맞추는 중" -ForegroundColor Cyan
& $uv sync --frozen --python 3.13
if ($LASTEXITCODE -ne 0) { throw "의존성 설치 실패" }

$py = Join-Path $InstallDir ".venv\Scripts\python.exe"
Write-Host "설정 파일 점검 (옛 기본값 → 새 기본값)" -ForegroundColor Cyan
& $py (Join-Path $InstallDir "scripts\migrate_config.py") --config-dir (Join-Path $InstallDir "config")

Write-Host "서비스·예약 작업 다시 등록 (새 판단 일정·분석 작업 반영)" -ForegroundColor Cyan
$secretsFile = "C:\ProgramData\toss-trader\secrets.env"
$tg = $false
if (Test-Path $secretsFile) {
    $txt = Get-Content $secretsFile -Raw
    $tg = ($txt -match '(?m)^TELEGRAM_BOT_TOKEN=\S') -and ($txt -match '(?m)^TELEGRAM_CHAT_ID=\S')
}
& (Join-Path $InstallDir "scripts\install_windows.ps1") -InstallDir $InstallDir -NssmPath $nssm -Python $py `
    -ResetServicePassword -WithTelegram:$tg -SkipPowerTips

Write-Host "서비스 시작" -ForegroundColor Cyan
& $nssm start toss-trader | Out-Null
Start-Sleep -Seconds 3
Write-Host "서비스 상태: $(& $nssm status toss-trader)"

Write-Host "대시보드 다시 시작 (새 화면 반영)" -ForegroundColor Cyan
Stop-ScheduledTask -TaskPath "\toss-trader\" -TaskName "dashboard" -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*toss_trader.control dashboard*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1
Start-ScheduledTask -TaskPath "\toss-trader\" -TaskName "dashboard" -ErrorAction SilentlyContinue
Write-Host "업데이트 완료. 대시보드: http://127.0.0.1:8765" -ForegroundColor Green
