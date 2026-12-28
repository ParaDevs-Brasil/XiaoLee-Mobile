"""
test_auth_hardening.py — nobody gets a session or an identity without proving it.

- the routes that trusted an address or a user id from the request are gone, and their sessions no longer work;
- a webhook without a configured secret is refused, not accepted.
"""
from __future__ import annotations

import dataclasses
import importlib
import os
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

from database.models import User, WebSession
from server.campaigns_routes import resolve_optional_identity, resolve_verified_identity

app_module = importlib.import_module("server.app")
client = TestClient(app_module.app)
UPDATE = {"message": {"text": "hi", "chat": {"id": 1}, "from": {"id": 1}}}


@pytest.mark.parametrize("path", ["/auth/google/login", "/user/someone/wallet"])
def test_routes_that_trusted_the_request_are_gone(path):
    assert client.post(path, json={"address": "0x" + "a" * 40}).status_code in (404, 405)


@pytest.mark.asyncio
@pytest.mark.parametrize("resolve", [resolve_verified_identity, resolve_optional_identity])
async def test_sessions_from_the_old_route_are_refused(db_session, resolve):
    db_session.add_all([User(twitter_user_id="victim", twitter_handle="v"),
                        WebSession(session_id="google_session_x", twitter_user_id="victim",
                                   expires_at=datetime.utcnow() + timedelta(days=1))])
    await db_session.commit()
    with pytest.raises(HTTPException) as e:
        await resolve(db_session, "Bearer google_session_x")
    assert e.value.status_code == 401


@pytest.mark.parametrize("path", ["/v1/integrations/telegram/webhook", "/v1/integrations/x/webhook"])
def test_webhook_without_a_secret_is_refused(monkeypatch, path):
    monkeypatch.setattr(app_module, "settings", dataclasses.replace(
        app_module.settings, telegram_webhook_secret="", x_webhook_secret=""))
    assert client.post(path, json=UPDATE).status_code == 401
