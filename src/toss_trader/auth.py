"""공유 토큰 캐시 (계획서 4.1, Task 2).

토스 Open API는 클라이언트당 유효 토큰이 1개다. 새로 발급하면 이전 토큰이 무효가 되므로
모든 프로세스(트레이더, CLI, 분석 작업)가 `state/private/token.json` 하나를 파일 락으로 공유한다.

- 만료 5분 전에만 재발급한다.
- 락을 잡은 뒤 파일을 다시 읽어, 다른 프로세스가 이미 갱신했으면 그 토큰을 쓴다.
- `401 invalid-token`을 받으면 `refresh_after_401(낡은 토큰)`으로 1회만 재발급한다.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
from filelock import FileLock

from toss_trader.logsetup import get_logger, register_secret

log = get_logger(__name__)

REFRESH_MARGIN_SEC = 300
LOCK_TIMEOUT_SEC = 30


class TokenError(RuntimeError):
    pass


@dataclass(frozen=True)
class CachedToken:
    access_token: str
    expires_at: float
    issued_at: float

    def valid_at(self, now: float) -> bool:
        return self.expires_at - now > REFRESH_MARGIN_SEC


class TokenCache:
    def __init__(
        self,
        path: Path,
        client_id: str,
        client_secret: str,
        http: httpx.AsyncClient,
        *,
        now: Callable[[], float] = time.time,
    ):
        self.path = Path(path)
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http
        self._now = now
        self._file_lock = FileLock(str(self.path) + ".lock", timeout=LOCK_TIMEOUT_SEC, thread_local=False)
        self._local_lock = asyncio.Lock()
        register_secret(client_secret)

    # ------------------------------------------------------------ public

    def peek(self) -> str | None:
        """발급 없이 캐시에 유효한 토큰이 있으면 돌려준다."""
        cached = self._read()
        return cached.access_token if cached and cached.valid_at(self._now()) else None

    async def get_token(self) -> str:
        cached = self._read()
        if cached and cached.valid_at(self._now()):
            return cached.access_token
        return await self._refresh(stale_token=None)

    async def refresh_after_401(self, stale_token: str) -> str:
        return await self._refresh(stale_token=stale_token)

    # ------------------------------------------------------------ internals

    async def _refresh(self, stale_token: str | None) -> str:
        async with self._local_lock:
            await asyncio.to_thread(self._file_lock.acquire)
            try:
                cached = self._read()
                if cached and cached.valid_at(self._now()):
                    if stale_token is None or cached.access_token != stale_token:
                        return cached.access_token
                token = await self._issue()
                self._write(token)
                return token.access_token
            finally:
                self._file_lock.release()

    async def _issue(self) -> CachedToken:
        issued_at = self._now()
        try:
            resp = await self._http.post(
                "/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as e:
            raise TokenError(f"토큰 발급 요청 실패: {type(e).__name__}") from None
        if resp.status_code != 200:
            code = _error_code(resp)
            raise TokenError(f"토큰 발급 실패: HTTP {resp.status_code} {code}")
        body = resp.json()
        if isinstance(body, dict) and isinstance(body.get("result"), dict):
            body = body["result"]
        access_token = body.get("access_token") or body.get("accessToken")
        expires_in = body.get("expires_in") or body.get("expiresIn") or 0
        if not access_token:
            raise TokenError("토큰 발급 응답에 access_token이 없음")
        register_secret(access_token)
        log.info("token_issued", expires_in=int(expires_in))
        return CachedToken(access_token, issued_at + float(expires_in), issued_at)

    def _read(self) -> CachedToken | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            token = CachedToken(str(data["access_token"]), float(data["expires_at"]), float(data["issued_at"]))
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError):
            log.warning("token_cache_corrupt")
            return None
        register_secret(token.access_token)
        return token

    def _write(self, token: CachedToken) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        payload = {"access_token": token.access_token, "expires_at": token.expires_at, "issued_at": token.issued_at}
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)


def _error_code(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        return str(err.get("code") or err.get("error") or "")
    return ""
