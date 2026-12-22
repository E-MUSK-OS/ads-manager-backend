from types import SimpleNamespace
from fastapi.testclient import TestClient

from app import main as app_main


def test_cors_preflight_allows_configured_and_production_origins(monkeypatch):
    monkeypatch.setattr(
        app_main,
        "settings",
        SimpleNamespace(
            ENVIRONMENT="production",
            FRONTEND_URL="https://preview.example.com/",
            FRONTEND_BASE_URL="https://portal.example.com/dashboard",
        ),
    )
    resolved = app_main._build_cors_origins()
    assert resolved == [
        "https://preview.example.com",
        "https://portal.example.com",
        "https://netuadvertise.io",
        "https://www.netuadvertise.io",
    ]


def test_cors_preflight_on_auth_login_returns_allow_origin(monkeypatch):
    cors_mw = app_main.app.user_middleware[0]
    monkeypatch.setattr(app_main, "origins", ["https://netuadvertise.io"])
    monkeypatch.setattr(
        cors_mw,
        "kwargs",
        {**cors_mw.kwargs, "allow_origins": ["https://netuadvertise.io"]},
    )
    monkeypatch.setattr(app_main.app, "middleware_stack", app_main.app.build_middleware_stack())

    client = TestClient(app_main.app)
    res = client.options(
        "/auth/login",
        headers={
            "Origin": "https://netuadvertise.io",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert res.status_code == 200
    assert res.headers.get("access-control-allow-origin") == "https://netuadvertise.io"
    assert res.headers.get("access-control-allow-credentials") == "true"
