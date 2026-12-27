<#
.SYNOPSIS
  toss-auto-trader 원클릭 설치. setup.bat을 더블클릭하면 관리자 권한으로 이 스크립트가 실행된다.

.DESCRIPTION
  자동으로 하는 일
    1. 프로그램을 C:\toss-trader로 복사 (다른 폴더에서 실행한 경우)
    2. uv·Python 3.13·NSSM 설치 (C:\toss-trader\tools 아래, 서비스 계정도 쓸 수 있게)
    3. 의존성 설치 (.venv)
    4. 전용 로컬 사용자 'trader' 생성 (임의 암호, 로그인 화면에서 숨김)
    5. 설정 파일 생성 (config\*.toml)
    6. API 키 입력 받아 secrets.env 저장 (관리자·trader만 읽기)
    7. 서비스·예약 작업 등록 (install_windows.ps1)
    8. 공인 IP 안내 → 토스 API 스펙 저장 → 연결 점검 → 서비스 시작(관찰 모드) → 대시보드 열기

  사람이 해야 하는 일 (자동화 불가)
    - 토스증권·네이버·Claude API 키 발급
    - 토스증권 WTS에서 허용 IP 등록
    - 자동매매 전용 계좌에 100,000원 입금
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "C:\toss-trader",
    [string]$ServiceUser = "trader"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Step($n, $msg) { Write-Host "`n[$n/9] $msg" -ForegroundColor Cyan }
function Info($msg) { Write-Host "  $msg" }
function Warn($msg) { Write-Host "  ! $msg" -ForegroundColor Yellow }
function Pause-ForUser($msg) { Write-Host ""; Read-Host "  $msg (Enter)" | Out-Null }

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "관리자 권한이 필요합니다. setup.bat을 더블클릭해서 실행하세요."
}

Write-Host "==============================================" -ForegroundColor Green
Write-Host " toss-auto-trader 설치를 시작합니다" -ForegroundColor Green
Write-Host " (처음에는 '관찰' 모드로 시작해 실제 주문은 나가지 않습니다)" -ForegroundColor Green
Write-Host "==============================================" -ForegroundColor Green

# ------------------------------------------------------------------ 1. 설치 위치
Step 1 "설치 위치: $InstallDir"
$source = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path.TrimEnd("\")
$target = [IO.Path]::GetFullPath($InstallDir).TrimEnd("\")
if ($source -ne $target) {
    Info "$source → $target 으로 복사합니다"
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    robocopy $source $target /E /XD .venv state logs reports data tools __pycache__ /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "파일 복사 실패 (robocopy $LASTEXITCODE)" }
}
Set-Location $target
$tools = Join-Path $target "tools"
New-Item -ItemType Directory -Force -Path $tools | Out-Null

# ------------------------------------------------------------------ 2. 도구
Step 2 "도구 설치 (uv, Python 3.13, NSSM)"
# 서비스 계정(trader)도 읽을 수 있도록 사용자 프로필이 아니라 tools 폴더에 설치한다
$env:UV_INSTALL_DIR = Join-Path $tools "uv"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $tools "python"
$env:UV_CACHE_DIR = Join-Path $tools "uv-cache"
foreach ($k in @("UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR")) {
    [Environment]::SetEnvironmentVariable($k, (Get-Item "env:$k").Value, "Machine")
}
$uv = Get-ChildItem -Path $env:UV_INSTALL_DIR -Filter uv.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
if (-not $uv) {
    Info "uv 설치 중 (astral.sh 공식 설치 스크립트)"
    $env:UV_UNMANAGED_INSTALL = $env:UV_INSTALL_DIR   # 지정 폴더에만 설치, PATH·프로필은 건드리지 않음
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    Remove-Item Env:\UV_UNMANAGED_INSTALL
    $uv = Get-ChildItem -Path $env:UV_INSTALL_DIR -Filter uv.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $uv) { throw "uv 설치에 실패했습니다 ($env:UV_INSTALL_DIR)" }
Info "uv: $(& $uv --version)"
& $uv python install 3.13
if ($LASTEXITCODE -ne 0) { throw "Python 3.13 설치 실패" }

$nssm = Join-Path $tools "nssm\nssm.exe"
if (-not (Test-Path $nssm)) {
    Info "NSSM 내려받는 중"
    $zip = Join-Path $env:TEMP "nssm-2.24.zip"
    try {
        Invoke-WebRequest -Uri "https://nssm.cc/release/nssm-2.24.zip" -OutFile $zip -UseBasicParsing
        $tmp = Join-Path $env:TEMP "nssm-extract"
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
        Expand-Archive -Path $zip -DestinationPath $tmp -Force
        New-Item -ItemType Directory -Force -Path (Split-Path $nssm) | Out-Null
        Copy-Item (Join-Path $tmp "nssm-2.24\win64\nssm.exe") $nssm
    } catch {
        Warn "nssm.cc 다운로드 실패 → winget으로 설치를 시도합니다"
        winget install --id NSSM.NSSM -e --accept-source-agreements --accept-package-agreements | Out-Null
        $found = (Get-Command nssm.exe -ErrorAction SilentlyContinue).Source
        if (-not $found) { throw "NSSM 설치 실패. https://nssm.cc 에서 받아 $nssm 에 두고 다시 실행하세요." }
        New-Item -ItemType Directory -Force -Path (Split-Path $nssm) | Out-Null
        Copy-Item $found $nssm
    }
}
Info "NSSM: $nssm"

# ------------------------------------------------------------------ 3. 의존성
Step 3 "프로그램 의존성 설치 (.venv)"
& $uv sync --frozen --python 3.13
if ($LASTEXITCODE -ne 0) { throw "의존성 설치 실패" }
$py = Join-Path $target ".venv\Scripts\python.exe"
& $py -c "import toss_trader; print('  toss_trader', toss_trader.__version__)"

# ------------------------------------------------------------------ 4. 전용 사용자
Step 4 "전용 사용자 '$ServiceUser' 준비"
Add-Type -AssemblyName System.Web
$plain = [System.Web.Security.Membership]::GeneratePassword(24, 4)
$secure = ConvertTo-SecureString $plain -AsPlainText -Force
if (Get-LocalUser -Name $ServiceUser -ErrorAction SilentlyContinue) {
    Set-LocalUser -Name $ServiceUser -Password $secure
    Info "기존 사용자 암호를 새 임의 암호로 바꿨습니다 (사람이 쓰지 않는 계정)"
} else {
    New-LocalUser -Name $ServiceUser -Password $secure -PasswordNeverExpires -UserMayNotChangePassword `
        -Description "toss-auto-trader 서비스 전용" | Out-Null
    Info "표준 권한 사용자를 만들었습니다"
}
# 로그인 화면에서 숨김
$hide = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon\SpecialAccounts\UserList"
New-Item -Path $hide -Force | Out-Null
New-ItemProperty -Path $hide -Name $ServiceUser -Value 0 -PropertyType DWord -Force | Out-Null
# 서비스로 로그온 권한은 NSSM이 ObjectName 설정 시 부여한다
$cred = New-Object System.Management.Automation.PSCredential("$env:COMPUTERNAME\$ServiceUser", $secure)

# ------------------------------------------------------------------ 5. 설정 파일
Step 5 "설정 파일"
$riskToml = Join-Path $target "config\risk.toml"
$dbFile = Join-Path $target "state\trader.sqlite3"
if (-not (Test-Path $riskToml)) {
    if (Test-Path $dbFile) {
        Warn "기존 원장(state\trader.sqlite3)이 있어 운용 금액을 묻지 않습니다(금액은 대시보드 '운용 자금' 카드에서 바꿉니다)."
    } else {
        Write-Host "  자동매매 전용 계좌에 넣은 금액을 원 단위로 입력하세요. 이 금액과 그 안의 수익만 운용합니다."
        Write-Host "  (최초 금액입니다. 설치 뒤에는 대시보드 '운용 자금' 카드에서 늘리거나 줄입니다. 바로 Enter를 누르면 100000)"
        $capital = 0
        while ($capital -lt 30000) {
            $ans = (Read-Host "  운용 금액(원)").Trim().Replace(",", "")
            if (-not $ans) { $capital = 100000; break }
            if ($ans -match '^\d+$') { $capital = [int]$ans }
            if ($capital -lt 30000) { Warn "30000원 이상 숫자로 입력하세요 (예비금 20,000원 + ETF 1주)" }
        }
        $text = (Get-Content (Join-Path $target "config\risk.example.toml") -Raw -Encoding UTF8) `
            -replace '(?m)^initial_capital_krw\s*=\s*\d+', "initial_capital_krw = $capital"
        [IO.File]::WriteAllText($riskToml, $text, (New-Object System.Text.UTF8Encoding($false)))
        Info ("config\risk.toml 생성 (운용 금액 {0:N0}원, 예비금 20,000원 → 매수 가능 약 {1:N0}원)" -f $capital, ($capital - 20000))
    }
}
foreach ($name in @("app", "risk", "strategy", "news")) {
    $dst = Join-Path $target "config\$name.toml"
    if (-not (Test-Path $dst)) {
        Copy-Item (Join-Path $target "config\$name.example.toml") $dst
        Info "config\$name.toml 생성 (기본값)"
    } else { Info "config\$name.toml 유지" }
}

# ------------------------------------------------------------------ 6. API 키
Step 6 "API 키 입력 (입력 내용은 화면에 보이지 않습니다. 모르면 Enter로 건너뛰고 나중에 다시 실행)"
$secretsDir = "C:\ProgramData\toss-trader"
$secretsFile = Join-Path $secretsDir "secrets.env"
New-Item -ItemType Directory -Force -Path $secretsDir | Out-Null
$existing = @{}
if (Test-Path $secretsFile) {
    foreach ($line in Get-Content $secretsFile) {
        if ($line -match '^\s*([A-Z_]+)=(.*)$' -and $Matches[2].Trim()) { $existing[$Matches[1]] = $Matches[2].Trim() }
    }
}
$keys = [ordered]@{
    "TOSS_CLIENT_ID"      = "토스증권 Open API Client ID"
    "TOSS_CLIENT_SECRET"  = "토스증권 Open API Client Secret"
    "NAVER_CLIENT_ID"     = "(선택) 네이버 검색 API Client ID — 없으면 Enter (구글 뉴스 사용)"
    "NAVER_CLIENT_SECRET" = "(선택) 네이버 검색 API Client Secret — 없으면 Enter"
    "LLM_API_KEY"         = "Claude API 키 (sk-ant-...)"
    "TELEGRAM_BOT_TOKEN"  = "(선택) 텔레그램 봇 토큰"
    "TELEGRAM_CHAT_ID"    = "(선택) 텔레그램 chat_id"
}
foreach ($k in $keys.Keys) {
    if ($existing.ContainsKey($k)) { Info "$k : 이미 있음 (유지)"; continue }
    $s = Read-Host -AsSecureString "  $($keys[$k])"
    $v = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
    if ($v.Trim()) { $existing[$k] = $v.Trim() }
}
$lines = foreach ($k in $keys.Keys) { if ($existing.ContainsKey($k)) { "$k=$($existing[$k])" } else { "$k=" } }
foreach ($k in $existing.Keys) { if (-not $keys.Contains($k)) { $lines += "$k=$($existing[$k])" } }
[IO.File]::WriteAllLines($secretsFile, $lines, (New-Object System.Text.UTF8Encoding($false)))
Info "저장: $secretsFile (권한은 다음 단계에서 관리자·$ServiceUser 만 읽게 제한)"
$missing = @("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET") | Where-Object { -not $existing.ContainsKey($_) }

# ------------------------------------------------------------------ 7. 서비스·예약 작업
Step 7 "서비스·예약 작업 등록"
$withTelegram = $existing.ContainsKey("TELEGRAM_BOT_TOKEN") -and $existing.ContainsKey("TELEGRAM_CHAT_ID")
& (Join-Path $target "scripts\install_windows.ps1") -InstallDir $target -ServiceUser $ServiceUser -NssmPath $nssm `
    -Credential $cred -Python $py -WithTelegram:$withTelegram -SkipPowerTips

# ------------------------------------------------------------------ 8. 허용 IP · 스펙 · 점검
Step 8 "토스증권 허용 IP 등록과 연결 점검"
try { $ip = (Invoke-RestMethod -Uri "https://api.ipify.org" -TimeoutSec 5) } catch { $ip = "(조회 실패 — https://api.ipify.org 에서 확인)" }
Write-Host ""
Write-Host "  이 PC의 공인 IP: $ip" -ForegroundColor Yellow
Write-Host "  토스증권 WTS → 설정 → Open API → 허용 IP 관리에 위 IP를 등록하세요." -ForegroundColor Yellow
Pause-ForUser "등록을 마쳤으면"
$env:TOSS_TRADER_SECRETS_FILE = $secretsFile
& $py (Join-Path $target "scripts\fetch_spec.py")
if ($LASTEXITCODE -ne 0) { Warn "API 스펙 저장 실패 (네트워크 확인). 나중에 다시 실행해도 됩니다." }
if ($missing) {
    Warn "토스 키가 없어 연결 점검을 건너뜁니다: $($missing -join ', ')  → 키를 받은 뒤 setup.bat을 다시 실행하세요."
} else {
    & (Join-Path $target ".venv\Scripts\toss-trader.exe") check
    if ($LASTEXITCODE -ne 0) { Warn "점검에서 문제가 보고됐습니다. 위 내용을 확인하세요 (허용 IP·키·화이트리스트)." }
}

# ------------------------------------------------------------------ 9. 시작
Step 9 "서비스 시작 · 대시보드"
if (-not $missing) {
    & $nssm start toss-trader | Out-Null
    Start-Sleep -Seconds 3
    Info "서비스 상태: $(& $nssm status toss-trader)"
} else {
    Info "토스 키를 넣기 전이라 서비스는 시작하지 않았습니다."
}
Start-ScheduledTask -TaskPath "\toss-trader\" -TaskName "dashboard" -ErrorAction SilentlyContinue
# 바탕화면 바로가기는 install_windows.ps1이 만든다. 서버가 응답할 때까지(최대 20초) 기다렸다가 브라우저를 연다.
for ($i = 0; $i -lt 20; $i++) {
    try { $tcp = New-Object Net.Sockets.TcpClient; $tcp.Connect("127.0.0.1", 8765); $tcp.Close(); break } catch { Start-Sleep -Seconds 1 }
}
Start-Process "http://127.0.0.1:8765/"

Write-Host ""
Write-Host "==============================================" -ForegroundColor Green
Write-Host " 설치 완료" -ForegroundColor Green
Write-Host "==============================================" -ForegroundColor Green
Write-Host "  대시보드: 바탕화면 '자동매매 대시보드' (http://127.0.0.1:8765) — 꺼져 있어도 바로가기가 다시 켭니다"
Write-Host "  처음 설치면 '관찰' 모드입니다(장중 15분마다 근거 카드만 만들고 주문은 안 함). 다시 실행한 경우 기존 모드 유지."
Write-Host "  다음 단계: 며칠 지켜본 뒤 대시보드에서 '페이퍼'로 바꾸고 10거래일 운영 (docs\OPERATIONS.md)"
Write-Host "  PC 설정 권장: 절전 끄기, 업데이트 사용 시간 08:00~21:00, 유선 네트워크 (README 참고)"
Write-Host "  업데이트: update.bat 더블클릭"
