# toss-auto-trader

토스증권 Open API로 최초 배정금 100,000원과 그 내부 수익만 운용하는 근거 기반 자동매매 시스템.

- 대상: 국내 주식형 ETF 1종목 (기본 TIGER 코리아밸류업 496080), 정수 주, 지정가
- 판단: 추세(필수) + 시장 흐름 + Timestral 예측 + 뉴스·이벤트 거부권 → 근거 카드 기록
- 안전: 독립 위험 게이트, 내부 원장·대사, 외부 입금 격리, 킬 스위치, fail closed
- 운영: 집 PC (Windows), NSSM 서비스 + 작업 스케줄러

전체 설계와 구현 순서는 [docs/PLAN.md](docs/PLAN.md)를 따른다. 운영 절차는 [docs/OPERATIONS.md](docs/OPERATIONS.md),
장애 대응은 [docs/INCIDENT_RESPONSE.md](docs/INCIDENT_RESPONSE.md)를 본다.

> 이 시스템은 손실 통제와 실행 정확성을 목표로 하며 수익을 보장하지 않는다.

## 구성

| 프로세스 | 실행 방식 | 하는 일 |
|---|---|---|
| 트레이더 `toss_trader.main` | NSSM 서비스(상시) | 시세·주문 이벤트(WS), 15:00 판단, 위험 게이트, 주문, 대사, 장중 손절 |
| `news_job` | 평일 08:30·14:25 | 네이버 뉴스 수집 → LLM 위험 분류 (거부권만) |
| `market_job` | 평일 14:30 | 지수·수급·해외·환율·변동성 지표 + 예측 입력 생성 |
| `forecast/forecast_job.py` | 평일 14:40 (별도 가상환경) | Timestral 5일 분포 예측 |
| `healthcheck`·`ip_watch` | 5분마다 | 하트비트 감시, 공인 IP 변경 감지 |
| `backup`·`daily_report` | 평일 16:00 | SQLite 백업(14일), 일일 리포트 |
| `notify_agent` | 로그온 시 | 알림을 Windows 토스트로 표시 |
| `telegram_bot` | (선택) 상시 | 외출 중 알림·`/status`·`/stop`·승인 |

트레이더는 분석 작업의 결과(`state/insights/*.json`)만 읽는다. 분석 작업이 실패하거나 늦으면 해당 근거를 "실패"로 보고 매수하지 않는다.

## 설치 (Windows 운영 PC)

1. Python 3.13, [uv](https://docs.astral.sh/uv/), [NSSM](https://nssm.cc/) 설치. 코드를 `C:\toss-trader`에 둔다.
2. 전용 로컬 사용자 `trader`(표준 권한)를 만든다.
3. 관리자 PowerShell에서 설치 스크립트를 실행한다.
   ```powershell
   cd C:\toss-trader
   powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -NssmPath C:\tools\nssm.exe
   ```
   디렉터리·권한(icacls), 비밀 파일 양식, NSSM 서비스, 작업 스케줄러가 등록되고 전원 설정 점검 결과가 출력된다.
4. `C:\ProgramData\toss-trader\secrets.env`에 키를 채운다(저장소에 절대 커밋하지 않는다).
   `TOSS_CLIENT_ID`, `TOSS_CLIENT_SECRET`, (선택) `TOSS_ACCOUNT_SEQ`, `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET`, `LLM_API_KEY`,
   (Task 19) `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
5. 토스증권 WTS → 설정 → Open API → 허용 IP에 집 공인 IP를 등록한다.
6. 설정 파일을 만든다: `config\*.example.toml`을 같은 이름의 `.toml`로 복사해 필요한 값만 바꾼다
   (`app`, `risk`, `strategy`, `news`). `config\events.toml`은 공식 일정으로 확인해 갱신한다.
7. 최신 API 스펙을 받아 차이를 확인한다: `uv run python scripts\fetch_spec.py` → `spec\`
8. 연결 점검: `uv run toss-trader check` (계좌 수, 화이트리스트 후보의 ETF 여부·레버리지·유의사항·스프레드, 장 운영 정보)
9. Timestral 가상환경(선택, L3는 처음에 shadow): `forecast\pyproject.toml` 주석의 절차대로 설치하고
   `docs\THIRD_PARTY.md`의 가중치 라이선스 항목을 채운다.

개발 환경(어느 OS든): `uv sync` → `uv run pytest` → `uv run python scripts/check_forbidden.py`

## 실행 모드

| 모드 | 주문 | 바꾸는 방법 |
|---|---|---|
| `observe` (기본) | 없음. 근거 카드만 기록 | `toss-trader mode observe` |
| `paper` | 내부 페이퍼 브로커(실제 시세로 체결 모사) | `toss-trader mode paper` |
| `approve` | 실주문, 매 주문 CLI 승인(15:10 마감) | `toss-trader mode approve` |
| `auto` | 실주문, 승인 없이 | `config\app.toml`의 `mode = "auto"` + 재시작 (텔레그램 도입 후) |

실주문은 세 조건이 모두 있어야 나간다: `config\app.toml`의 `live_trading = true`, `state\LIVE_ARMED` 파일, `approve`/`auto` 모드.
페이퍼 ↔ 실주문 모드 전환은 트레이더 재시작이 필요하다(주문 경로가 시작할 때 정해짐).

## CLI

```text
uv run toss-trader status                 # 모드, 중지 상태, 전략 현금, 보유, 미체결, 오늘 손익, 근거 카드
uv run toss-trader stop                   # 긴급정지: 킬 스위치 + 미체결 전부 취소 (트레이더가 꺼져 있어도 동작)
uv run toss-trader resume --confirm       # 중지 해제
uv run toss-trader mode observe|paper|approve
uv run toss-trader pending                # 승인 대기 주문
uv run toss-trader approve <id> / reject <id>
uv run toss-trader evidence [YYYY-MM-DD]  # 근거 카드
uv run toss-trader classify <id> dividend|ignore   # 격리된 입금 분류
uv run toss-trader check                  # API·화이트리스트 점검
uv run toss-trader path-check             # 실거래 16-1 경로 점검 (체결 안 될 가격 1주 → 즉시 취소)
```

## 저장소 구조

```text
config/      설정 예시(*.example.toml), 이벤트 일정(events.toml)
src/toss_trader/
  config.py logsetup.py money.py models.py auth.py broker.py ws_client.py market_data.py
  insights/  market_job.py news_job.py llm_client.py events.py forecast_input.py reader.py
  evidence.py strategy.py risk.py approval.py execution.py paper_broker.py live_broker.py
  ledger.py reconciliation.py kill_switch.py control.py notifier.py notify_agent.py
  telegram_bot.py backtest.py main.py runtime.py checks.py
forecast/    Timestral 전용(별도 가상환경): forecast_job.py, rolling.py
scripts/     install_windows.ps1, fetch_spec.py, backfill.py, backtest.py, daily_report.py,
             healthcheck.py, ip_watch.py, backup.py, evidence_review.py, check_forbidden.py
docs/        PLAN.md, OPERATIONS.md, INCIDENT_RESPONSE.md, THIRD_PARTY.md, VALIDATION_TEMPLATE.md
state/ logs/ reports/ data/   (gitignore) 런타임 상태·로그·리포트·백테스트 데이터
```

## 보안

- API 키·계좌 정보는 저장소에 절대 커밋하지 않는다. 비밀 파일은 `C:\ProgramData\toss-trader\secrets.env`에 둔다.
- `state/`, `logs/`, `reports/`, `.env*`는 `.gitignore`로 제외한다.
- 로그는 비밀값·토큰을 `[REDACTED]`로, 계좌번호류는 끝 2자리만 남긴다.
- 출금·이체 코드는 없다. CI가 `withdraw|transfer|출금|이체`와 하드코딩된 시장가 주문을 검사한다.
