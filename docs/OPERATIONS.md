# 운영 절차

> 시각은 모두 KST. 경로는 `C:\toss-trader` 기준. 명령은 그 폴더에서 `uv run ...`으로 실행한다.

## 1. 거래일 타임라인

| 시각 | 작업 | 확인할 것 |
|---|---|---|
| 08:00 | 트레이더: 대사 | `status`의 중지 상태 NONE |
| 08:30 | news_job (오전) | `logs\news_job.log` |
| 09:10 | 거래 시간창 시작, 장중 손절 감시 | |
| 09:00~15:00 | news_job·market_job 30분마다 | `state\insights\` 파일이 30분 안쪽으로 갱신 |
| 09:15~15:00 15분마다 (판단 시각) | 7분 전 앞 판단의 미체결 매수 취소 → 5분 전 대사 → 근거 카드 → 위험 게이트 → (approve) 승인 요청(10분 유효) | 토스트 알림 |
| 14:40 | forecast_job | |
| 15:10 | 마지막 승인 마감(이후 자동 거절) | |
| 15:15 | 미체결 매수 전부 취소 | |
| 15:20 | 대사 | |
| 16:00 | 백업, 일일 리포트 | `reports\daily\YYYYMMDD.md` |
| 16:10 | Claude 정기 점검 (8절) | |

- 판단 시각은 `config\strategy.toml`의 `[schedule]`에서 바꾼다(`decision_every_min`·`first_decision`·`last_decision`, 또는 `decision_times`로 직접 지정. 간격 15분 이상). 앞 판단에서 주문이 체결되지
  않았거나, 승인을 놓쳤거나, 위험 게이트에 막혀도 **같은 날 다음 판단 시각에 다시 판단**한다. 하루 주문 수는
  `risk.toml`의 `max_orders_per_day`(기본 20)로 제한된다.
- 백테스트는 일봉이라 하루 1회(종가) 판단으로 근사한다. 장중 여러 번 판단의 효과는 페이퍼 운영으로 확인한다.

## 2. 시작·중지·긴급중지

- 서비스 시작/중지: `nssm start toss-trader` / `nssm stop toss-trader` (재시작 시 대사부터 실행된다)
- 상태: `toss-trader status`
- **긴급중지**: `toss-trader stop`
  - `state\KILL` 생성 → 신규 주문 100% 차단(HALT_ALL)
  - 공유 토큰으로 실계좌 미체결 주문을 조회해 전부 취소(트레이더가 꺼져 있어도 동작)
  - 비밀값이 없거나 API가 실패하면 토스 앱에서 직접 취소한다
- 재개: 원인을 해결한 뒤 `toss-trader resume --confirm` (대시보드 빨간 배너에서 RESUME 입력으로도 가능)
- 일시적 원인(연속 API 오류, 시세 지연, 시계 오차, 대사 실패)으로 걸린 **매수 중지(HALT_BUY)는 원인이 10분 넘게
  사라지면 자동으로 풀린다**(알림 `AUTO_RESUMED`). 손실 한도·403·UNKNOWN 주문·주문 폭주·공인 IP 변경·전체 중지·긴급정지는
  계속 사람이 푼다
- 대시보드 맨 위 '지금 상태'에 왜 안 사는지(중지·모드·근거 부족 이유)와 다음 판단 시각이 나온다.
  **지금 판단하기** 버튼은 장중(09:10~15:10)에 다음 판단 시각을 기다리지 않고 바로 판단한다(미체결·승인 대기 주문이 있으면 건너뜀)
- 손실 한도 중지
  - 일일 확정손실 2,000원 → HALT_BUY_TODAY(다음 날 자동 해제)
  - 최고점 대비 5,000원 → HALT_ALL(`resume --confirm` 필요)
  - `config\risk.toml`에 `max_drawdown_pct`·`daily_realized_loss_limit_pct`를 넣으면 금액 대신
    '최고점 평가자산 × 비율'로 바뀐다(계좌가 커져도 같은 비율). 바꾸면 전략 버전을 올리고 백테스트부터 다시 한다
  - **손실을 만회하려고 한도를 올리지 않는다.**

## 3. 실거래 활성화 (`LIVE_ARMED`)

계획서 Task 15의 실거래 진입 게이트를 모두 통과하고 `docs\VALIDATION_TEMPLATE.md`를 채운 뒤에만 진행한다.

1. `config\app.toml`: `live_trading = true`
2. `state\LIVE_ARMED` 파일 생성 (내용은 날짜·승인 메모)
3. `toss-trader mode approve` → 트레이더 재시작(실주문 경로로 시작)
4. 16-1 경로 점검: 장중에 `toss-trader path-check` 3회 성공(접수 → 취소 → 대사 OK, 트레이더 로그에 personal:order 이벤트)
5. 16-2 최소 체결: 승인 모드에서 1주 매수 → 체결 → 다음 날 매도, 원장(`status`)과 토스 앱 내역 일치
6. 16-3 승인 운영 10거래일 무사고 → 16-4(`mode = "auto"`)는 텔레그램(Task 19) 도입 후 사용자 판단

비활성화: `state\LIVE_ARMED` 삭제(즉시 효과) 또는 `live_trading = false` + 재시작.

## 4. 키 교체

1. 토스증권 WTS에서 새 키 발급 → `secrets.env`의 `TOSS_CLIENT_ID/SECRET` 교체
2. `state\private\token.json` 삭제(새 키로 토큰을 다시 받게)
3. `nssm restart toss-trader` → `toss-trader check`
4. 네이버·LLM 키도 같은 방식(분석 작업은 다음 실행부터 반영)

## 5. 허용 IP 재등록

`ip_watch`가 공인 IP 변경을 감지하면 HALT_BUY와 알림이 뜬다(토스 API는 미등록 IP에 403).

1. 새 공인 IP 확인(알림 메시지 또는 https://api.ipify.org)
2. WTS → 설정 → Open API → 허용 IP 관리에서 새 IP 등록(이전 IP 삭제)
3. `toss-trader check` 성공 확인 → `toss-trader resume --confirm`

## 6. 이벤트 일정 갱신 (매월 1회)

1. 연준 FOMC, 한국은행 금통위, 미국 CPI·고용 발표 일정을 공식 출처로 확인
2. `config\events.toml`에 다음 2개월 일정을 한국 시간 날짜로 입력하고 `updated`를 오늘로 바꾼다
3. 옵션 만기일·동시 만기일은 코드가 계산한다(휴장일 보정)
4. `updated`가 45일 넘게 지나면 V2가 실패 처리되어 매수가 막힌다

## 7. 뉴스 키워드·지수 구성 종목 갱신 (매월 1회)

- `config\news.toml`의 `constituent_keywords`를 운용사(TIGER 코리아밸류업) 상위 10개 구성 종목으로 갱신
- 시장 전반 키워드(`market_keywords`)는 필요할 때만 바꾼다

## 8. Claude 정기 점검 (Task 18)

- Claude 데스크톱 앱을 이 PC에 설치하고 이 저장소 폴더를 연결한다.
- 예약 작업(평일 16:10) 프롬프트 예시:
  > `reports\daily\` 오늘 리포트와 `logs\`를 읽고 이상 징후를 요약해 줘. 특히 (1) 근거 카드 누락, (2) 뉴스 분류가 인용 기사 내용과 맞는지,
  > (3) Timestral 예측 구간 이탈이 연속되는지, (4) 대사 불일치·UNKNOWN 주문·중지 이력, (5) 다음 거래일 이벤트와 일정 파일 노후 여부.
- PC나 Claude 앱이 꺼져 있으면 그날은 건너뛴다.
- 분기마다 `uv run python scripts\evidence_review.py --days 90`으로 근거별 효과(뉴스가 막은 날 이후 수익률, Timestral 적중률)를 정리해 검토한다.

## 9. 근거 활성화 절차 (shadow → active)

1. 백테스트: `scripts\backfill.py` → `scripts\backtest.py` → `reports\backtest\<버전>.md`의 근거별 비교 확인
   - 기준값(손절·이평·비중·손실 한도)을 고를 때는 먼저 `scripts\backtest.py --start auto --sweep`으로
     **개발 구간에서만** 조합을 비교한다(검증 구간·잠금 파일은 건드리지 않음). 값을 정한 뒤 버전을 올리고
     `scripts\backtest.py --start auto`로 검증 구간을 한 번 평가한다
2. L3(Timestral)는 롤링 예측(`backtest.py --emit-forecast-inputs` → `forecast\rolling.py`)의 80% 구간 적중률 70~90%,
   검증 구간 개선, 페이퍼 전진 적중률(`evidence_review.py`) 세 조건을 모두 충족해야 한다
3. 충족하면 `config\strategy.toml`에서 `status = "active"`로 바꾸고 **`version`을 올린다**(새 전략 버전)
4. 새 버전은 백테스트부터 다시 검증한다(검증 구간은 버전별 1회 평가 — 잠금 파일)

### 전략 성향 바꾸기

- **대시보드 '전략 성향' 카드**에서 고른다(페이퍼·관찰 모드에서만). 트레이더가 설정을 바꾸고 스스로 다시 시작한다(10초쯤).
  미체결·승인 대기 주문이 있으면 바꾸지 않는다.
- 실거래(승인·자동) 모드에서는 손실 한도가 함께 바뀌므로 관리자 창에서만:
  `.venv\Scripts\python.exe scripts\set_profile.py stable|aggressive|hold`
- **하프 켈리형(`kelly`)은 페이퍼 전용**이다. 실거래(승인·자동) 모드에서는 `set_profile.py kelly`가 거부되고 이유가 나온다.
  kelly를 고른 상태에서는 `toss-trader mode approve`도 거부된다. 방법·검증 절차는 `docs\KELLY_REBALANCE.md`.
- 설정 파일의 해당 줄만 고친다(나머지·주석 유지). 근거 카드의 `전략 v…`로 확인한다.

| 성향 | 매수·매도 | 손실 중지 | 백테스트 2015~2026 |
|---|---|---|---|
| 안정형 stable (v1.0.0) | 추세 추종 + 시장 흐름 필터, 3% 손절·MA20 이탈 | 최고점 대비 5,000원, 하루 2,000원 | +86%, 최대 낙폭 25.6% |
| 공격형 aggressive (v1.1.0a) | 돌파 매매(20일 최고가 돌파 / 10일 최저가 이탈), 필터 끔 | 최고점 대비 25%, 하루 5% | +142%, 최대 낙폭 21.8% |
| 보유형 hold (v1.2.1h) | 바로 사고 전략으로는 팔지 않음. 뉴스 위험은 참고만, 이벤트일·종목 이상만 피함 | 최고점 대비 40%(신규 주문 중지, 보유 유지) | +261%, 최대 낙폭 36.4% |
| 하프 켈리형 kelly (v1.3.0k, **페이퍼 전용**) | 안정형과 같은 조건으로 사도 되는지 정하고, 비중은 하프 켈리 목표(변동성이 크면 덜)로 정해 허용 폭을 벗어날 때만 주 단위로 맞춤 | 안정형과 같음 | **미실행** (`KELLY_REBALANCE.md` 4절) |

## 10. 백업·복구

- 백업: 평일 16:00 `scripts\backup.py`가 `state\backup\trader-YYYYMMDD-HHMM.sqlite3`를 만들고 14일치 보관.
  외장 디스크·클라우드 사본은 `--extra-dir`로 지정한다.
- 복구
  1. `nssm stop toss-trader`
  2. 현재 `state\trader.sqlite3`(+`-wal`, `-shm`)를 다른 이름으로 보관
  3. 가장 최근 백업을 `state\trader.sqlite3`로 복사
  4. 서비스 시작 → 시작 대사가 백업 이후의 체결·주문 차이를 보고한다.
     차이가 있으면 HALT_BUY 상태가 되므로 `status`·토스 앱 내역과 비교해 원인을 확인한다
     (원장은 추가만 하는 구조라 수동 보정은 `ADJUSTMENT` 자본 이벤트로만 한다)

## 11. 전략 버전 롤백

1. `git log -- config/strategy.example.toml src/toss_trader/evidence.py`로 이전 버전 확인
2. 이전 커밋의 설정·코드로 되돌리고 `version`을 이전 값으로 맞춘다
3. 재시작. 근거 카드의 `전략 v…` 표시로 확인한다

## 12. 세금·거래내역 보관

- 국내 주식형 ETF는 매도 시 증권거래세가 없고, 분배금에는 배당소득세가 원천징수된다.
- 분배금이 계좌에 들어오면 대사가 격리(QUARANTINED_DEPOSIT)한다 → `toss-trader classify <id> dividend`로 편입.
- 연간 거래내역은 토스증권 앱의 거래내역서와 `reports\daily\`, 백업 DB(`fills` 테이블)를 함께 보관한다.

## 13. PC 전원·업데이트 설정

`install_windows.ps1`이 점검 결과를 출력한다. 요약:

- 절전·최대 절전 끄기: `powercfg /change standby-timeout-ac 0`, `powercfg /change hibernate-timeout-ac 0`, `powercfg /h off`
- Windows 업데이트 사용 시간 08:00~21:00, 장중 재부팅 금지
- BIOS "Restore on AC Power Loss = Power On", 가능하면 소형 UPS
- 시간 동기화: `install_windows.ps1`(setup·update가 부름)이 `time.windows.com`, `kr.pool.ntp.org`로 1시간마다 동기화하도록 설정하고 바로 한 번 맞춘다. 서버 시계와 `max_clock_skew_sec`(기본 5초) 넘게 차이 나면 매수 중지(시계가 맞으면 10분 뒤 자동 해제)
- 유선 네트워크 권장(무선이면 어댑터 절전 해제)
