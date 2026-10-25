"""뉴스 분류용 LLM 어댑터 (계획서 6.5, Task 7).

- Claude(기본)와 Mistral을 같은 인터페이스(`complete_json`) 뒤에 둔다.
- 출력은 JSON 스키마로 강제하고, 도구 사용 권한은 주지 않는다.
- Claude: Messages API `output_config.format`(json_schema). API 버전 2026-10-21부터 `temperature`를
  보내면 400이므로 보내지 않는다. 일관성은 스키마 강제 + 낮은 effort + 사후 검증으로 확보한다.
- Mistral: `temperature=0`, `response_format=json_schema`.
- 타임아웃 60초. 모델명·토큰 사용량을 결과에 담아 기록한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from toss_trader.config import LlmConfig
from toss_trader.logsetup import get_logger

log = get_logger(__name__)

MISTRAL_URL = "https://api.mistral.ai/v1/chat/completions"


class LlmError(RuntimeError):
    pass


@dataclass(frozen=True)
class LlmResult:
    text: str
    model: str
    input_tokens: int
    output_tokens: int


class LlmClient(Protocol):
    model: str

    async def complete_json(self, system: str, user: str, schema: dict[str, Any]) -> LlmResult: ...


class ClaudeClient:
    def __init__(self, sdk_client: Any, cfg: LlmConfig):
        """`sdk_client`는 `anthropic.AsyncAnthropic` 인스턴스."""
        self._client = sdk_client
        self._cfg = cfg
        self.model = cfg.model

    @classmethod
    def from_api_key(cls, api_key: str, cfg: LlmConfig) -> ClaudeClient:
        import anthropic

        return cls(anthropic.AsyncAnthropic(api_key=api_key, timeout=cfg.timeout_sec, max_retries=2), cfg)

    async def complete_json(self, system: str, user: str, schema: dict[str, Any]) -> LlmResult:
        import anthropic

        try:
            resp = await self._client.messages.create(
                model=self._cfg.model,
                max_tokens=self._cfg.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": self._cfg.effort, "format": {"type": "json_schema", "schema": schema}},
            )
        except anthropic.APIError as e:
            raise LlmError(f"Claude API 오류: {type(e).__name__}") from e
        if resp.stop_reason in ("refusal", "max_tokens"):
            detail = getattr(getattr(resp, "stop_details", None), "category", None)
            raise LlmError(f"Claude 응답 중단: stop_reason={resp.stop_reason} {detail or ''}".strip())
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            raise LlmError("Claude 응답에 text 블록이 없음")
        log.info("llm_call", provider="claude", model=resp.model, request_id=getattr(resp, "_request_id", None),
                 input_tokens=resp.usage.input_tokens, output_tokens=resp.usage.output_tokens)
        return LlmResult(text, resp.model, resp.usage.input_tokens, resp.usage.output_tokens)


class MistralClient:
    def __init__(self, http: httpx.AsyncClient, api_key: str, cfg: LlmConfig):
        self._http = http
        self._api_key = api_key
        self._cfg = cfg
        self.model = cfg.model

    async def complete_json(self, system: str, user: str, schema: dict[str, Any]) -> LlmResult:
        body = {
            "model": self._cfg.model,
            "temperature": 0,
            "max_tokens": self._cfg.max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "news_risk", "schema": schema, "strict": True},
            },
        }
        try:
            resp = await self._http.post(
                MISTRAL_URL, json=body, headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=self._cfg.timeout_sec,
            )
        except httpx.HTTPError as e:
            raise LlmError(f"Mistral 요청 실패: {type(e).__name__}") from e
        if resp.status_code != 200:
            raise LlmError(f"Mistral HTTP {resp.status_code}")
        data = resp.json()
        choice = data["choices"][0]
        if choice.get("finish_reason") not in (None, "stop"):
            raise LlmError(f"Mistral 응답 중단: {choice.get('finish_reason')}")
        usage = data.get("usage") or {}
        result = LlmResult(
            choice["message"]["content"], data.get("model", self._cfg.model),
            int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0)),
        )
        log.info("llm_call", provider="mistral", model=result.model,
                 input_tokens=result.input_tokens, output_tokens=result.output_tokens)
        return result
