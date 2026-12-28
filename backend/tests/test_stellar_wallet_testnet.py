"""
Stellar Testnet run of the wallet API (Instawards D2): link -> backup -> setup -> ready.
Hits the real Testnet (friendbot + Horizon), so it is opt-in:

    RUN_STELLAR_TESTNET=1 pytest tests/test_stellar_wallet_testnet.py -v -s -p no:cacheprovider --no-cov

Throwaway sponsor and user keys; the trustline is to Circle's Testnet USDC (the default issuer).
Printed lines (accounts, hashes) are the evidence for the test report.
"""
import base64
import dataclasses
import importlib
import os

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select
from stellar_sdk import Keypair, Server, TransactionBuilder, TransactionEnvelope

from database.database import get_db_session
from database.models import StellarWallet, User, WebSession
from datetime import datetime, timedelta

app_module = importlib.import_module("server.app")
routes = importlib.import_module("server.stellar_wallet_routes")
NET, URL = routes.se.TESTNET, "/v1/stellar/wallet"
HORIZON = "https://horizon-testnet.stellar.org"

pytestmark = [
    pytest.mark.integration, pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("RUN_STELLAR_TESTNET") != "1", reason="needs RUN_STELLAR_TESTNET=1"),
]


def _friendbot(account):
    httpx.get("https://friendbot.stellar.org", params={"addr": account}, timeout=60).raise_for_status()


def _sign(xdr, key):
    tx = TransactionEnvelope.from_xdr(xdr, NET)
    tx.sign(key)
    return tx.to_xdr()


@pytest_asyncio.fixture
async def env(db_session, monkeypatch):
    sponsor = Keypair.random()
    _friendbot(sponsor.public_key)
    s = dataclasses.replace(
        routes.settings, stellar_escrow_enabled=True, stellar_escrow_sponsor_secret=sponsor.secret,
        stellar_network="testnet", stellar_horizon_url=HORIZON, stellar_server_secret=Keypair.random().secret)
    monkeypatch.setattr(routes, "settings", s)
    monkeypatch.setattr(routes.escrow_routes, "settings", s)

    async def _override():
        yield db_session
    app_module.app.dependency_overrides[get_db_session] = _override
    yield db_session, sponsor, TestClient(app_module.app)
    app_module.app.dependency_overrides.pop(get_db_session, None)


async def _link_and_backup(db, c, name):
    key = Keypair.random()
    db.add(User(twitter_user_id=name, twitter_handle=name))
    db.add(WebSession(session_id=f"session_{name}", twitter_user_id=name,
                      expires_at=datetime.utcnow() + timedelta(days=1)))
    await db.commit()
    h = {"Authorization": f"Bearer session_{name}"}
    xdr = c.post(f"{URL}/challenge", json={"account": key.public_key}, headers=h).json()["xdr"]
    r = c.post(f"{URL}/link", json={"signed_xdr": _sign(xdr, key)}, headers=h)
    assert r.status_code == 200 and r.json()["ready"] is False, r.text
    b = {k: base64.b64encode(os.urandom(n)).decode() for k, n in routes.BACKUP_BYTES.items()}
    b.update(credential_id="Y3JlZGVudGlhbA", public_key=key.public_key)
    b["signature"] = base64.b64encode(key.sign(routes.backup_message(routes.Backup(**b)))).decode()
    assert c.put(f"{URL}/backup", json=b, headers=h).status_code == 204
    return key, h


async def _setup(db, c, key, h):
    xdr = c.post(f"{URL}/setup", headers=h).json()["unsigned_xdr"]
    r = c.post(f"{URL}/setup/submit", json={"signed_xdr": _sign(xdr, key)}, headers=h)
    assert r.status_code == 200, r.text
    row = (await db.execute(select(StellarWallet).where(StellarWallet.account == key.public_key)
                            .execution_options(populate_existing=True))).scalars().one()
    print(f"\naccount={key.public_key} setup={row.setup_tx_hash}")


async def test_link_backup_setup_ready(env):
    db, sponsor, c = env
    server = Server(HORIZON)
    key, h = await _link_and_backup(db, c, "ana")

    # Another transaction takes the sponsor's sequence: the setup is stale, and a new one works.
    stale = _sign(c.post(f"{URL}/setup", headers=h).json()["unsigned_xdr"], key)
    tx = (TransactionBuilder(server.load_account(sponsor.public_key), NET, 100)
          .append_bump_sequence_op(0).set_timeout(60).build())
    tx.sign(sponsor)
    server.submit_transaction(tx)
    r = c.post(f"{URL}/setup/submit", json={"signed_xdr": stale}, headers=h)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "stale_setup", r.text

    await _setup(db, c, key, h)
    v = c.get(URL, headers=h).json()
    assert v == {"account": key.public_key, "ready": True, "usdc": "0.0000000", "network": "testnet"}
    acc = server.accounts().account_id(key.public_key).call()
    assert acc["sponsor"] == sponsor.public_key
    assert [b["balance"] for b in acc["balances"] if b["asset_type"] == "native"] == ["0.0000000"]
    # Xiaolee pays the reserves but has no authority over the account.
    assert [(s["key"], s["weight"]) for s in acc["signers"]] == [(key.public_key, 1)]


async def test_account_that_already_exists_gets_the_trustline(env):
    db, _, c = env
    key, h = await _link_and_backup(db, c, "bob")
    _friendbot(key.public_key)
    assert c.get(URL, headers=h).json()["ready"] is False
    await _setup(db, c, key, h)
    assert c.get(URL, headers=h).json()["ready"] is True
