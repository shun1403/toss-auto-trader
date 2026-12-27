# toss-auto-trader

토스증권 Open API로 **사용자가 명시적으로 편입한 돈(최초 배정금 100,000원 + 나중에 대시보드에서 늘린 금액)과 그 수익만** 운용하는 근거 기반 자동매매 시스템입니다.
계좌에 돈이 더 들어와도 스스로 쓰지 않습니다. 격리해 두고, 사용자가 대시보드에서 편입해야만 운용 자금이 됩니다.

- 대상: 국내 주식형 ETF 1종목 (기본 TIGER 코리아밸류업 496080), 정수 주, 지정가
- 판단: 추세(필수) + 시장 흐름 + Timestral 예측 + 뉴스·이벤트 거부권 → 매일 근거 카드로 기록
- 안전: 독립 위험 게이트, 내부 원장·대사, 외부 입금 격리, 킬 스위치, 모르면 사지 않음(fail closed)
- 운영: 집 PC (Windows) — 원클릭 설치, 브라우저 대시보드

> 이 시스템은 손실 통제와 실행 정확성을 목표로 하며 **수익을 보장하지 않습니다.**
> 처음에는 **관찰 모드**로 설치되어 실제 주문을 하지 않습니다.

<p align="center"><img src="docs/images/dashboard-desktop-light.png" width="860" alt="대시보드"></p>

---

## 빠른 시작 (Windows)

### 1. 미리 준비할 것 (사람만 할 수 있는 일)

| 준비물 | 어디서 | 비고 |
|---|---|---|
| 토스증권 Open API 키 | 토스증권 WTS → 설정 → Open API | Client ID / Secret |
| Claude API 키 | [Anthropic Console](https://console.anthropic.com) → Billing 충전 → API Keys | 뉴스 위험 분류용, 한 달 수백 원 수준 |
| (선택) 네이버 검색 API 키 | [네이버 개발자센터](https://developers.naver.com) → 애플리케이션 등록 → 검색 | 없으면 키가 필요 없는 구글 뉴스 RSS로 자동 수집 |
| 자동매매 전용 계좌 | 토스증권 | 처음에는 100,000원만 입금, 미수·신용 끄기. 금액은 나중에 대시보드에서 늘리거나 줄일 수 있음 |

키가 아직 없어도 설치는 할 수 있습니다. 설치 중 키 입력 단계에서 Enter로 건너뛰고, 키를 받은 뒤 `setup.bat`을 다시 실행하면 됩니다.

### 2. 내려받기

- **git이 있으면(권장, 업데이트가 쉬움)**
  ```powershell
  git clone https://github.com/shun1403/toss-auto-trader.git C:\toss-trader
  ```
- **git이 없으면:** GitHub 페이지의 **Code → Download ZIP** → 압축 풀기

### 3. `setup.bat` 더블클릭

관리자 권한을 한 번 물어본 뒤 아래를 **자동으로** 합니다.

1. 프로그램을 `C:\toss-trader`에 둡니다(다른 폴더에서 실행했으면 그리로 복사).
2. uv · Python 3.13 · NSSM을 설치합니다(`C:\toss-trader\tools`).
3. 의존성(`.venv`)을 설치합니다.
4. 서비스 전용 사용자 `trader`를 만듭니다(임의 암호, 로그인 화면에서 숨김).
5. 설정 파일(`config\*.toml`)을 기본값으로 만듭니다.
6. API 키를 입력받아 `C:\ProgramData\toss-trader\secrets.env`에 저장합니다(관리자·`trader`만 읽기 가능).
7. 트레이더 서비스와 예약 작업(뉴스·시장·예측·감시·백업·리포트·대시보드)을 등록합니다.
8. **공인 IP를 보여 줍니다 → 토스 WTS의 허용 IP에 등록하고 Enter** → API 스펙을 저장하고 연결을 점검합니다.
9. 서비스를 관찰 모드로 시작하고 대시보드를 엽니다. 바탕화면에 **"자동매매 대시보드"** 바로가기가 생깁니다.

### 4. 업데이트

`update.bat` 더블클릭 하나로 끝납니다(어느 폴더의 update.bat이든 `C:\toss-trader`를 업데이트).
최신 코드 받기(git) → 의존성 맞추기 → 설정의 옛 기본값만 새 기본값으로(직접 바꾼 값은 유지) → 서비스·예약 작업 다시 등록 → 서비스 시작.
API 키와 원장 DB는 그대로 둡니다. 따로 PowerShell 명령을 칠 필요가 없습니다.
ZIP으로 받은 경우에는 새 ZIP을 풀고 `setup.bat`을 다시 실행하면 같은 효과입니다.

---

## 대시보드

`http://127.0.0.1:8765` — 로그온하면 자동으로 켜지고, **꺼지거나 죽어도 1분 안에 스스로 다시 켜집니다.**
보안을 위해 **이 PC에서만** 열리고, 버튼 동작에는 서버가 시작할 때 만든 보안 토큰이 필요합니다.

**대시보드 열기:** 바탕화면 **"자동매매 대시보드"** 바로가기(또는 `C:\toss-trader\dashboard.bat`)를 실행합니다.
서버가 켜져 있으면 브라우저만 열고, 꺼져 있으면 창 없이 켠 뒤 브라우저를 엽니다. 검은 창이 남지 않고, 브라우저를 닫아도 서버는 계속 돕니다.
이미 설치한 PC는 `update.bat`을 한 번 실행하면 적용됩니다(재설치 필요 없음. 자세한 내용은 [docs/OPERATIONS.md](docs/OPERATIONS.md) 2-1절).

| 영역 | 보여 주는 것 |
|---|---|
| 상단 상태 칩 | 정상 / 매수 중지 / 전체 중지 · 모드 · 실주문 가능 여부 · 트레이더 실행 여부 · **긴급정지** 버튼 |
| 승인 요청 배너 | 승인 모드에서 판단이 나오면 주문 내용과 승인 마감(10분)까지 남은 시간 · **승인 / 거절** |
| 평가 자산 | 현금 + 보유 평가, 운용 원금 대비 손익(상승 빨강 ▲ / 하락 파랑 ▼), 자산 추이 그래프(표로 보기 지원) |
| 한도 미터 | 오늘 확정손익(한도 2,000원), 최고점 대비 낙폭(한도 5,000원) |
| 오늘의 근거 카드 | 추세·시장 흐름·Timestral·뉴스·이벤트·종목 상태별 통과/실패와 판단 사유 |
| 분석 작업·대사 | 뉴스·시장 지표·예측 결과의 최신 여부, 최근 대사 결과 |
| 주문·체결·알림 | 최근 주문 상태, 체결 내역, 경고·오류 |
| 운영 모드 | 관찰 / 페이퍼 / 승인 전환(자동은 설정 파일로만) |
| 운용 자금 | 운용 원금 · 지금 운용 자금 · 운용하지 않는 돈, **늘리기 / 줄이기**(금액 입력 → 변경 전후 미리 보기 → 확정), 변경 이력 |
| 격리된 입금 | 분배금으로 편입 / 제외 |
| 경고 배너 | 이벤트 일정 파일 만료 14일 전부터 경고, 만료돼 매수가 막히면 그 이유 |

### 운용 자금 늘리기·줄이기

- **늘리기:** 토스 앱으로 이 계좌에 먼저 입금한 뒤 '운용 자금' 카드의 **늘리기**를 누릅니다. 계좌에 실제로 있는 돈(격리된 입금, 전에 줄여 둔 돈)만 넣을 수 있고 숫자만 올릴 수는 없습니다. 관찰·페이퍼 모드는 계좌가 가상이라 입력한 금액을 가상 입금으로 기록합니다.
- **줄이기:** 전략 현금 일부를 '운용하지 않는 돈'으로 돌립니다. 현금이 모자라면(주식으로 들어가 있으면) 거부하고 이유를 보여 주며, 줄이려고 주식을 팔지 않습니다. 돌린 돈은 계좌에 그대로 있고, 토스 앱에서 빼 가도 됩니다.
- 바꾼 금액은 수익·손실·낙폭으로 세지 않습니다. 손익은 **운용 원금**(최초 배정금 + 늘린 금액 − 줄인 금액) 대비로 계산하고, 낙폭 한도의 기준인 최고점도 같이 옮깁니다.
- 변경은 트레이더가 계좌와 원장을 다시 맞춰 본(대사) 뒤에만 적용하고, 금액·시각·사유를 원장에 남깁니다. 트레이더가 꺼져 있으면 바꿀 수 없습니다.

<p align="center">
  <img src="docs/images/dashboard-desktop-dark.png" width="68%" alt="다크 모드">
  <img src="docs/images/dashboard-mobile.png" width="24%" alt="좁은 화면">
</p>

예시 데이터로 미리 보기(실제 DB·API를 건드리지 않음): `uv run python scripts/demo_dashboard.py`

밖에서는 텔레그램 봇(`/status`, `/stop`, 승인 버튼)을 씁니다. `secrets.env`에 `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`를 넣고 `setup.bat`을 다시 실행하면 등록됩니다.

---

## 운영 단계

| 단계 | 모드 | 할 일 | 넘어가는 조건 |
|---|---|---|---|
| 1 | 관찰 (설치 직후) | 매일 근거 카드 확인 | 근거가 납득됨 |
| 2 | 백테스트 | `scripts\backfill.py` → `scripts\backtest.py` | 비용 포함 손익 > 0, 최대 낙폭 < 10%, 거래 20회 이상 |
| 3 | 페이퍼 | 대시보드에서 '페이퍼'로 바꾸고 트레이더 재시작, 최소 10거래일 | 중복 주문·대사 오류·누락 0건, 긴급정지·재부팅 실습 |
| 4 | 실거래 경로 점검 | `live_trading = true`, `state\LIVE_ARMED`, 승인 모드 → `toss-trader path-check` 3회 | 접수·취소·대사 정상 |
| 5 | 승인 운영 | 매 주문 대시보드·텔레그램·CLI로 승인 | 10거래일 무사고 |
| 6 | 자동 | `config\app.toml`의 `mode = "auto"` (텔레그램 필수) | 사용자 판단 |

자세한 절차는 [docs/OPERATIONS.md](docs/OPERATIONS.md), 문제가 생기면 [docs/INCIDENT_RESPONSE.md](docs/INCIDENT_RESPONSE.md)를 봅니다.
실거래 전에는 [docs/VALIDATION_TEMPLATE.md](docs/VALIDATION_TEMPLATE.md)를 채웁니다. 전체 설계는 [docs/PLAN.md](docs/PLAN.md)입니다.
하프 켈리 비중 + 리밸런싱 성향(페이퍼 전용, 실제 데이터 검증 전)은 [docs/KELLY_REBALANCE.md](docs/KELLY_REBALANCE.md)에 있습니다.

### 실행 모드

| 모드 | 주문 | 바꾸는 방법 |
|---|---|---|
| `observe` 관찰 (기본) | 없음. 근거 카드만 기록 | 대시보드 또는 `toss-trader mode observe` |
| `paper` 페이퍼 | 내부 페이퍼 브로커(실제 시세로 체결 모사) | 대시보드 또는 `toss-trader mode paper` |
| `approve` 승인 | 실주문, 매 주문 승인(15:10 마감) | 대시보드 또는 `toss-trader mode approve` |
| `auto` 자동 | 실주문, 승인 없이 | `config\app.toml`의 `mode = "auto"` + 재시작 (텔레그램 도입 후) |

실주문은 세 조건이 모두 있어야 나갑니다: `config\app.toml`의 `live_trading = true`, `state\LIVE_ARMED` 파일, `approve`/`auto` 모드.
페이퍼 ↔ 실주문 모드 전환 뒤에는 트레이더를 재시작해야 합니다(`nssm restart toss-trader`).

---

## 매일 돌아가는 것

| 프로세스 | 실행 | 하는 일 |
|---|---|---|
| 트레이더 `toss_trader.main` | 서비스(상시) | 시세·주문 이벤트, 장중 판단(기본 09:15~15:00 15분마다), 위험 게이트, 주문, 대사, 장중 손절 |
| `news_job` | 평일 08:30, 09:00~15:00 30분마다 | 뉴스 수집(네이버 또는 구글 뉴스 RSS) → LLM 위험 분류(거부권만) |
| `market_job` | 평일 09:00~15:00 30분마다 | 지수·수급·해외·환율·변동성 지표 + 예측 입력 생성 |
| `forecast/forecast_job.py` | 평일 14:40 (별도 가상환경, 선택) | Timestral 5일 분포 예측 |
| `healthcheck`·`ip_watch` | 5분마다 | 트레이더 하트비트 감시, 공인 IP 변경 감지 |
| `backup`·`daily_report` | 평일 16:00 | SQLite 백업(14일), 일일 리포트 `reports\daily\` |
| `notify_agent`·대시보드 | 로그온 시 (대시보드는 1분마다 확인해 꺼져 있으면 다시 켬) | Windows 토스트 알림, 브라우저 대시보드 |
| `telegram_bot` | 부팅 시 (선택) | 외출 중 알림·명령·승인 |

트레이더는 분석 작업 결과(`state\insights\*.json`)를 읽기만 합니다. 분석 작업이 실패하거나 늦으면 해당 근거를 "실패"로 보고 사지 않습니다.

## CLI

```text
toss-trader status                 # 모드, 중지 상태, 전략 현금, 보유, 미체결, 오늘 손익, 근거 카드
toss-trader dashboard              # 브라우저 대시보드 (이 창에서 실행. 이미 켜져 있으면 브라우저만 엶)
toss-trader dashboard --ensure     # 대시보드 열기: 꺼져 있으면 창 없이 켠 뒤 브라우저를 엶 (바로가기·dashboard.bat이 쓰는 명령)
toss-trader stop                   # 긴급정지: 킬 스위치 + 미체결 전부 취소 (트레이더가 꺼져 있어도 동작)
toss-trader resume --confirm       # 중지 해제
toss-trader mode observe|paper|approve
toss-trader pending                # 승인 대기 주문
toss-trader approve <id> / reject <id>
toss-trader evidence [YYYY-MM-DD]  # 근거 카드
toss-trader classify <id> dividend|ignore
toss-trader check                  # API·화이트리스트 점검
toss-trader path-check             # 실거래 경로 점검 (체결 안 될 가격 1주 → 즉시 취소)
```

`C:\toss-trader`에서 `.venv\Scripts\toss-trader.exe <명령>` 또는 `uv run toss-trader <명령>`으로 실행합니다.

## Timestral 예측 (선택)

L3 예측은 처음에 shadow(기록만, 판단에 미사용)라서 설치하지 않아도 시스템이 동작합니다. 설치하려면:
1. `docs\THIRD_PARTY.md`의 가중치 라이선스 항목을 먼저 확인
2. `forecast\pyproject.toml` 주석의 절차로 `forecast\.venv` 생성
3. `setup.bat` 다시 실행 → `forecast_job` 예약 작업이 등록됨

## 개발 (어느 OS든)

```bash
uv sync
uv run pytest                              # 전체 테스트
uv run python scripts/check_forbidden.py   # 출금·이체·시장가 금지어 검사
uv run python scripts/demo_dashboard.py    # 예시 데이터 대시보드
```

## 저장소 구조

```text
setup.bat · update.bat · dashboard.bat     원클릭 설치·업데이트·대시보드
config/      설정 예시(*.example.toml), 이벤트 일정(events.toml)
src/toss_trader/
  dashboard/                  브라우저 대시보드(로컬 서버 + 화면)
  insights/                   market_job · news_job · llm_client · events · forecast_input · reader
  main.py                     트레이더 서비스
  evidence.py strategy.py     근거 결합·근거 카드·청산 규칙·Signal
  sizing.py                   하프 켈리 목표 비중·리밸런싱 판단 (순수 함수, 페이퍼 전용 성향)
  risk.py                     독립 위험 게이트 (ApprovedOrder 발급 유일 지점)
  execution.py approval.py    주문 상태 머신·승인
  paper_broker.py live_broker.py broker.py auth.py ws_client.py market_data.py
  ledger.py reconciliation.py capital.py kill_switch.py control.py notifier.py notify_agent.py telegram_bot.py
  backtest.py config.py logsetup.py money.py models.py runtime.py checks.py
forecast/    Timestral 전용(별도 가상환경): forecast_job.py, rolling.py
scripts/     setup.ps1, update.ps1, install_windows.ps1, fetch_spec.py, backfill.py, backtest.py,
             daily_report.py, healthcheck.py, ip_watch.py, backup.py, evidence_review.py, demo_dashboard.py
docs/        PLAN.md, OPERATIONS.md, INCIDENT_RESPONSE.md, THIRD_PARTY.md, VALIDATION_TEMPLATE.md, KELLY_REBALANCE.md, images/
state/ logs/ reports/ data/ tools/   (gitignore) 런타임 상태·로그·리포트·백테스트 데이터·설치 도구
```

## 보안

- API 키·계좌 정보는 저장소에 절대 커밋하지 않습니다. 비밀 파일은 `C:\ProgramData\toss-trader\secrets.env`에만 둡니다.
- 로그·대시보드·텔레그램 메시지는 비밀값·토큰을 `[REDACTED]`로, 계좌번호류는 끝 2자리만 남깁니다.
- 대시보드는 127.0.0.1에만 열리고, 조작에는 보안 토큰과 접속 주소 검사가 필요합니다.
- 출금·이체 코드는 없습니다. CI가 `withdraw|transfer|출금|이체`와 하드코딩된 시장가 주문을 검사합니다.
