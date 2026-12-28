"""
test_chat_app_stellar_wallet.py — the chat knows the Stellar wallet created in the app.

Rules these tests lock:
- the account comes from the verified session, never from the request body or a legacy bearer;
- with the feature off, or on a bot channel, the chat stays exactly as it was;
- in the app the assistant never offers the Freighter swap, and says how to create the wallet.
"""
from __future__ import annotations

import dataclasses
import importlib
import json
import os
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

from database.database import get_db_session
from database.models import StellarWallet, User, WebSession
from server.caller_trust import app_stellar_wallet
from server.integrations.stellar_adapter import BalanceResult

app_module = importlib.import_module("server.app")
client = TestClient(app_module.app)
service = app_module.orchestrator
MINE, OTHER = "G" + "A" * 55, "G" + "B" * 55
SESSION = {"Authorization": "Bearer session_ana"}


@pytest_asyncio.fixture
async def seen(db_session, monkeypatch):
    """Sends /chat with a fake orchestrator and returns the wallet the orchestrator would see."""
    async def _db():
        yield db_session

    user = User(twitter_user_id="privy_ana", twitter_handle="ana")
    db_session.add_all([user, WebSession(session_id="session_ana", twitter_user_id="privy_ana",
                                         expires_at=datetime.utcnow() + timedelta(days=1))])
    await db_session.flush()
    db_session.add(StellarWallet(user_id=user.id, account=MINE))
    await db_session.commit()
    got = []

    async def _execute(*a, **k):
        got.append(app_stellar_wallet.get())
        return {"intent": {"action": "help", "confidence": 1, "entities": {}}, "reply_text": "ok", "execution": {}}

    monkeypatch.setattr(service, "execute", _execute)
    monkeypatch.setitem(app_module.app.dependency_overrides, get_db_session, _db)

    def send(enabled=True, headers=SESSION, **body):
        monkeypatch.setattr(app_module, "settings",
                            dataclasses.replace(app_module.settings, stellar_escrow_enabled=enabled))
        r = client.post("/chat", json={"message": "hi", "platform": "web", **body}, headers=headers)
        assert r.status_code == 200, r.text
        return got[-1]

    return send


@pytest.mark.asyncio
async def test_account_comes_from_the_verified_session(seen):
    assert seen() == MINE
    assert seen(stellar_wallet=OTHER) == MINE


@pytest.mark.asyncio
async def test_unverified_caller_gets_no_account(seen):
    assert seen(headers={}) == ""
    assert seen(headers={"Authorization": "Bearer privy_ana"}) == ""
    assert seen(headers={}, user_id="privy_ana") == ""


@pytest.mark.asyncio
async def test_off_nothing_changes(seen):
    assert seen(enabled=False) is None
    assert app_stellar_wallet.get() is None  # the default bot channels run with


@pytest.fixture
def wallet():
    yield app_stellar_wallet.set
    app_stellar_wallet.set(None)


def _names(evm=None, stellar=None):
    return {t["function"]["name"] for t in service._tools_for(stellar, evm)}


def test_prompt_and_tools(wallet):
    before, tools_before = service._build_agentic_system_prompt(None, "mobile"), _names()
    assert "STELLAR IN THIS APP" not in before and "stellar_swap_quote" in tools_before
    wallet("")
    assert "Create Stellar wallet" in service._build_agentic_system_prompt(None, "mobile")
    wallet(MINE)
    assert MINE in service._build_agentic_system_prompt(None, "mobile")
    assert _names() == tools_before - {"stellar_swap_quote"}
    assert "stellar_swap_quote" not in _names(evm="0x1", stellar=OTHER)
    assert "arc_swap_prepare" in _names(evm="0x1")


@pytest.mark.asyncio
@pytest.mark.parametrize("message, wallet_connected, agentic", [
    ("Qual meu saldo na Stellar e na Arc?", True, True),
    ("What is my balance on Arc?", True, True),
    ("Qual o saldo da tesouraria no Arc?", True, False),
    ("What is the campaign budget balance on Arc?", True, False),
    ("What is the balance on Arc?", False, False),
])
async def test_own_balance_is_not_answered_with_the_treasury(monkeypatch, message, wallet_connected, agentic):
    async def _agentic(*a, **k):
        return "agentic"

    async def _reply(**k):
        return "treasury"

    monkeypatch.setattr(service, "claude_engine", object())
    monkeypatch.setattr(service, "_execute_agentic", _agentic)
    monkeypatch.setattr(service.gemini, "generate_reply", _reply)
    note = f"[System Note: User connected wallet is 0x{'a' * 40} on arc] " if wallet_connected else ""
    assert (await service.execute(note + message, "u") == "agentic") is agentic


@pytest.mark.asyncio
async def test_balance_reads_only_the_in_app_wallet(wallet, monkeypatch):
    asked = []

    async def _balance(account):
        asked.append(account)
        return BalanceResult(wallet=account, xlm=0.0, assets=[{"asset_code": "USDC", "balance": 5.0}], network="testnet")

    monkeypatch.setattr(service.stellar, "get_balance", _balance)
    run = service._make_stellar_executor(OTHER, {"actions": [], "execution": None})
    wallet("")
    assert json.loads(await run("stellar_get_balance", {}))["error"] == "no_wallet"
    wallet(MINE)
    out = json.loads(await run("stellar_get_balance", {"wallet": OTHER}))
    assert asked == [MINE] and out["network"] == "testnet" and out["assets"][0]["balance"] == 5.0
