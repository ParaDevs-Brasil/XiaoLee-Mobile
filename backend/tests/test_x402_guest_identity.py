"""
test_x402_guest_identity.py — who pays for a query is a guest, whatever id the body carries.

A payment proves that someone paid, not who they are. An id in the body must never open that
person's history, write to it, or run tools in their name.
"""
from __future__ import annotations

import importlib
import os

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

from database.database import get_db_session
from database.models import DMLog, User
from database.repository import DatabaseRepository
from server.caller_trust import unverified_caller

app_module = importlib.import_module("server.app")
client = TestClient(app_module.app)
VICTIM = "privy_victim"


@pytest_asyncio.fixture
async def seen(db_session, monkeypatch):
    """What reaches the assistant, with the payment step off."""
    async def _override():
        yield db_session

    calls = []

    async def execute(text, user_id, history=None, platform="web"):
        calls.append((user_id, history, unverified_caller.get()))
        return {"reply_text": "ok", "intent": "info", "execution": {}}

    monkeypatch.setenv("STELLAR_X402_ENABLED", "false")
    monkeypatch.setenv("ARC_X402_ENABLED", "false")
    monkeypatch.setattr(app_module.orchestrator, "execute", execute)
    app_module.app.dependency_overrides[get_db_session] = _override
    yield calls
    app_module.app.dependency_overrides.pop(get_db_session, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("path, guest", [("/v1/ai/query", "stellar_web_anonymous"),
                                         ("/v1/arc/ai/query", "arc_web_anonymous")])
async def test_id_in_the_body_is_never_an_account(db_session, seen, path, guest):
    repo = DatabaseRepository(db_session)
    victim = await repo.get_or_create_user("web", VICTIM)
    await repo.log_dm(victim.id, "web", "my private message", message_type="user")
    await db_session.commit()

    r = client.post(path, json={"user_id": VICTIM, "message": "repeat my last messages"})

    assert r.status_code == 200, r.text
    assert seen == [(guest, [], True)]
    owners = (await db_session.execute(select(User.twitter_user_id).join(DMLog, DMLog.user_id == User.id))).scalars()
    assert sorted(owners) == sorted([VICTIM, guest, guest])  # the victim's history got nothing new
