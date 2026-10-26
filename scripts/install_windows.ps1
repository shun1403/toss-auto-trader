<#
.SYNOPSIS
  toss-trader 서비스·예약 작업 등록 (계획서 11절, Task 15-1). 보통은 setup.bat이 이 스크립트를 부른다.

.DESCRIPTION
  1. 디렉터리·비밀 파일 권한(icacls: 상속 해제, trader·관리자만 읽기)
  2. NSSM으로 트레이더 서비스 등록(부팅 시 자동 시작, 비정상 종료 시 재시작)
  3. 작업 스케줄러 등록: news_job(08:30·14:25), market_job(14:30), forecast_job(14:40),
     healthcheck·ip_watch(5분), backup·daily_report(16:00), notify_agent·dashboard(로그온 시), (선택) telegram_bot
  4. 전원·업데이트 설정 점검 출력

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -NssmPath C:\toss-trader\tools\nssm\nssm.exe
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "C:\toss-trader",
    [string]$SecretsDir = "C:\ProgramData\toss-trader",
    [string]$ServiceName = "toss-trader",
    [string]$ServiceUser = "trader",
    [string]$NssmPath = "nssm.exe",
    [string]$Python = "",
    [System.Management.Automation.PSCredential]$Credential = $null,
    [switch]$SkipService,
    [switch]$SkipTasks,
    [switch]$WithTelegram,   # Task 19: secrets.env에 TELEGRAM_BOT_TOKEN·TELEGRAM_CHAT_ID를 채운 뒤
    [switch]$SkipPowerTips
)

$ErrorActionPreference = "Stop"

function Write-Step($msg) { Write-Host "`n== $msg" -ForegroundColor Cyan }

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "관리자 권한 PowerShell에서 실행하세요."
}
if (-not $Python) { $Python = Join-Path $InstallDir ".venv\Scripts\python.exe" }
if (-not (Test-Path $Python)) { throw "가상환경이 없습니다: $Python  (setup.bat을 먼저 실행하세요)" }
$Pythonw = Join-Path (Split-Path $Python) "pythonw.exe"

# ------------------------------------------------------------------ 1. 사용자
Write-Step "1. 전용 사용자 확인 ($ServiceUser)"
if (-not (Get-LocalUser -Name $ServiceUser -ErrorAction SilentlyContinue)) {
    throw "로컬 사용자 '$ServiceUser'가 없습니다. setup.bat으로 설치하면 자동으로 만들어집니다."
}
if (-not $Credential) {
    $Credential = Get-Credential -UserName "$env:COMPUTERNAME\$ServiceUser" -Message "서비스·예약 작업을 실행할 '$ServiceUser' 계정 암호"
}
$password = $Credential.GetNetworkCredential().Password

# ------------------------------------------------------------------ 2. 디렉터리·권한
Write-Step "2. 디렉터리와 비밀 파일 권한"
foreach ($d in @("state", "state\insights", "state\private", "logs", "reports", "reports\daily", "reports\evidence", "reports\backtest", "reports\validation")) {
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir $d) | Out-Null
}
New-Item -ItemType Directory -Force -Path $SecretsDir | Out-Null
$secrets = Join-Path $SecretsDir "secrets.env"
if (-not (Test-Path $secrets)) {
    [IO.File]::WriteAllLines($secrets, @("TOSS_CLIENT_ID=", "TOSS_CLIENT_SECRET=", "NAVER_CLIENT_ID=", "NAVER_CLIENT_SECRET=", "LLM_API_KEY="),
        (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "비밀 파일 양식을 만들었습니다: $secrets (값을 채우세요)" -ForegroundColor Yellow
}
# 상속 해제 + trader 읽기 + 관리자 전체
icacls $SecretsDir /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "${ServiceUser}:(OI)(CI)R" | Out-Null
# state\: 대시보드·notify_agent는 로그온 사용자(UAC로 관리자 권한 없이)로 돌기 때문에 그 사용자에게도 수정 권한을 준다
$DesktopUser = "$env:USERDOMAIN\$env:USERNAME"
$state = Join-Path $InstallDir "state"
icacls $state /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "${ServiceUser}:(OI)(CI)M" "${DesktopUser}:(OI)(CI)M" | Out-Null
# state\private\ (토큰): 상속 해제 + trader·관리자만
icacls (Join-Path $state "private") /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "${ServiceUser}:(OI)(CI)M" | Out-Null
Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $state "token.json"), (Join-Path $state "token.json.lock"), (Join-Path $state "token.tmp")
foreach ($d in @("logs", "reports")) {
    icacls (Join-Path $InstallDir $d) /grant "${ServiceUser}:(OI)(CI)M" | Out-Null
}
Copy-Item -Force (Join-Path $InstallDir "docs\VALIDATION_TEMPLATE.md") (Join-Path $InstallDir "reports\validation\template.md") -ErrorAction SilentlyContinue
[Environment]::SetEnvironmentVariable("TOSS_TRADER_SECRETS_FILE", $secrets, "Machine")
$env:TOSS_TRADER_SECRETS_FILE = $secrets
Write-Host "권한 설정 완료 (secrets.env, state\private\token.json은 $ServiceUser·관리자만 접근)"

# ------------------------------------------------------------------ 3. 서비스
if (-not $SkipService) {
    Write-Step "3. NSSM 서비스 등록 ($ServiceName)"
    $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    & $NssmPath stop $ServiceName 2>$null | Out-Null
    & $NssmPath remove $ServiceName confirm 2>$null | Out-Null
    $ErrorActionPreference = $prev
    & $NssmPath install $ServiceName $Python "-m" "toss_trader.main" | Out-Null
    & $NssmPath set $ServiceName DisplayName "toss-auto-trader" | Out-Null
    & $NssmPath set $ServiceName AppDirectory $InstallDir | Out-Null
    & $NssmPath set $ServiceName AppEnvironmentExtra "TOSS_TRADER_SECRETS_FILE=$secrets" "PYTHONIOENCODING=utf-8" "PYTHONUTF8=1" | Out-Null
    & $NssmPath set $ServiceName ObjectName ".\$ServiceUser" $password | Out-Null
    & $NssmPath set $ServiceName Start SERVICE_AUTO_START | Out-Null
    & $NssmPath set $ServiceName AppExit Default Restart | Out-Null
    & $NssmPath set $ServiceName AppRestartDelay 10000 | Out-Null
    & $NssmPath set $ServiceName AppStdout (Join-Path $InstallDir "logs\service.out.log") | Out-Null
    & $NssmPath set $ServiceName AppStderr (Join-Path $InstallDir "logs\service.err.log") | Out-Null
    & $NssmPath set $ServiceName AppRotateFiles 1 | Out-Null
    & $NssmPath set $ServiceName AppRotateBytes 5000000 | Out-Null
    Write-Host "서비스 등록 완료. 시작: nssm start $ServiceName"
}

# ------------------------------------------------------------------ 4. 예약 작업
function Register-TraderTask([string]$Name, [string]$Arguments, $Trigger, [string]$Exe = $Python, [switch]$Interactive) {
    $action = New-ScheduledTaskAction -Execute $Exe -Argument $Arguments -WorkingDirectory $InstallDir
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit (New-TimeSpan -Minutes ($(if ($Interactive) { 0 } else { 30 })))
    if ($Interactive) {
        $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
        Register-ScheduledTask -TaskName $Name -TaskPath "\toss-trader\" -Action $action -Trigger $Trigger -Settings $settings `
            -Principal $principal -Force | Out-Null
    } else {
        Register-ScheduledTask -TaskName $Name -TaskPath "\toss-trader\" -Action $action -Trigger $Trigger -Settings $settings `
            -User "$env:COMPUTERNAME\$ServiceUser" -Password $password -RunLevel Limited -Force | Out-Null
    }
    Write-Host "  등록: $Name"
}

if (-not $SkipTasks) {
    Write-Step "4. 작업 스케줄러 등록 (평일, 사용자 로그온 여부와 관계없이 실행)"
    $weekdays = @("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
    function Weekly($hhmm) { New-ScheduledTaskTrigger -Weekly -DaysOfWeek $weekdays -At $hhmm }
    function Every5Min { New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 5) }
    Register-TraderTask "news_job_morning" "-m toss_trader.insights.news_job" (Weekly "08:30")
    Register-TraderTask "news_job_afternoon" "-m toss_trader.insights.news_job" (Weekly "14:25")
    Register-TraderTask "market_job" "-m toss_trader.insights.market_job" (Weekly "14:30")
    $fpy = Join-Path $InstallDir "forecast\.venv\Scripts\python.exe"
    if (Test-Path $fpy) {
        Register-TraderTask "forecast_job" "forecast\forecast_job.py --base-dir `"$InstallDir`"" (Weekly "14:40") -Exe $fpy
    } else {
        Write-Host "  건너뜀: forecast_job (Timestral 가상환경 없음 — L3는 처음에 shadow라 없어도 동작)"
    }
    Register-TraderTask "healthcheck" "scripts\healthcheck.py" (Every5Min)
    Register-TraderTask "ip_watch" "scripts\ip_watch.py" (Every5Min)
    Register-TraderTask "backup" "scripts\backup.py" (Weekly "16:00")
    Register-TraderTask "daily_report" "scripts\daily_report.py" (Weekly "16:01")
    Register-TraderTask "notify_agent" "-m toss_trader.notify_agent" (New-ScheduledTaskTrigger -AtLogOn) -Exe $Pythonw -Interactive
    Register-TraderTask "dashboard" "-m toss_trader.control dashboard --no-browser" (New-ScheduledTaskTrigger -AtLogOn) -Exe $Pythonw -Interactive
    if ($WithTelegram) {
        Register-TraderTask "telegram_bot" "-m toss_trader.telegram_bot" (New-ScheduledTaskTrigger -AtStartup)
    }
}

# ------------------------------------------------------------------ 5. 전원·업데이트 점검
if (-not $SkipPowerTips) {
    Write-Step "5. PC 설정 점검 (계획서 11.3)"
    Write-Host "절전·최대 절전 끄기 (관리자):"
    Write-Host "  powercfg /change standby-timeout-ac 0"
    Write-Host "  powercfg /change hibernate-timeout-ac 0"
    Write-Host "  powercfg /h off"
    Write-Host "시간 동기화(서버 Date와 2초 넘게 차이 나면 매수 중지):"
    Write-Host "  w32tm /config /manualpeerlist:`"time.windows.com kr.pool.ntp.org`" /syncfromflags:manual /update"
    Write-Host "추가 확인: Windows 업데이트 사용 시간 08:00~21:00, BIOS 'Restore on AC Power Loss = Power On', 유선 네트워크"
}
Write-Host "`n서비스·예약 작업 등록 완료" -ForegroundColor Green
