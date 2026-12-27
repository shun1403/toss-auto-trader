<#
.SYNOPSIS
  toss-trader 서비스·예약 작업 등록 (계획서 11절, Task 15-1). 보통은 setup.bat이 이 스크립트를 부른다.

.DESCRIPTION
  1. trader에 '일괄 작업으로 로그온' 권한 부여, 디렉터리·비밀 파일 권한(icacls: 상속 해제, trader·관리자만 읽기)
  2. NSSM으로 트레이더 서비스 등록(부팅 시 자동 시작, 비정상 종료 시 재시작)
  3. 작업 스케줄러 등록: news_job(08:30, 장중 09:00부터 30분마다), market_job(장중 09:00부터 30분마다), forecast_job(14:40),
     healthcheck·ip_watch(5분), backup·daily_report(16:00), notify_agent(로그온 시),
     dashboard(로그온 시 + 1분마다 확인해 꺼져 있으면 다시 켬), (선택) telegram_bot
     바탕화면 '자동매매 대시보드' 바로가기(꺼져 있으면 켠 뒤 브라우저를 연다)
  4. 시간 동기화 설정(NTP 1시간마다, 바로 한 번 동기화)
  5. 전원·업데이트 설정 점검 출력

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
    [switch]$SkipPowerTips,
    [switch]$SkipTimeSync,
    [switch]$ResetServicePassword   # 암호를 묻지 않고 새 임의 암호로 바꿔 서비스·예약 작업을 다시 등록(update.bat이 사용)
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
if (-not $Credential -and $ResetServicePassword) {
    # trader는 사람이 로그인하지 않는 계정이라 암호를 아무도 모른다. 새 임의 암호로 바꾸고 그 암호로 전부 다시 등록한다.
    Add-Type -AssemblyName System.Web
    $secure = ConvertTo-SecureString ([System.Web.Security.Membership]::GeneratePassword(24, 4)) -AsPlainText -Force
    Set-LocalUser -Name $ServiceUser -Password $secure
    $Credential = New-Object System.Management.Automation.PSCredential("$env:COMPUTERNAME\$ServiceUser", $secure)
    Write-Host "  '$ServiceUser' 암호를 새 임의 암호로 바꿨습니다"
}
if (-not $Credential) {
    $Credential = Get-Credential -UserName "$env:COMPUTERNAME\$ServiceUser" -Message "서비스·예약 작업을 실행할 '$ServiceUser' 계정 암호"
}
$password = $Credential.GetNetworkCredential().Password

# 암호로 등록한 예약 작업은 '일괄 작업으로 로그온' 권한이 있어야 실행된다(없으면 0x80070569로 시작조차 안 됨).
# 서비스 로그온 권한은 NSSM이 주지만 이 권한은 아무도 주지 않으므로 LSA API로 직접 추가한다(기존 보유자는 그대로).
Add-Type -TypeDefinition @"
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
public static class TossLsaRights {
    [StructLayout(LayoutKind.Sequential)]
    struct LSA_UNICODE_STRING { public ushort Length; public ushort MaximumLength; public IntPtr Buffer; }
    [StructLayout(LayoutKind.Sequential)]
    struct LSA_OBJECT_ATTRIBUTES { public int Length; public IntPtr RootDirectory; public IntPtr ObjectName; public uint Attributes; public IntPtr SecurityDescriptor; public IntPtr SecurityQualityOfService; }
    [DllImport("advapi32.dll")] static extern uint LsaOpenPolicy(IntPtr systemName, ref LSA_OBJECT_ATTRIBUTES attrs, uint access, out IntPtr handle);
    [DllImport("advapi32.dll")] static extern uint LsaAddAccountRights(IntPtr handle, byte[] sid, LSA_UNICODE_STRING[] rights, uint count);
    [DllImport("advapi32.dll")] static extern uint LsaClose(IntPtr handle);
    [DllImport("advapi32.dll")] static extern int LsaNtStatusToWinError(uint status);
    public static void Add(byte[] sid, string right) {
        var attrs = new LSA_OBJECT_ATTRIBUTES();
        IntPtr handle;
        uint st = LsaOpenPolicy(IntPtr.Zero, ref attrs, 0x810, out handle);  // POLICY_LOOKUP_NAMES | POLICY_CREATE_ACCOUNT
        if (st != 0) throw new Win32Exception(LsaNtStatusToWinError(st));
        var s = new LSA_UNICODE_STRING();
        s.Buffer = Marshal.StringToHGlobalUni(right);
        s.Length = (ushort)(right.Length * 2);
        s.MaximumLength = (ushort)(s.Length + 2);
        try {
            st = LsaAddAccountRights(handle, sid, new[] { s }, 1);
            if (st != 0) throw new Win32Exception(LsaNtStatusToWinError(st));
        } finally { Marshal.FreeHGlobal(s.Buffer); LsaClose(handle); }
    }
}
"@
$sid = (Get-LocalUser -Name $ServiceUser).SID
$sidBytes = New-Object byte[] $sid.BinaryLength
$sid.GetBinaryForm($sidBytes, 0)
[TossLsaRights]::Add($sidBytes, "SeBatchLogonRight")
Write-Host "'$ServiceUser'에 일괄 작업으로 로그온 권한 부여 (예약 작업 실행용)"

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
function Register-TraderTask([string]$Name, [string]$Arguments, $Trigger, [string]$Exe = $Python, [switch]$Interactive,
                             [switch]$LongRunning) {
    $action = New-ScheduledTaskAction -Execute $Exe -Argument $Arguments -WorkingDirectory $InstallDir
    # 배터리 전원이어도 실행(기본값은 건너뜀), 상시 실행 작업(대시보드·알림·텔레그램)은 시간 제한 없음
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Minutes ($(if ($Interactive -or $LongRunning) { 0 } else { 30 })))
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
    # 장중 반복: 평일 09:00부터 30분마다 15:00까지 (strategy.toml의 판단 시각마다 분석 결과가 30분 안쪽으로 새로움)
    function WeeklyIntraday($hhmm) {
        $t = Weekly $hhmm
        $t.Repetition = (New-ScheduledTaskTrigger -Once -At $hhmm -RepetitionInterval (New-TimeSpan -Minutes 30) `
            -RepetitionDuration (New-TimeSpan -Hours 6)).Repetition
        $t
    }
    # 이전 버전의 오후 1회 뉴스 작업은 장중 반복 작업으로 바뀌었다
    Unregister-ScheduledTask -TaskName "news_job_afternoon" -TaskPath "\toss-trader\" -Confirm:$false -ErrorAction SilentlyContinue
    Register-TraderTask "news_job_morning" "-m toss_trader.insights.news_job" (Weekly "08:30")
    Register-TraderTask "news_job_intraday" "-m toss_trader.insights.news_job" (WeeklyIntraday "09:00")
    Register-TraderTask "market_job" "-m toss_trader.insights.market_job" (WeeklyIntraday "09:00")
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
    # 대시보드: 로그온 때 켜고, 1분마다 다시 깨운다. 이 작업으로 이미 돌고 있으면 새 실행은 무시되고(IgnoreNew),
    # 바로가기로 켜져 있으면 포트 응답을 보고 바로 끝난다(같은 포트로 두 번 뜨지 않음). 꺼졌거나 죽었으면 1분 안에 다시 뜬다.
    # 서비스로 돌리지 않는 이유: 대시보드는 비밀 파일을 읽지 못하는 로그온 사용자 권한으로 돌아야 하기 때문이다.
    $dashTriggers = @(
        (New-ScheduledTaskTrigger -AtLogOn),
        (New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 1))
    )
    Register-TraderTask "dashboard" "-m toss_trader.control dashboard --no-browser" $dashTriggers -Exe $Pythonw -Interactive
    if ($WithTelegram) {
        Register-TraderTask "telegram_bot" "-m toss_trader.telegram_bot" (New-ScheduledTaskTrigger -AtStartup) -LongRunning
    }
}

# ------------------------------------------------------------------ 4-2. 바탕화면 바로가기
# '자동매매 대시보드': 서버가 떠 있으면 브라우저만 열고, 꺼져 있으면 창 없이 띄운 뒤 연다(dashboard.bat과 같은 동작).
# 이전 버전의 .url 바로가기는 주소만 열어서 서버가 꺼져 있으면 오류 화면이 나왔다 → 지우고 새로 만든다.
Write-Step "4-2. 바탕화면 바로가기 (자동매매 대시보드)"
try {
    $desktop = [Environment]::GetFolderPath("CommonDesktopDirectory")
    Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $desktop "자동매매 대시보드.url")
    # WScript.Shell은 한글 파일 이름을 깨뜨릴 수 있어 영문 이름으로 만든 뒤 이름을 바꾼다
    $tmpLnk = Join-Path $desktop "toss-trader-dashboard.lnk"
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($tmpLnk)
    $shortcut.TargetPath = $Pythonw
    $shortcut.Arguments = "-m toss_trader.control dashboard --ensure"
    $shortcut.WorkingDirectory = $InstallDir
    $shortcut.Description = "toss-auto-trader dashboard"
    $shortcut.Save()
    Move-Item -Force $tmpLnk (Join-Path $desktop "자동매매 대시보드.lnk")
    Write-Host "  바탕화면에 '자동매매 대시보드' 바로가기를 만들었습니다"
} catch {
    Write-Host "  ! 바로가기를 만들지 못했습니다 ($($_.Exception.Message)). $InstallDir\dashboard.bat을 대신 쓰세요" -ForegroundColor Yellow
}

# ------------------------------------------------------------------ 5. 시간 동기화
# PC 시계가 토스 서버와 몇 초 넘게 다르면 매수 중지가 걸린다(risk.toml max_clock_skew_sec).
# Windows 기본 동기화는 며칠에 한 번이라 그사이 몇 초씩 틀어진다 → 1시간마다 동기화하도록 바꾸고 지금 한 번 맞춘다.
if (-not $SkipTimeSync) {
    Write-Step "5. 시간 동기화 (1시간마다 · time.windows.com, kr.pool.ntp.org)"
    $prev = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    Set-Service w32time -StartupType Automatic
    Start-Service w32time -ErrorAction SilentlyContinue
    w32tm /config /manualpeerlist:"time.windows.com,0x9 kr.pool.ntp.org,0x9" /syncfromflags:manual /update | Out-Null
    Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\TimeProviders\NtpClient" `
        -Name SpecialPollInterval -Value 3600 -Type DWord
    Restart-Service w32time -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    w32tm /resync /force | Out-Null
    if ($LASTEXITCODE -eq 0) { Write-Host "  지금 시계를 맞췄습니다" } else { Write-Host "  ! 동기화 실패 — 설정 > 시간 및 언어 > 날짜 및 시간 > '지금 동기화'를 눌러 주세요" -ForegroundColor Yellow }
    $ErrorActionPreference = $prev
}

# ------------------------------------------------------------------ 6. 전원·업데이트 점검
if (-not $SkipPowerTips) {
    Write-Step "6. PC 설정 점검 (계획서 11.3)"
    Write-Host "절전·최대 절전 끄기 (관리자):"
    Write-Host "  powercfg /change standby-timeout-ac 0"
    Write-Host "  powercfg /change hibernate-timeout-ac 0"
    Write-Host "  powercfg /h off"
    Write-Host "추가 확인: Windows 업데이트 사용 시간 08:00~21:00, BIOS 'Restore on AC Power Loss = Power On', 유선 네트워크"
}
Write-Host "`n서비스·예약 작업 등록 완료" -ForegroundColor Green
