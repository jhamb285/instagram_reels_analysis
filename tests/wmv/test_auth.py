

def test_auth_disabled_opens_pages_and_api(monkeypatch):
    from fastapi import Request

    from reels_kg.wmv import auth, config

    monkeypatch.setattr(config, "WMV_AUTH_DISABLED", True)
    request = Request({"type": "http", "headers": [], "method": "GET", "path": "/wmv/api/stats"})
    assert auth.is_authenticated(request)
    auth.require_auth(request)  # does not raise
