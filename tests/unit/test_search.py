import httpx
import pytest

from app.search import SearxngSearch


def _client(handler):
    transport = httpx.MockTransport(handler)
    return transport


@pytest.mark.asyncio
async def test_a_timeout_is_reported_with_its_type(monkeypatch):
    def boom(request):
        raise httpx.ReadTimeout("")

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=_client(boom), **kw))
    result = await SearxngSearch("http://searx").search("x")
    assert not result.ok
    assert "ReadTimeout" in result.error


@pytest.mark.asyncio
async def test_an_empty_result_names_the_engines_that_failed(monkeypatch):
    def reply(request):
        return httpx.Response(
            200, json={"results": [], "unresponsive_engines": [["duckduckgo", "CAPTCHA"]]}
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=_client(reply), **kw))
    result = await SearxngSearch("http://searx").search("x")
    assert not result.ok
    assert "duckduckgo (CAPTCHA)" in result.error
