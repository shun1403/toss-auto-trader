# 장애 대응

> 공통 원칙: **확실하지 않으면 사지 않는다.** 매도·취소는 허용된다. 먼저 `toss-trader status`로 상태를 보고,
> 위험하다고 판단되면 바로 `toss-trader stop`. 재개는 원인을 해결한 뒤 `toss-trader resume --confirm`.

## 403 · 공인 IP 변경

- 증상: 알림 `API_FORBIDDEN` / `HALT_ALL` 또는 `PUBLIC_IP_CHANGED` / `HALT_BUY`. REST·WebSocket 모두 403.
- 조치
  1. 공인 IP 확인 → WTS 허용 IP에 등록 (OPERATIONS.md 5절)
  2. `toss-trader check` 성공 확인
  3. `nssm restart toss-trader`(403 플래그 초기화) → `toss-trader resume --confirm`

## UNKNOWN 주문 (접수 여부 불명)

- 증상: 알림 `ORDER_UNKNOWN`. 주문 생성 요청이 타임아웃·5xx로 끝남. 해당 종목 신규 매수 자동 중지.
- 자동 처리(계획서 9.3)
  - 8분 안이면 같은 `clientOrderId`·같은 내용으로 1회 재조회(서버가 기존 결과를 돌려줌, 중복 주문 없음). 서버 키는 10분 뒤 만료되므로 2분 여유를 둔다
  - 그 후에는 재주문하지 않고 주문 목록에서 종목·방향·수량·가격·시각(±2분)으로 찾는다
    - 1건 → 연결(`ORDER_UNKNOWN_RESOLVED`) / 0건 → 미제출 확정(`ORDER_NOT_SUBMITTED`) / 2건 이상 → **HALT_ALL**
- 사람이 할 일(HALT_ALL 또는 5분 넘게 UNKNOWN)
  1. 토스 앱에서 그 시각 주문 내역 확인
  2. 실제 주문이 있으면 트레이더 재시작(재동기화로 연결됨) 또는 앱에서 취소
  3. `status`로 원장·보유가 앱과 같은지 확인 → `resume --confirm`

## 대사 불일치

- 증상: 알림 `RECONCILIATION_FAILED`, `reconciliation_runs.ok = 0`
- 종류별 조치
  | 차이 | 자동 조치 | 사람이 할 일 |
  |---|---|---|
  | 보유 수량 다름(수동 매매) | HALT_BUY | 앱에서 수동 매매가 있었는지 확인. 의도한 것이면 반대 매매로 원상 복구하거나, 원장 보정 후 재개 |
  | 원장에 없는 주문/보유 | HALT_BUY | 앱에서 직접 낸 주문이면 취소. 원인 확인 전 재개 금지 |
  | 체결 이벤트 지연 | 30초 유예 후 재대사 | 없음(자동 해소) |
  | 현금 부족 | HALT_ALL | 출금·미수·수수료 차이 확인. 이 계좌에서 다른 거래를 했는지 확인 |
  | 현금 부족이지만 '운용하지 않는 돈' 잔액 이내 | 그 돈이 계좌에서 나간 것으로 기록(`OUTSIDE_CASH_LEFT`), 중지 없음 | 직접 빼 간 것이 맞는지 확인 |
  | 현금 초과 | 격리(아래) | 분류 |

## 격리 입금

- 증상: 알림 `QUARANTINED_DEPOSIT`. 브로커 현금이 기대보다 1,000원 넘게 많음. 예산에는 들어가지 않는다.
- 조치: `status`의 "격리된 입금"에서 ID 확인 →
  - ETF 분배금이면 `toss-trader classify <id> dividend` (전략 현금에 편입)
  - 실수로 넣은 외부 자금이면 `toss-trader classify <id> ignore` (계속 제외. 앱에서 직접 빼 가면 다음 대사가 기록하고 통과)
  - 운용 자금으로 넣을 돈이면 대시보드 '운용 자금' 카드의 늘리기 (OPERATIONS 2-2절)

## WebSocket 장기 단절

- 증상: 시세 지연(`PRICE_DELAYED` → HALT_BUY), 로그 `ws_disconnected` 반복
- 자동: 지수 백오프 재연결, 재연결 후 전체 재구독 + REST 주문 재동기화. 시세는 REST로 보완.
- 사람이 할 일: 네트워크·공인 IP 확인. 계정당 WS 연결은 2개뿐이므로 다른 프로그램이 WS를 열고 있지 않은지 확인.
  복구 후 `resume --confirm`.

## 분석 작업 실패

| 작업 | 영향 | 조치 |
|---|---|---|
| 뉴스(네이버) | V1 실패 → 그날 신규 매수 없음 | 네이버 키·할당량 확인. `uv run python -m toss_trader.insights.news_job`으로 재실행 |
| LLM | 분류 `UNAVAILABLE` → 신규 매수 없음 | LLM 키·잔액·모델명(`config\news.toml`) 확인, 재실행 |
| market_job | L1·L2 실패 → 신규 매수 없음 | 토스 API 상태 확인 후 재실행 |
| Timestral | L3 실패. shadow면 영향 없음, active면 신규 매수 없음 | `forecast\.venv`로 수동 실행, 오류 메시지 확인 |

15:00 이후에 재실행해도 그날 판단은 다시 하지 않는다(재시작 시 지난 작업은 건너뜀). 다음 거래일부터 반영된다.

## 정전·재부팅

- 자동: BIOS 전원 복구 → Windows 시작 → NSSM 서비스 자동 시작 → 시작 대사 → 재동기화
- 사람이 할 일: `status` 확인(하트비트, 중지 상태, 미체결). 장중이었다면 토스 앱과 보유·미체결 비교.
  `healthcheck` 알림(`HEARTBEAT_STALE`)이 복구 알림으로 바뀌었는지 확인.

## 손실 중지 후 재개

1. `reports\daily\` 리포트와 근거 카드로 손실 원인 확인(규칙대로였는지, 데이터 오류였는지)
2. 데이터·코드 오류였다면 고친 뒤 페이퍼로 다시 검증
3. 규칙대로의 손실이면 한도는 그대로 두고 `resume --confirm` (HALT_BUY_TODAY는 다음 날 자동 해제)
4. **한도를 올리거나 검증 안 된 근거를 켜서 만회하려 하지 않는다.**

## 토큰 문제

- 증상: 401 반복, 다른 프로세스와 토큰 경쟁
- 클라이언트당 유효 토큰은 1개다. 모든 프로세스는 `state\private\token.json`을 공유한다.
- 조치: `state\private\token.json` 삭제 후 `toss-trader check`. 같은 키를 다른 PC·프로그램에서 쓰고 있지 않은지 확인.
