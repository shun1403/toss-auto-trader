"""프로세스 공통 구성: 설정·비밀값·HTTP·토큰 캐시·REST 클라이언트."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from toss_trader.auth import TokenCache
from toss_trader.broker import ForbiddenHook, TossClient
from toss_trader.config import Config, Secrets


@dataclass
class Runtime:
    config: Config
    secrets: Secrets
    http: httpx.AsyncClient
    client: TossClient


@asynccontextmanager
async def open_runtime(
    config: Config, secrets: Secrets, *, on_forbidden: ForbiddenHook | None = None
) -> AsyncIterator[Runtime]:
    api = config.app.api
    assert secrets.TOSS_CLIENT_ID is not None and secrets.TOSS_CLIENT_SECRET is not None
    async with httpx.AsyncClient(base_url=api.base_url, timeout=api.timeout_sec) as http:
        cache = TokenCache(
            config.app.paths.token_path,
            secrets.TOSS_CLIENT_ID.get_secret_value(),
            secrets.TOSS_CLIENT_SECRET.get_secret_value(),
            http,
        )
        account_seq = int(secrets.TOSS_ACCOUNT_SEQ) if secrets.TOSS_ACCOUNT_SEQ else None
        client = TossClient(http=http, token_cache=cache, account_seq=account_seq, on_forbidden=on_forbidden)
        yield Runtime(config=config, secrets=secrets, http=http, client=client)
