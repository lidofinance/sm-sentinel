import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from sentinel.modules import distribution

LOG = {"operators": {"7": {"validators": {"100": {"strikes": 2}}}}}


async def _gateway(request: web.Request) -> web.Response:
    match request.match_info["gateway"]:
        case "healthy":
            return web.json_response(LOG)
        case "html":
            return web.Response(text="<html></html>", content_type="text/html")
        case "broken":
            return web.Response(text="{", content_type="application/json")
        case _:
            return web.Response(status=429, text="switching to a service worker gateway only")


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["blocked", "html", "broken"])
async def test_distribution_log_comes_from_the_next_gateway(monkeypatch, first):
    app = web.Application()
    app.router.add_get("/{gateway}/ipfs/QmCID", _gateway)
    async with TestServer(app) as server:
        gateways = tuple(str(server.make_url(f"/{name}")) for name in (first, "healthy"))
        monkeypatch.setattr(distribution, "IPFS_GATEWAYS", gateways)

        assert await distribution.default_distribution_log_fetcher("QmCID") == LOG


@pytest.mark.asyncio
async def test_distribution_log_fails_when_every_gateway_fails(monkeypatch):
    app = web.Application()
    app.router.add_get("/{gateway}/ipfs/QmCID", _gateway)
    async with TestServer(app) as server:
        monkeypatch.setattr(distribution, "IPFS_GATEWAYS", (str(server.make_url("/blocked")),))

        with pytest.raises(aiohttp.ClientError, match="No IPFS gateway returned QmCID"):
            await distribution.default_distribution_log_fetcher("QmCID")
