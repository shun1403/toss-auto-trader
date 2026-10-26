# 외부 구성 요소와 이용 조건

> 실거래 전 체크리스트(계획서 15절)의 "Timestral 가중치 라이선스를 확인했다" 항목은 이 문서를 채운 뒤 체크한다.

## Mistral Timestral

| 항목 | 내용 |
|---|---|
| 추론 코드 | GitHub `mistralai/timestral` — Apache-2.0 (계획서 기준, 설치 시 저장소 LICENSE로 재확인) |
| 가중치 | Hugging Face `mistralai/Timestral-123M` 등 — Mistral Modified MIT (계획서 기준) |
| 사용 모델 | `Timestral-123M` (시작 모델) |
| 가중치 해시 | 첫 추론 후 `forecasts.weights_hash` 값을 여기에 기록: `________` |
| 라이선스 확인일·확인자 | `____-__-__` / `____` |
| 개인 사용 조건 확인 결과 | **미확인** — 운영 PC에서 가중치 페이지의 LICENSE 전문을 읽고 기록 |

## 구글 뉴스 RSS (뉴스, 기본 대체 출처)

- 네이버 키가 없으면 `news.google.com/rss/search`(한국어·한국)로 키워드 뉴스를 받는다. API 키 불필요.
- 개인 비상업 용도로 제목·언론사·링크·발행시각만 저장한다. 이용 조건은 Google 서비스 약관을 따른다 — 확인일 `____-__-__`
- 요약문이 없어 LLM에는 제목과 언론사만 전달된다.

## 네이버 검색 API (뉴스, 선택)

- 네이버 개발자센터 애플리케이션 등록, 검색 API 하루 25,000회 (계획서 6.2)
- 이용 약관: https://developers.naver.com/products/terms/ — 확인일 `____-__-__`
- 기사 원문은 제목·요약·링크·발행시각만 저장한다(`news_items`).

## LLM API

- 기본: Anthropic Claude API (`claude-haiku-5-5`, `config/news.toml`의 `[llm]`)
- 대체: Mistral API
- 기사 제목·요약이 API로 전송된다. 개인정보·계좌 정보는 보내지 않는다.
- 사용량은 `news_assessments.usage_json`과 일일 리포트에 기록한다.
