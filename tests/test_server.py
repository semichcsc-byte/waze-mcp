"""Unit tests for the Waze MCP server.

``pywaze`` is fully mocked, so these run offline (no calls to Waze).
"""

from __future__ import annotations

import asyncio
import functools

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from pywaze.route_calculator import CalcRoutesResponse, WRCError

import server


class _FakeClient:
    """Stand-in for pywaze's WazeRouteCalculator async context manager."""

    def __init__(self, *, routes=None, coords=None, error=None):
        self._routes = routes if routes is not None else []
        self._coords = coords
        self._error = error
        self.calls = 0
        self.last_kwargs: dict = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def calc_routes(self, *args, **kwargs):
        self.calls += 1
        self.last_kwargs = kwargs
        if self._error is not None:
            raise self._error
        return self._routes

    async def address_to_coords(self, *args, **kwargs):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._coords


@pytest.fixture(autouse=True)
def _clear_cache():
    yield
    for expiry, _ in server._cache.values():
        expiry.cancel()
    server._cache.clear()


def _patch(monkeypatch, **kwargs) -> _FakeClient:
    fake = _FakeClient(**kwargs)
    monkeypatch.setattr(
        server.route_calculator, "WazeRouteCalculator", lambda **_: fake
    )
    return fake


def _route(duration, distance, name, streets=()):
    return CalcRoutesResponse(
        duration=duration,
        distance=distance,
        name=name,
        street_names=list(streets),
    )


async def test_get_travel_time_returns_best_route(monkeypatch):
    _patch(monkeypatch, routes=[_route(24.93, 26.37, "A5", ["A5"])])
    result = await server.get_travel_time("a", "b", region="EU")
    assert result.duration_minutes == 24.9
    assert result.distance_km == 26.37
    assert result.route_name == "A5"


@pytest.mark.parametrize(("requested", "limit"), [(0, 1), (3, 3), (99, 5)])
async def test_get_routes_caps_request_and_response(monkeypatch, requested, limit):
    fake = _patch(monkeypatch, routes=[_route(10, 5, f"A{i}") for i in range(6)])
    result = await server.get_routes("a", "b", alternatives=requested)
    assert [r.route_name for r in result.routes] == [f"A{i}" for i in range(limit)]
    assert fake.last_kwargs["alternatives"] == limit


async def test_geocode_normalises_empty_bounds(monkeypatch):
    _patch(monkeypatch, coords={"lat": 41.0, "lon": -8.0, "bounds": {}})
    result = await server.geocode_address("Porto")
    assert result.lat == 41.0
    assert result.lng == -8.0
    assert result.bounds is None


async def test_invalid_region_raises(monkeypatch):
    _patch(monkeypatch, routes=[_route(1, 1, "x")])
    with pytest.raises(ValueError, match="Unsupported region"):
        await server.get_travel_time("a", "b", region="ZZ")


async def test_no_route_raises(monkeypatch):
    _patch(monkeypatch, routes=[])
    with pytest.raises(server.WazeError):
        await server.get_travel_time("a", "b", region="EU")


async def test_backend_error_is_wrapped(monkeypatch):
    _patch(monkeypatch, error=WRCError("boom"))
    with pytest.raises(server.WazeError):
        await server.get_travel_time("a", "b", region="EU")


async def test_results_are_cached(monkeypatch):
    fake = _patch(monkeypatch, routes=[_route(10, 5, "A1")])
    await server.get_travel_time("a", "b", region="EU")
    await server.get_travel_time("a", "b", region="EU")
    assert fake.calls == 1  # second call served from cache


async def test_cache_expires_without_another_request(monkeypatch):
    monkeypatch.setattr(server, "CACHE_TTL", 0.01)
    _patch(monkeypatch, routes=[_route(10, 5, "A1")])
    await server.get_travel_time("a", "b")
    assert server._cache
    await asyncio.sleep(0.03)
    assert not server._cache


async def test_cache_evicts_oldest_entry_at_capacity(monkeypatch):
    monkeypatch.setattr(server, "_CACHE_MAX_ENTRIES", 2)
    fake = _patch(monkeypatch, routes=[_route(10, 5, "A1")])
    for origin in ("a", "b", "c", "b"):
        await server.get_travel_time(origin, "end")
    assert fake.calls == 3
    await server.get_travel_time("a", "end")
    assert fake.calls == 4


async def test_http_initializes_on_configured_host_with_token(monkeypatch):
    test_mcp = MCPServer("test")
    monkeypatch.setattr(
        test_mcp,
        "streamable_http_app",
        functools.partial(test_mcp.streamable_http_app, json_response=True),
    )
    monkeypatch.setattr(server, "mcp", test_mcp)
    app = server._build_http_app("streamable-http", "test-token", ("mcp.example.test",))
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://mcp.example.test"
    ) as client:
        assert (await client.get("/health")).status_code == 200
        assert (await client.post("/mcp", json=initialize)).status_code == 401
        client.headers.update({
            "Authorization": "Bearer test-token",
            "Accept": "application/json, text/event-stream",
        })
        assert (await client.post(
            "/mcp", json=initialize, headers={"Origin": "https://mcp.example.test"}
        )).status_code == 200
        assert (await client.post(
            "/mcp", json=initialize, headers={"Host": "localhost:8000"}
        )).status_code == 200
        assert (await client.post(
            "/mcp", json=initialize, headers={"Host": "other.example.test"}
        )).status_code == 421


def test_http_remote_host_requires_token():
    with pytest.raises(ValueError, match="requires a bearer token"):
        server._build_http_app("streamable-http", None, ("mcp.example.test",))


def test_http_rejects_non_exact_allowed_host():
    with pytest.raises(ValueError, match="exact hosts"):
        server._build_http_app("streamable-http", "test-token", ("mcp.example.test:*",))


async def test_tools_registered_and_read_only():
    tools = await server.mcp.list_tools()
    names = {t.name for t in tools}
    assert names == {"get_travel_time", "get_routes", "geocode_address"}
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
