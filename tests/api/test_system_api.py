"""System endpoints, middleware behaviour and SPA fallback."""

from __future__ import annotations

from _env import ROOT

from app.core.config import settings


class _BrokenSessionFactory:
    def __call__(self):
        return self

    async def __aenter__(self):
        raise RuntimeError("db down")

    async def __aexit__(self, *exc_info):
        return False


class TestHealth:
    async def test_health_reports_db_and_redis(self, client):
        resp = await client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "ok": True,
            "db": True,
            "redis": True,
            "has_key": True,
        }

    async def test_health_does_not_require_auth(self, client):
        assert (await client.get("/api/health")).status_code == 200

    async def test_health_reports_db_failure(self, client, monkeypatch):
        from app.api.routers import system as system_module

        monkeypatch.setattr(system_module, "SessionLocal", _BrokenSessionFactory())
        body = (await client.get("/api/health")).json()
        assert body["db"] is False
        assert body["redis"] is True
        assert body["ok"] is False

    async def test_health_reports_redis_failure(self, client, monkeypatch):
        from app.api.routers import system as system_module

        class BrokenRedis:
            async def ping(self):
                raise RuntimeError("redis down")

        monkeypatch.setattr(system_module, "redis", BrokenRedis())
        body = (await client.get("/api/health")).json()
        assert body["redis"] is False
        assert body["db"] is True
        assert body["ok"] is False


class TestMetrics:
    async def test_metrics_endpoint_serves_prometheus_text(self, client):
        await client.get("/api/health")
        resp = await client.get("/metrics")

        assert resp.status_code == 200
        assert "text/plain" in resp.headers["content-type"]
        assert "version=" in resp.headers["content-type"]
        assert "# HELP novels_api_requests_total" in resp.text
        assert "novels_api_requests_total{" in resp.text
        assert 'path="/api/health"' in resp.text

    async def test_metrics_requires_no_auth(self, client):
        assert (await client.get("/metrics")).status_code == 200


class TestModels:
    async def test_fallback_when_upstream_unavailable(self, auth_user, monkeypatch):
        from app.services import llm

        async def empty():
            return []

        monkeypatch.setattr(llm, "list_upstream_models", empty)
        resp = await auth_user.client.get("/api/models")

        assert resp.status_code == 200
        body = resp.json()
        assert body["source"] == "fallback"
        assert body["models"] == [settings.model_default, settings.model_alt]
        assert body["default"] == settings.model_default
        assert body["context_budget"] == settings.context_budget
        assert body["context_trigger"] == int(
            settings.context_budget * settings.context_trigger_ratio
        )

    async def test_upstream_models_are_intersected(self, auth_user, monkeypatch):
        from app.services import llm

        async def upstream():
            return [settings.model_default, "other-model"]

        monkeypatch.setattr(llm, "list_upstream_models", upstream)
        body = (await auth_user.client.get("/api/models")).json()

        assert body["source"] == "upstream"
        assert body["models"] == [settings.model_default]
        assert body["default"] == settings.model_default

    async def test_only_alt_model_upstream(self, auth_user, monkeypatch):
        from app.services import llm

        async def upstream():
            return [settings.model_alt]

        monkeypatch.setattr(llm, "list_upstream_models", upstream)
        body = (await auth_user.client.get("/api/models")).json()

        assert body["models"] == [settings.model_alt]
        assert body["default"] == settings.model_alt

    async def test_requires_login(self, client):
        assert (await client.get("/api/models")).status_code == 401


class TestObservabilityMiddleware:
    async def test_request_id_header_is_set(self, client):
        resp = await client.get("/api/health")
        request_id = resp.headers["X-Request-ID"]
        assert len(request_id) == 12
        int(request_id, 16)

    async def test_request_id_differs_between_requests(self, client):
        first = (await client.get("/api/health")).headers["X-Request-ID"]
        second = (await client.get("/api/health")).headers["X-Request-ID"]
        assert first != second

    async def test_asset_cache_header(self, client):
        # The SPA is built, so /assets is mounted; a miss must not crash.
        resp = await client.get("/assets/definitely-missing.js")
        assert resp.status_code == 404

    async def test_existing_asset_is_cached_immutably(self, client):
        assets = ROOT / "web" / "dist" / "assets"
        if not assets.is_dir():
            return
        files = [p for p in assets.iterdir() if p.is_file()]
        if not files:
            return

        resp = await client.get(f"/assets/{files[0].name}")
        assert resp.status_code == 200
        assert "immutable" in resp.headers.get("Cache-Control", "")

    async def test_slow_request_is_logged(self, client, monkeypatch, caplog):
        from types import SimpleNamespace

        from app import main as main_module

        monkeypatch.setattr(
            main_module,
            "settings",
            SimpleNamespace(slow_request_ms=0, app_origin=settings.app_origin),
        )
        with caplog.at_level("WARNING", logger="novels.api"):
            resp = await client.get("/api/health")
        assert resp.status_code == 200
        assert "slow_request" in caplog.text


class TestSameOriginGuard:
    async def test_cross_site_post_rejected(self, client):
        resp = await client.post(
            "/api/auth/register",
            json={"username": "crosssite", "password": "Passw0rd!123"},
            headers={"Origin": "http://evil.example.com"},
        )
        assert resp.status_code == 403
        assert resp.json()["detail"] == "跨站请求被拒绝"

    async def test_same_origin_post_allowed(self, client):
        resp = await client.post(
            "/api/auth/register",
            json={"username": "sameorigin1", "password": "Passw0rd!123"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        assert resp.status_code == 200

    async def test_get_with_foreign_origin_allowed(self, client):
        resp = await client.get(
            "/api/health", headers={"Origin": "http://evil.example.com"}
        )
        assert resp.status_code == 200


class TestSpaFallback:
    async def test_unknown_api_path_is_404_json(self, client):
        resp = await client.get("/api/no-such-endpoint")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Not Found"

    async def test_deep_api_path_is_404(self, client):
        resp = await client.get("/api/v1/unknown/deep")
        assert resp.status_code == 404

    async def test_index_html_served_directly(self, client):
        if not (ROOT / "web" / "dist" / "index.html").is_file():
            return
        resp = await client.get("/index.html")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]

    async def test_index_served_for_unknown_page(self, client):
        resp = await client.get("/some/spa/route")
        if (ROOT / "web" / "dist" / "index.html").is_file():
            assert resp.status_code == 200
            assert "text/html" in resp.headers["content-type"]
        else:
            assert resp.status_code == 404


class TestUnhandledExceptionMiddleware:
    async def test_exceptions_are_logged_and_reraised(self, caplog):
        from starlette.requests import Request

        from app.main import observability

        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/explode",
                "query_string": b"",
                "headers": [],
            }
        )

        async def broken(request):
            raise RuntimeError("kaboom")

        with caplog.at_level("ERROR", logger="novels.api"):
            try:
                await observability(request, broken)
            except RuntimeError as exc:
                assert str(exc) == "kaboom"
            else:
                raise AssertionError("exception must propagate")
        assert "api_error" in caplog.text
