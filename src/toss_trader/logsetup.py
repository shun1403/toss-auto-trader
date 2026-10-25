"""structlog 설정과 비밀값 마스킹.

모든 로그(structlog·표준 logging)는 마지막 단계에서 `redact`를 거친다.
- 등록된 비밀값 문자열은 어디에 있든 `[REDACTED]`로 바꾼다.
- 토큰·시크릿류 키는 값 전체를 가린다.
- 계좌번호류 키는 끝 2자리만 남긴다.
- 자유 텍스트 속 `Bearer xxx`도 가린다.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import structlog

REDACTED = "[REDACTED]"

_SECRET_KEYS = {
    "authorization",
    "token",
    "accesstoken",
    "refreshtoken",
    "clientsecret",
    "clientid",
    "secret",
    "password",
    "apikey",
    "xapikey",
    "llmapikey",
    "bottoken",
}
_ACCOUNT_KEYS = {"accountnumber", "accountno", "accountseq", "xtossinvestaccount", "account"}
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_MIN_SECRET_LEN = 4

_secrets: set[str] = set()
_lock = threading.Lock()


def register_secret(value: str | None) -> None:
    """로그에서 가릴 비밀값을 등록한다."""
    if value and len(value) >= _MIN_SECRET_LEN:
        with _lock:
            _secrets.add(value)


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _mask_account(value: Any) -> str:
    s = str(value)
    return "*" * len(s) if len(s) <= 2 else "*" * (len(s) - 2) + s[-2:]


def redact_text(text: str) -> str:
    with _lock:
        secrets = sorted(_secrets, key=len, reverse=True)
    for s in secrets:
        if s in text:
            text = text.replace(s, REDACTED)
    return _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)


def redact_value(value: Any, key: Any = None) -> Any:
    if key is not None:
        nk = _norm_key(key)
        if nk in _SECRET_KEYS and value is not None:
            return REDACTED
        if nk in _ACCOUNT_KEYS and isinstance(value, (str, int)) and not isinstance(value, bool):
            return _mask_account(value)
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_value(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [redact_value(v) for v in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(str(value))


def _redact_processor(_logger: Any, _name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    return {k: redact_value(v, k) if k != "event" else redact_value(v) for k, v in event_dict.items()}


class _StderrHandler(logging.StreamHandler):
    """emit 시점의 sys.stderr에 쓴다(stderr가 바뀌어도 닫힌 스트림에 쓰지 않도록)."""

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    @property  # type: ignore[override]
    def stream(self):  # noqa: D401
        return sys.stderr

    @stream.setter
    def stream(self, _value) -> None:
        pass


def configure_logging(
    *,
    json_output: bool = True,
    level: int | str = logging.INFO,
    log_file: Path | None = None,
    force: bool = False,
) -> None:
    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=False)
    pre_chain: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        timestamper,
    ]
    structlog.configure(
        processors=[*pre_chain, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    renderer = (
        structlog.processors.JSONRenderer(ensure_ascii=False)
        if json_output
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=pre_chain,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            _redact_processor,
            renderer,
        ],
    )
    root = logging.getLogger()
    if force:
        for h in list(root.handlers):
            root.removeHandler(h)
    handlers: list[logging.Handler] = [_StderrHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=10, encoding="utf-8"))
    for h in handlers:
        h.setFormatter(formatter)
        root.addHandler(h)
    root.setLevel(level)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
