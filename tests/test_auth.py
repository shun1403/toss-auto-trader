import asyncio
import json
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from toss_trader.auth import TokenCache, TokenError


def _token_response(token: str, expires_in: int = 86400) -> httpx.Response:
    return httpx.Response(200, json={"access_token": token, "token_type": "Bearer", "expires_in": expires_in})


@pytest.fixture
async def make_cache(tmp_path, clock, base_url):
    clients = []

    def _make(path=None):
        client = httpx.AsyncClient(base_url=base_url)
        clients.append(client)
        return TokenCache(
            path=path or tmp_path / "token.json",
            client_id="cid",
            client_secret="csecret",
            http=client,
            now=clock,
        )

    yield _make
    for c in clients:
        await c.aclose()


@respx.mock
async def test_issues_token_and_writes_cache(make_cache, tmp_path, base_url):
    route = respx.post(f"{base_url}/oauth2/token").mock(return_value=_token_response("tok-1"))
    cache = make_cache()
    assert await cache.get_token() == "tok-1"
    assert route.call_count == 1
    req = route.calls[0].request
    assert req.headers["content-type"].startswith("application/x-www-form-urlencoded")
    form = parse_qs(req.content.decode())
    assert form["grant_type"] == ["client_credentials"]
    assert form["client_id"] == ["cid"]
    data = json.loads((tmp_path / "token.json").read_text())
    assert data["access_token"] == "tok-1"


@respx.mock
async def test_reuses_valid_cached_token(make_cache, base_url):
    route = respx.post(f"{base_url}/oauth2/token").mock(return_value=_token_response("tok-1"))
    cache = make_cache()
    await cache.get_token()
    other_process = make_cache()
    assert await other_process.get_token() == "tok-1"
    assert route.call_count == 1


@respx.mock
async def test_refreshes_only_within_five_minutes_of_expiry(make_cache, clock, base_url):
    route = respx.post(f"{base_url}/oauth2/token").mock(
        side_effect=[_token_response("tok-1", 3600), _token_response("tok-2", 3600)]
    )
    cache = make_cache()
    await cache.get_token()
    clock.advance(3600 - 301)
    assert await cache.get_token() == "tok-1"
    clock.advance(2)
    assert await cache.get_token() == "tok-2"
    assert route.call_count == 2


@respx.mock
async def test_uses_token_refreshed_by_other_process_after_401(make_cache, base_url):
    route = respx.post(f"{base_url}/oauth2/token").mock(
        side_effect=[_token_response("tok-1"), _token_response("tok-2")]
    )
    a = make_cache()
    b = make_cache()
    await a.get_token()
    # b가 401을 받고 먼저 갱신
    assert await b.refresh_after_401("tok-1") == "tok-2"
    # a도 같은 낡은 토큰으로 401을 받았지만, 이미 갱신된 토큰을 그대로 쓴다
    assert await a.refresh_after_401("tok-1") == "tok-2"
    assert route.call_count == 2


@respx.mock
async def test_concurrent_requests_issue_single_token(make_cache, base_url):
    route = respx.post(f"{base_url}/oauth2/token").mock(return_value=_token_response("tok-1"))
    cache = make_cache()
    tokens = await asyncio.gather(*(cache.get_token() for _ in range(10)))
    assert set(tokens) == {"tok-1"}
    assert route.call_count == 1


@respx.mock
async def test_token_endpoint_error_raises_without_leaking_secret(make_cache, base_url):
    respx.post(f"{base_url}/oauth2/token").mock(
        return_value=httpx.Response(401, json={"code": "invalid-client", "message": "bad"})
    )
    cache = make_cache()
    with pytest.raises(TokenError) as exc:
        await cache.get_token()
    assert "csecret" not in str(exc.value)
    assert "invalid-client" in str(exc.value)


@respx.mock
async def test_corrupt_cache_file_is_replaced(make_cache, tmp_path, base_url):
    (tmp_path / "token.json").write_text("{not json", encoding="utf-8")
    respx.post(f"{base_url}/oauth2/token").mock(return_value=_token_response("tok-9"))
    assert await make_cache().get_token() == "tok-9"


async def test_peek_does_not_issue(make_cache):
    assert make_cache().peek() is None
