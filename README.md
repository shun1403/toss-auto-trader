# toss-auto-trader

토스증권 Open API로 최초 배정금 100,000원과 그 내부 수익만 운용하는 근거 기반 자동매매 시스템.

- 대상: 국내 주식형 ETF 1종목 (기본 TIGER 코리아밸류업 496080), 정수 주, 지정가
- 판단: 추세(필수) + 시장 흐름 + Timestral 예측 + 뉴스·이벤트 거부권 → 근거 카드 기록
- 안전: 독립 위험 게이트, 내부 원장·대사, 외부 입금 격리, 킬 스위치, fail closed
- 운영: 집 PC (Windows), NSSM 서비스 + 작업 스케줄러

전체 설계와 구현 순서는 [docs/PLAN.md](docs/PLAN.md)를 따른다.

> 이 시스템은 손실 통제와 실행 정확성을 목표로 하며 수익을 보장하지 않는다.

## 보안

- API 키·계좌 정보는 저장소에 절대 커밋하지 않는다. 비밀 파일은 `C:\ProgramData\toss-trader\secrets.env`에 둔다.
- `state/`, `logs/`, `reports/`, `.env*`는 `.gitignore`로 제외한다.
