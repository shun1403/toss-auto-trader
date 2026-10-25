<#
.SYNOPSIS
  toss-trader Windows 설치 (계획서 11절, Task 15-1). 관리자 PowerShell에서 실행한다.

.DESCRIPTION
  1. 전용 로컬 사용자(trader) 생성 안내
  2. 디렉터리·비밀 파일 권한(icacls: 상속 해제, trader·관리자만 읽기)
  3. NSSM으로 트레이더 서비스 등록(부팅 시 자동 시작, 비정상 종료 시 재시작)
  4. 작업 스케줄러 등록: news_job(08:30·14:25), market_job(14:30), forecast_job(14:40),
     healthcheck·ip_watch(5분), backup·daily_report(16:00), notify_agent(로그온 시)
  5. 전원·업데이트 설정 점검 출력

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -NssmPath C:\tools\nssm.exe
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "C:\toss-trader",
    [string]$SecretsDir = "C:\ProgramData\toss-trader",
    [string]$ServiceName = "toss-trader",
    [string]$ServiceUser = "trader",
    [string]$NssmPath = "nssm.exe",
    [switch]$SkipService,
    [switch]$SkipTasks,
    [switch]$WithTelegram   # Task 19: secrets.env에 TELEGRAM_BOT_TOKEN·TELEGRAM_CHAT_ID를 채운 뒤
)

$ErrorActionPreference = "Stop"

function Assert-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw "관리자 권한 PowerShell에서 실행하세요."
    }
}

function Write-Step($msg) { Write-Host "`n== $msg" -ForegroundColor Cyan }

Assert-Admin

# ------------------------------------------------------------------ 1. 사용자
Write-Step "1. 전용 사용자 확인 ($ServiceUser)"
if (-not (Get-LocalUser -Name $ServiceUser -ErrorAction SilentlyContinue)) {
    Write-Host "로컬 사용자 '$ServiceUser'가 없습니다. 표준 권한 사용자로 만드세요:" -ForegroundColor Yellow
    Write-Host "  `$pw = Read-Host -AsSecureString '새 암호'"
    Write-Host "  New-LocalUser -Name $ServiceUser -Password `$pw -PasswordNeverExpires -UserMayNotChangePassword"
    Write-Host "그 다음 이 스크립트를 다시 실행하세요."
    exit 1
}
$cred = Get-Credential -UserName "$env:COMPUTERNAME\$ServiceUser" -Message "서비스·예약 작업을 실행할 '$ServiceUser' 계정 암호"

# ------------------------------------------------------------------ 2. 디렉터리·권한
Write-Step "2. 디렉터리와 비밀 파일 권한"
foreach ($d in @("state", "state\insights", "logs", "reports", "reports\daily", "reports\evidence", "reports\backtest", "reports\validation")) {
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir $d) | Out-Null
}
New-Item -ItemType Directory -Force -Path $SecretsDir | Out-Null
$secrets = Join-Path $SecretsDir "secrets.env"
if (-not (Test-Path $secrets)) {
    @(
        "TOSS_CLIENT_ID=",
        "TOSS_CLIENT_SECRET=",
        "# TOSS_ACCOUNT_SEQ=  (BROKERAGE 계좌가 여러 개일 때 전용 계좌 지정)",
        "NAVER_CLIENT_ID=",
        "NAVER_CLIENT_SECRET=",
        "LLM_API_KEY="
    ) | Set-Content -Path $secrets -Encoding UTF8
    Write-Host "비밀 파일 양식을 만들었습니다: $secrets (값을 채우세요)" -ForegroundColor Yellow
}
# 상속 해제 + trader 읽기 + 관리자 전체
icacls $SecretsDir /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "${ServiceUser}:(OI)(CI)R" | Out-Null
$state = Join-Path $InstallDir "state"
icacls $state /inheritance:r /grant:r "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "${ServiceUser}:(OI)(CI)M" | Out-Null
foreach ($d in @("logs", "reports")) {
    icacls (Join-Path $InstallDir $d) /grant "${ServiceUser}:(OI)(CI)M" | Out-Null
}
Copy-Item -Force (Join-Path $InstallDir "docs\VALIDATION_TEMPLATE.md") (Join-Path $InstallDir "reports\validation\template.md") -ErrorAction SilentlyContinue
Write-Host "권한 설정 완료 (secrets.env, state\token.json은 $ServiceUser·관리자만 접근)"

$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) { throw "uv가 없습니다. https://docs.astral.sh/uv/ 에서 설치하세요." }
Push-Location $InstallDir
& $uv sync --frozen
Pop-Location
$env:TOSS_TRADER_SECRETS_FILE = $secrets
[Environment]::SetEnvironmentVariable("TOSS_TRADER_SECRETS_FILE", $secrets, "Machine")

# ------------------------------------------------------------------ 3. 서비스
if (-not $SkipService) {
    Write-Step "3. NSSM 서비스 등록 ($ServiceName)"
    & $NssmPath stop $ServiceName 2>$null | Out-Null
    & $NssmPath remove $ServiceName confirm 2>$null | Out-Null
    & $NssmPath install $ServiceName $uv "run" "python" "-m" "toss_trader.main"
    & $NssmPath set $ServiceName AppDirectory $InstallDir
    & $NssmPath set $ServiceName AppEnvironmentExtra "TOSS_TRADER_SECRETS_FILE=$secrets" "PYTHONIOENCODING=utf-8"
    & $NssmPath set $ServiceName ObjectName "$env:COMPUTERNAME\$ServiceUser" $cred.GetNetworkCredential().Password
    & $NssmPath set $ServiceName Start SERVICE_AUTO_START
    & $NssmPath set $ServiceName AppExit Default Restart
    & $NssmPath set $ServiceName AppRestartDelay 10000
    & $NssmPath set $ServiceName AppStdout (Join-Path $InstallDir "logs\service.out.log")
    & $NssmPath set $ServiceName AppStderr (Join-Path $InstallDir "logs\service.err.log")
    & $NssmPath set $ServiceName AppRotateFiles 1
    & $NssmPath set $ServiceName AppRotateBytes 5000000
    Write-Host "서비스 등록 완료. 시작: nssm start $ServiceName  (처음에는 config\app.toml의 mode=observe 또는 paper 확인)"
}

# ------------------------------------------------------------------ 4. 예약 작업
function Register-TraderTask([string]$Name, [string]$Arguments, $Trigger, [string]$Exe = $uv, [switch]$Interactive) {
    $action = New-ScheduledTaskAction -Execute $Exe -Argument $Arguments -WorkingDirectory $InstallDir
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
    if ($Interactive) {
        $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive
        Register-ScheduledTask -TaskName "toss-trader\$Name" -Action $action -Trigger $Trigger -Settings $settings -Principal $principal -Force | Out-Null
    } else {
        Register-ScheduledTask -TaskName "toss-trader\$Name" -Action $action -Trigger $Trigger -Settings $settings `
            -User "$env:COMPUTERNAME\$ServiceUser" -Password $cred.GetNetworkCredential().Password -RunLevel Limited -Force | Out-Null
    }
    Write-Host "  등록: $Name"
}

if (-not $SkipTasks) {
    Write-Step "4. 작업 스케줄러 등록 (평일, 사용자 로그온 여부와 관계없이 실행)"
    $weekdays = @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
    function Weekly($hhmm) { New-ScheduledTaskTrigger -Weekly -DaysOfWeek $weekdays -At $hhmm }
    function Every5Min {
        $t = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5)
        return $t
    }
    Register-TraderTask "news_job_morning" "run python -m toss_trader.insights.news_job" (Weekly "08:30")
    Register-TraderTask "news_job_afternoon" "run python -m toss_trader.insights.news_job" (Weekly "14:25")
    Register-TraderTask "market_job" "run python -m toss_trader.insights.market_job" (Weekly "14:30")
    $fpy = Join-Path $InstallDir "forecast\.venv\Scripts\python.exe"
    Register-TraderTask "forecast_job" "forecast\forecast_job.py --base-dir `"$InstallDir`"" (Weekly "14:40") -Exe $fpy
    Register-TraderTask "healthcheck" "run python scripts\healthcheck.py" (Every5Min)
    Register-TraderTask "ip_watch" "run python scripts\ip_watch.py" (Every5Min)
    Register-TraderTask "backup" "run python scripts\backup.py" (Weekly "16:00")
    Register-TraderTask "daily_report" "run python scripts\daily_report.py" (Weekly "16:01")
    Register-TraderTask "notify_agent" "run python -m toss_trader.notify_agent" (New-ScheduledTaskTrigger -AtLogOn) -Interactive
    if ($WithTelegram) {
        Register-TraderTask "telegram_bot" "run python -m toss_trader.telegram_bot" (New-ScheduledTaskTrigger -AtStartup)
    }
}

# ------------------------------------------------------------------ 5. 전원·업데이트 점검
Write-Step "5. PC 설정 점검 (계획서 11.3)"
Write-Host "아래 명령으로 절전·최대 절전을 끄세요 (관리자):"
Write-Host "  powercfg /change standby-timeout-ac 0"
Write-Host "  powercfg /change hibernate-timeout-ac 0"
Write-Host "  powercfg /h off"
Write-Host "현재 절전 상태:"
powercfg /a
Write-Host "`n시간 동기화(서버 Date와 2초 넘게 차이 나면 매수 중지):"
Write-Host "  w32tm /config /manualpeerlist:`"time.windows.com kr.pool.ntp.org`" /syncfromflags:manual /update"
w32tm /query /status 2>$null
Write-Host "`n추가 확인: Windows 업데이트 사용 시간 08:00~21:00, BIOS 'Restore on AC Power Loss = Power On', 유선 네트워크"
Write-Host "토스증권 WTS → 설정 → Open API → 허용 IP에 현재 공인 IP 등록:"
try { (Invoke-RestMethod -Uri "https://api.ipify.org" -TimeoutSec 5) } catch { Write-Host "(공인 IP 조회 실패)" }
Write-Host "`n설치 완료. 다음: uv run toss-trader check → 페이퍼 운영(Task 15-4)" -ForegroundColor Green
