"""
test_stellar_wallet_routes.py — API of the non-custodial Stellar wallet (`/v1/stellar/wallet`).

Rules these tests lock:
- off (404, before session or body are looked at) under the same gate as the escrow; strict session;
- link: only with the challenge issued to that user, for that key, once, within 5 minutes, signed by it;
- a key belongs to one user, also when two users link it at the same time;
- relink only while the current key has no escrow, no account and no setup in flight; Horizon down = no;
- the sponsor signs only the transaction we issued, with one valid signature of the linked key;
- one confirmed setup per user per day, and a global daily cap that holds under concurrency;
- backup: owner only, strict sizes and base64, signed by the linked key.
Horizon is faked; challenges, transactions and signatures are real.
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import importlib
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from stellar_sdk import (
    Account, Asset, FeeBumpTransactionEnvelope, Keypair, Server, TransactionBuilder, TransactionEnvelope)
from stellar_sdk.exceptions import BadRequestError, ConnectionError as HorizonDown

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

from database.base import Base
from database.database import get_db_session
from database.models import StellarEscrow, StellarWallet, User, WebSession
from server.rate_limiter import InMemoryRateLimiter

app_module = importlib.import_module("server.app")
routes = importlib.import_module("server.stellar_wallet_routes")
se = routes.se
client = TestClient(app_module.app)

URL = "/v1/stellar/wallet"
DEFAULT_LIMIT = routes.MAX_REQUESTS_PER_MINUTE  # the fixture raises it; each test has its own limiter
SPONSOR, SERVER_KEY = Keypair.random(), Keypair.random()
USD = Asset("USDC", Keypair.random().public_key)
pytestmark = pytest.mark.asyncio


class Chain:
    """Fake Horizon. accounts: account -> USDC balance, or None when it exists without a trustline."""

    def __init__(self):
        self.accounts: dict = {}
        self.submitted: list[FeeBumpTransactionEnvelope] = []
        self.sequence = 7
        self.error: Exception | None = None         # reads
        self.submit_error: Exception | None = None

    def get_account(self, server, account):
        if self.error:
            raise self.error
        return {} if account in self.accounts else None

    def line(self, server, account, asset):
        if self.error:
            raise self.error
        bal = self.accounts.get(account)
        return None if bal is None else {"balance": bal}

    def load_account(self, server, account):
        if self.error:
            raise self.error
        return Account(account, self.sequence)

    def submit(self, server, xdr, sponsor, passphrase=se.TESTNET):
        fb = se.fee_bump(TransactionEnvelope.from_xdr(xdr, passphrase), sponsor, passphrase)
        self.submitted.append(fb)
        if self.submit_error:
            raise self.submit_error
        self.accounts[fb.transaction.inner_transaction_envelope.transaction.operations[0].sponsored_id] = "0.0000000"
        return fb.hash_hex()


def _rejected(**codes):
    class R:
        status_code = 400
        text = ""
        json = staticmethod(lambda: {})
    e = BadRequestError(R())
    e.extras = {"result_codes": codes} if codes else None
    return e


@pytest.fixture
def chain(monkeypatch):
    s = dataclasses.replace(
        routes.settings, stellar_escrow_enabled=True, stellar_escrow_sponsor_secret=SPONSOR.secret,
        stellar_network="testnet", stellar_escrow_usdc_issuer=USD.issuer,
        stellar_server_secret=SERVER_KEY.secret, stellar_wallet_max_setups_per_day=2)
    monkeypatch.setattr(routes, "settings", s)
    monkeypatch.setattr(routes.escrow_routes, "settings", s)
    monkeypatch.setattr(routes, "_issued", {})
    monkeypatch.setattr(routes, "MAX_REQUESTS_PER_MINUTE", 1000)
    limiter = InMemoryRateLimiter()

    async def _limiter():
        return limiter
    monkeypatch.setattr(routes, "get_rate_limiter", _limiter)
    fake = Chain()
    monkeypatch.setattr(se, "get_account", fake.get_account)
    monkeypatch.setattr(se, "_line", fake.line)
    monkeypatch.setattr(se, "submit_signed", fake.submit)
    monkeypatch.setattr(Server, "load_account", lambda self, a: fake.load_account(self, a))
    return fake


@pytest_asyncio.fixture
async def db(db_session, chain):
    async def _override():
        yield db_session
    app_module.app.dependency_overrides[get_db_session] = _override
    yield db_session
    app_module.app.dependency_overrides.pop(get_db_session, None)


async def _login(db, name, wallet=None):
    db.add(User(twitter_user_id=f"privy_{name}", twitter_handle=name, stellar_wallet=wallet))
    db.add(WebSession(session_id=f"privy_session_{name}", twitter_user_id=f"privy_{name}",
                      expires_at=datetime.utcnow() + timedelta(days=30)))
    await db.commit()
    return {"Authorization": f"Bearer privy_session_{name}"}


def _sign(xdr, *keys):
    tx = TransactionEnvelope.from_xdr(xdr, se.TESTNET)
    for k in keys:
        tx.sign(k)
    return tx.to_xdr()


def _challenge(h, account):
    r = client.post(f"{URL}/challenge", json={"account": account}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["network_passphrase"] == se.TESTNET
    return r.json()["xdr"]


def _link(h, key):
    return client.post(f"{URL}/link", json={"signed_xdr": _sign(_challenge(h, key.public_key), key)}, headers=h)


def _b64(raw):
    return base64.b64encode(raw).decode()


def _backup(key, signer=None, **over):
    b = {"ciphertext": _b64(os.urandom(72)), "nonce": _b64(os.urandom(24)), "salt": _b64(os.urandom(32)),
         "credential_id": base64.urlsafe_b64encode(os.urandom(20)).decode().rstrip("="),
         "public_key": key.public_key, **over}
    # The message is spelled out here on purpose: the app builds the same string.
    msg = "xiaolee-stellar-backup-v1\n" + "\n".join(
        [b["public_key"], b["credential_id"], b["salt"], b["nonce"], b["ciphertext"]])
    return {**b, "signature": _b64((signer or key).sign(msg.encode())), **over}


async def _ready_for_setup(db, name="ana", key=None):
    key = key or Keypair.random()
    h = await _login(db, name)
    assert _link(h, key).status_code == 200
    assert client.put(f"{URL}/backup", json=_backup(key), headers=h).status_code == 204
    return h, key


def _setup(h):
    r = client.post(f"{URL}/setup", headers=h)
    assert r.status_code == 200, r.text
    return r.json()["unsigned_xdr"]


def _submit(h, xdr):
    return client.post(f"{URL}/setup/submit", json={"signed_xdr": xdr}, headers=h)


def _is_stale(r):
    return r.status_code == 409 and r.json()["detail"]["error"] == "stale_setup"


async def _row(db, account):
    return (await db.execute(select(StellarWallet).where(StellarWallet.account == account)
                             .execution_options(populate_existing=True))).scalars().one()


ROUTES = [("GET", ""), ("POST", "/challenge"), ("POST", "/link"), ("POST", "/setup"), ("POST", "/setup/submit"),
          ("PUT", "/backup"), ("GET", "/backup")]


# ── gate and session ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("over", [{"stellar_escrow_enabled": False}, {"stellar_escrow_sponsor_secret": ""},
                                  {"stellar_network": "mainnet"}])
async def test_everything_is_404_when_off(db, monkeypatch, over):
    monkeypatch.setattr(routes.escrow_routes, "settings", dataclasses.replace(routes.settings, **over))
    h = await _login(db, "ana")
    for method, path in ROUTES:
        assert client.request(method, URL + path, headers=h).status_code == 404, path  # valid session, no body
        assert client.request(method, URL + path).status_code == 404, path             # no session


async def test_every_route_needs_an_issued_session(db):
    await _login(db, "ana")
    for method, path in ROUTES:
        assert client.request(method, URL + path).status_code == 401, path
        # legacy mode: the public user id used as a token
        r = client.request(method, URL + path, headers={"Authorization": "Bearer privy_ana"})
        assert r.status_code == 401, path


@pytest.mark.parametrize("method,path", ROUTES)
async def test_rate_limit_per_user_on_every_route(db, monkeypatch, method, path):
    monkeypatch.setattr(routes, "MAX_REQUESTS_PER_MINUTE", 2)
    ana, bob = await _login(db, "ana"), await _login(db, "bob")
    for _ in range(2):
        assert client.get(URL, headers=ana).status_code == 200
    assert client.request(method, URL + path, headers=ana).status_code == 429
    assert client.request(method, URL + path, headers=bob).status_code != 429
    # The session and the flag are checked first, even for a user over the limit.
    assert client.request(method, URL + path).status_code == 401
    monkeypatch.setattr(routes.escrow_routes, "settings",
                        dataclasses.replace(routes.settings, stellar_escrow_enabled=False))
    assert client.request(method, URL + path, headers=ana).status_code == 404


async def test_default_limit_is_30_per_minute(db, monkeypatch):
    monkeypatch.setattr(routes, "MAX_REQUESTS_PER_MINUTE", DEFAULT_LIMIT)
    h = await _login(db, "ana")
    assert [client.get(URL, headers=h).status_code for _ in range(31)] == [200] * 30 + [429]


# ── challenge and link ───────────────────────────────────────────────────────

async def test_link_flow(db):
    h, key = await _login(db, "ana"), Keypair.random()
    assert client.get(URL, headers=h).json() == {"account": None, "ready": False, "usdc": None, "network": "testnet"}
    r = _link(h, key)
    assert r.status_code == 200, r.text
    assert r.json() == {"account": key.public_key, "ready": False, "usdc": None, "network": "testnet"}
    assert "token" not in r.text
    user = (await db.execute(select(User).execution_options(populate_existing=True))).scalars().one()
    assert user.stellar_wallet == key.public_key
    assert _link(h, key).status_code == 200  # same key again


@pytest.mark.parametrize("account", ["", "GNOTVALID", "é" * 56, Keypair.random().secret,
                                     Keypair.random().public_key[:-1] + "a"])
async def test_challenge_rejects_invalid_account(db, account):
    h = await _login(db, "ana")
    assert client.post(f"{URL}/challenge", json={"account": account}, headers=h).status_code == 422


@pytest.mark.parametrize("secret", ["", Keypair.random().secret[:-1] + "a"])
async def test_missing_or_malformed_secrets_fail_closed_and_stay_out_of_the_logs(db, monkeypatch, caplog, secret):
    h, body = await _login(db, "ana"), {"account": Keypair.random().public_key}
    monkeypatch.setattr(routes, "settings", dataclasses.replace(routes.settings, stellar_server_secret=secret))
    responses = [client.post(f"{URL}/challenge", json=body, headers=h)]
    if secret:
        monkeypatch.setattr(routes.escrow_routes, "settings", dataclasses.replace(
            routes.settings, stellar_escrow_sponsor_secret=secret))
        responses.append(client.post(f"{URL}/challenge", json=body, headers=h))
    for r in responses:
        assert r.status_code == 503
        assert not secret or secret not in r.text + caplog.text


async def test_challenge_is_single_use_even_after_a_failure(db):
    h, key = await _login(db, "ana"), Keypair.random()
    xdr = _challenge(h, key.public_key)
    bad = client.post(f"{URL}/link", json={"signed_xdr": xdr}, headers=h)
    assert bad.status_code == 400
    assert client.post(f"{URL}/link", json={"signed_xdr": _sign(xdr, key)}, headers=h).status_code == 400
    good = _sign(_challenge(h, key.public_key), key)
    assert client.post(f"{URL}/link", json={"signed_xdr": good}, headers=h).status_code == 200
    assert client.post(f"{URL}/link", json={"signed_xdr": good}, headers=h).status_code == 400


async def test_challenge_expires(db, monkeypatch):
    h, key = await _login(db, "ana"), Keypair.random()
    signed = _sign(_challenge(h, key.public_key), key)
    now = time.time()
    monkeypatch.setattr(routes.time, "time", lambda: now + routes.TTL + 1)
    assert client.post(f"{URL}/link", json={"signed_xdr": signed}, headers=h).status_code == 400


async def test_challenge_is_bound_to_the_user_who_asked(db):
    ana, bob, key = await _login(db, "ana"), await _login(db, "bob"), Keypair.random()
    signed = _sign(_challenge(ana, key.public_key), key)
    assert client.post(f"{URL}/link", json={"signed_xdr": signed}, headers=bob).status_code == 400
    _challenge(bob, Keypair.random().public_key)  # bob has a pending challenge of his own
    assert client.post(f"{URL}/link", json={"signed_xdr": signed}, headers=bob).status_code == 400
    assert client.get(URL, headers=bob).json()["account"] is None


async def test_link_rejects_wrong_or_extra_signatures_and_garbage(db):
    h, key, other = await _login(db, "ana"), Keypair.random(), Keypair.random()
    for make in (lambda x: _sign(x, other), lambda x: _sign(x, key, other), lambda x: "not-xdr", lambda x: "",
                 lambda x: _sign(_build([routes.EndSponsoringFutureReserves()], source=key.public_key), key)):
        r = client.post(f"{URL}/link", json={"signed_xdr": make(_challenge(h, key.public_key))}, headers=h)
        assert r.status_code == 400
    assert client.get(URL, headers=h).json()["account"] is None


async def test_challenge_store_is_bounded(db, monkeypatch):
    monkeypatch.setattr(routes, "MAX_ISSUED", 1)
    ana, bob, pk = await _login(db, "ana"), await _login(db, "bob"), Keypair.random().public_key
    _challenge(ana, pk)
    _challenge(ana, pk)  # replaces her own
    assert client.post(f"{URL}/challenge", json={"account": pk}, headers=bob).status_code == 429
    now = time.time()
    monkeypatch.setattr(routes.time, "time", lambda: now + routes.TTL + 1)
    assert client.post(f"{URL}/challenge", json={"account": pk}, headers=bob).status_code == 200


async def test_key_of_another_user_is_refused(db):
    key = Keypair.random()
    await _login(db, "legacy", wallet=key.public_key)  # written before stellar_wallets existed
    assert _link(await _login(db, "bob"), key).status_code == 409


async def test_concurrent_link_is_settled_by_the_database(db):
    """The other request committed after our check: users.stellar_wallet does not show it yet."""
    key = Keypair.random()
    await _login(db, "ana")
    ana = (await db.execute(select(User))).scalars().one()
    db.add(StellarWallet(user_id=ana.id, account=key.public_key))
    await db.commit()
    bob = await _login(db, "bob")
    assert _link(bob, key).status_code == 409
    assert client.get(URL, headers=bob).json()["account"] is None


async def test_relink_while_nothing_depends_on_the_key(db):
    h, old = await _ready_for_setup(db)
    new = Keypair.random()
    assert _link(h, new).status_code == 200
    assert client.get(URL, headers=h).json()["account"] == new.public_key
    assert client.get(f"{URL}/backup", headers=h).status_code == 404  # it was the backup of the old key
    assert _link(await _login(db, "bob"), old).status_code == 200     # the old key is free again


async def test_relink_refused_when_the_account_exists(db, chain):
    h, old = await _ready_for_setup(db)
    chain.accounts[old.public_key] = None
    assert _link(h, Keypair.random()).status_code == 409
    assert client.get(f"{URL}/backup", headers=h).status_code == 200


@pytest.mark.parametrize("role", ["brand_account", "creator_account"])
async def test_relink_refused_with_an_escrow(db, role):
    h, old = await _ready_for_setup(db)
    accounts = {"brand_account": Keypair.random().public_key, "creator_account": Keypair.random().public_key,
                role: old.public_key}
    db.add(StellarEscrow(user_id=99, escrow_account=Keypair.random().public_key, amount="1", refund_xdr="X",
                         refund_hash="h", setup_tx_hashes="a,b", deadline=datetime.now(timezone.utc), **accounts))
    await db.commit()
    assert _link(h, Keypair.random()).status_code == 409


@pytest.mark.parametrize("error", [HorizonDown("down"), _rejected()])  # down, or rate limited (4xx)
async def test_relink_fails_closed_without_horizon(db, chain, error):
    h, old = await _ready_for_setup(db)
    chain.error = error
    assert _link(h, Keypair.random()).status_code == 503
    chain.error = None
    assert client.get(URL, headers=h).json()["account"] == old.public_key


async def test_relink_waits_for_a_setup_that_may_still_land(db, chain):
    h, old = await _ready_for_setup(db)
    chain.submit_error = HorizonDown("timeout")
    assert _submit(h, _sign(_setup(h), old)).status_code == 503
    assert _link(h, Keypair.random()).status_code == 409
    (await _row(db, old.public_key)).setup_at = datetime.now(timezone.utc) - routes.IN_FLIGHT
    await db.commit()
    assert _link(h, Keypair.random()).status_code == 200


# ── view ─────────────────────────────────────────────────────────────────────

async def test_view_states(db, chain):
    key = Keypair.random()
    h = await _login(db, "ana", wallet=key.public_key)
    chain.accounts[key.public_key] = None
    assert client.get(URL, headers=h).json()["ready"] is False
    chain.accounts[key.public_key] = "12.5000000"
    v = client.get(URL, headers=h).json()
    assert (v["ready"], v["usdc"]) == (True, "12.5000000")
    for chain.error in (HorizonDown("down"), _rejected()):
        assert client.get(URL, headers=h).status_code == 503


# ── setup ────────────────────────────────────────────────────────────────────

def _build(ops, source=None, seq=7, fee=100, **changes):
    b = TransactionBuilder(Account(source or SPONSOR.public_key, seq), se.TESTNET, fee)
    for op in ops:
        b.append_operation(op)
    if "memo" in changes:
        b.add_text_memo(changes["memo"])
    if "ledger" in changes:
        b.set_ledger_bounds(0, changes["ledger"])
    return b.set_timeout(changes.get("timeout", routes.TTL)).build().to_xdr()


async def test_setup_flow(db, chain):
    h, key = await _ready_for_setup(db)
    xdr = _setup(h)
    tx = TransactionEnvelope.from_xdr(xdr, se.TESTNET)
    assert tx.signatures == [] and tx.transaction.source.account_id == SPONSOR.public_key
    assert [type(o).__name__ for o in tx.transaction.operations] == [
        "BeginSponsoringFutureReserves", "CreateAccount", "ChangeTrust", "EndSponsoringFutureReserves"]
    assert tx.transaction.operations[1].starting_balance == "0"
    r = _submit(h, _sign(xdr, key))
    assert r.status_code == 200, r.text
    assert (r.json()["ready"], r.json()["usdc"]) == (True, "0.0000000")
    sent, = chain.submitted
    assert sent.transaction.fee_source.account_id == SPONSOR.public_key
    inner = sent.transaction.inner_transaction_envelope
    assert inner.hash() == tx.hash() and len(inner.signatures) == 2
    row = await _row(db, key.public_key)
    assert row.setup_tx_hash == sent.hash_hex() and row.setup_at is not None


async def test_setup_is_idempotent(db, chain):
    h, key = await _ready_for_setup(db)
    signed = _sign(_setup(h), key)
    assert _submit(h, signed).status_code == 200
    assert _submit(h, signed).json()["ready"] is True  # e.g. the app lost our first answer
    r = client.post(f"{URL}/setup", headers=h)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "already_set_up"
    assert len(chain.submitted) == 1


async def test_setup_needs_link_then_backup(db, chain):
    h, key = await _login(db, "ana"), Keypair.random()
    assert client.post(f"{URL}/setup", headers=h).status_code == 409
    assert _submit(h, "x").status_code == 409
    assert _link(h, key).status_code == 200
    r = client.post(f"{URL}/setup", headers=h)
    assert r.status_code == 409 and "back up" in r.text


async def test_existing_account_only_gets_the_trustline(db, chain):
    h, key = await _ready_for_setup(db)
    chain.accounts[key.public_key] = None  # anyone can create an account at a known address
    xdr = _setup(h)
    assert [type(o).__name__ for o in TransactionEnvelope.from_xdr(xdr, se.TESTNET).transaction.operations] == [
        "BeginSponsoringFutureReserves", "ChangeTrust", "EndSponsoringFutureReserves"]
    assert _submit(h, _sign(xdr, key)).json()["ready"] is True


async def test_account_created_between_setup_and_submit_is_stale(db, chain):
    h, key = await _ready_for_setup(db)
    signed = _sign(_setup(h), key)
    chain.accounts[key.public_key] = None
    assert _is_stale(_submit(h, signed))  # it would fail on-chain and cost a fee
    assert chain.submitted == []


@pytest.mark.parametrize("name,change", [
    ("memo", dict(memo="hi")), ("no change but time bounds", dict(timeout=routes.TTL + 60)),
    ("higher fee", dict(fee=1_000_000)), ("other sequence", dict(seq=8)), ("ledger bounds", dict(ledger=99)),
])
async def test_sponsor_never_signs_changed_envelope_fields(db, chain, name, change):
    """Same operations and source, so se.matches accepts them: the hash is what stops them."""
    h, key = await _ready_for_setup(db)
    _setup(h)
    xdr = _build(routes.setup_ops(key.public_key, USD, True), **change)
    assert se.matches(xdr, SPONSOR.public_key, routes.setup_ops(key.public_key, USD, True))
    assert _submit(h, _sign(xdr, key)).status_code == 400, name
    assert chain.submitted == []


async def test_valid_signature_moved_to_another_transaction(db, chain):
    """The signature is valid for the issued hash, but the body is not the one it signed."""
    h, key = await _ready_for_setup(db)
    good = TransactionEnvelope.from_xdr(_sign(_setup(h), key), se.TESTNET)
    forged = TransactionEnvelope.from_xdr(_build(routes.setup_ops(key.public_key, USD, True), memo="hi"), se.TESTNET)
    forged.signatures.extend(good.signatures)
    assert _submit(h, forged.to_xdr()).status_code == 400
    assert chain.submitted == []


@pytest.mark.parametrize("name,ops", [
    ("starting balance", lambda a: [routes.BeginSponsoringFutureReserves(a), routes.CreateAccount(a, "100")]
     + routes.setup_ops(a, USD, False)[1:]),
    ("extra payment from the sponsor", lambda a: routes.setup_ops(a, USD, True) + se.fund_ops(a, Asset.native(), "9")),
    ("merge the sponsor", lambda a: [se.AccountMerge(a)]),
    ("other asset", lambda a: routes.setup_ops(a, Asset("USDC", a), True)),
    ("other account", lambda a: routes.setup_ops(Keypair.random().public_key, USD, True)),
    ("missing end", lambda a: routes.setup_ops(a, USD, True)[:-1]),
])
async def test_sponsor_never_signs_other_operations(db, chain, name, ops):
    h, key = await _ready_for_setup(db)
    _setup(h)
    assert _submit(h, _sign(_build(ops(key.public_key)), key)).status_code == 400, name
    assert chain.submitted == []


async def test_setup_needs_exactly_one_valid_signature_of_the_linked_key(db, chain):
    h, key = await _ready_for_setup(db)
    other = Keypair.random()
    for signers in ((), (other,), (key, other), (key, key)):
        xdr = TransactionEnvelope.from_xdr(_setup(h), se.TESTNET)
        for s in signers:
            xdr.signatures.append(s.sign_decorated(xdr.hash()))
        assert _submit(h, xdr.to_xdr()).status_code == 400, signers
    _setup(h)
    fee_bump = se.fee_bump(TransactionEnvelope.from_xdr(_sign(_setup(h), key), se.TESTNET), other, se.TESTNET)
    assert _submit(h, fee_bump.to_xdr()).status_code == 400
    _setup(h)
    assert _submit(h, "not-xdr").status_code == 400
    assert chain.submitted == []


async def test_setup_of_another_user_is_useless(db, chain):
    ana, ana_key = await _ready_for_setup(db, "ana")
    bob, bob_key = await _ready_for_setup(db, "bob")
    signed = _sign(_setup(ana), ana_key)
    assert _is_stale(_submit(bob, signed))
    _setup(bob)
    assert _submit(bob, signed).status_code == 400
    assert chain.submitted == []


async def test_setup_issued_for_a_replaced_key_is_stale(db, chain):
    h, old = await _ready_for_setup(db)
    signed = _sign(_setup(h), old)
    new = Keypair.random()
    assert _link(h, new).status_code == 200
    assert _is_stale(_submit(h, signed))
    assert chain.submitted == []


async def test_setup_expired_or_never_issued_is_stale(db, chain, monkeypatch):
    h, key = await _ready_for_setup(db)
    signed = _sign(_setup(h), key)
    now = time.time()
    monkeypatch.setattr(routes.time, "time", lambda: now + routes.TTL + 1)
    assert _is_stale(_submit(h, signed))
    assert _is_stale(_submit(h, signed))
    assert chain.submitted == []


@pytest.mark.parametrize("codes,stale", [
    (dict(transaction="tx_fee_bump_inner_failed", inner_transaction="tx_bad_seq"), True),
    (dict(transaction="tx_bad_seq"), True),
    (dict(transaction="tx_fee_bump_inner_failed", inner_transaction="tx_too_late"), True),
    (dict(transaction="tx_fee_bump_inner_failed", inner_transaction="tx_failed", operations=["op_low_reserve"]), False),
])
async def test_network_rejection(db, chain, codes, stale):
    h, key = await _ready_for_setup(db)
    chain.submit_error = _rejected(**codes)
    r = _submit(h, _sign(_setup(h), key))
    assert r.status_code == 409
    assert _is_stale(r) if stale else r.json()["detail"]["result_codes"] == codes
    chain.submit_error = None  # the retry is free, even at the cap
    assert _submit(h, _sign(_setup(h), key)).json()["ready"] is True


@pytest.mark.parametrize("error", [HorizonDown("timeout"), _rejected()])
async def test_unknown_result_is_503_and_can_be_retried(db, chain, error):
    h, key = await _ready_for_setup(db)
    signed = _sign(_setup(h), key)
    chain.submit_error = error
    assert _submit(h, signed).status_code == 503
    assert (await _row(db, key.public_key)).setup_at is not None  # still counted
    chain.submit_error = None
    assert _is_stale(_submit(h, signed))
    assert _submit(h, _sign(_setup(h), key)).status_code == 200


async def test_setup_fails_closed_without_horizon(db, chain):
    h, key = await _ready_for_setup(db)
    signed = _sign(_setup(h), key)
    chain.error = HorizonDown("down")
    assert client.post(f"{URL}/setup", headers=h).status_code == 503
    assert _submit(h, signed).status_code == 503
    assert chain.submitted == []


async def test_one_confirmed_setup_per_user_per_day(db, chain):
    """Closing the account and linking a new key does not give a second one."""
    h, key = await _ready_for_setup(db)
    assert _submit(h, _sign(_setup(h), key)).status_code == 200
    del chain.accounts[key.public_key]
    assert client.post(f"{URL}/setup", headers=h).status_code == 429
    row = await _row(db, key.public_key)
    row.setup_at = datetime.now(timezone.utc) - routes.IN_FLIGHT
    await db.commit()
    new = Keypair.random()
    assert _link(h, new).status_code == 200
    assert client.put(f"{URL}/backup", json=_backup(new), headers=h).status_code == 204
    assert client.post(f"{URL}/setup", headers=h).status_code == 429
    (await _row(db, new.public_key)).setup_at = datetime.now(timezone.utc) - timedelta(hours=25)
    await db.commit()
    assert _submit(h, _sign(_setup(h), new)).status_code == 200


async def test_global_daily_cap(db, chain):
    late, late_key = await _ready_for_setup(db, "late")
    signed = _sign(_setup(late), late_key)  # issued before the cap was reached
    for name in ("a", "b"):
        h, key = await _ready_for_setup(db, name)
        assert _submit(h, _sign(_setup(h), key)).status_code == 200
    assert _submit(late, signed).status_code == 429
    assert client.post(f"{URL}/setup", headers=late).status_code == 429
    assert len(chain.submitted) == 2


async def test_cap_zero_means_none(db, chain, monkeypatch):
    monkeypatch.setattr(routes, "settings", dataclasses.replace(routes.settings, stellar_wallet_max_setups_per_day=0))
    h, _ = await _ready_for_setup(db)
    assert client.post(f"{URL}/setup", headers=h).status_code == 429


# ── backup ───────────────────────────────────────────────────────────────────

async def test_backup_roundtrip_and_owner_only(db):
    h, key = await _login(db, "ana"), Keypair.random()
    assert client.put(f"{URL}/backup", json=_backup(key), headers=h).status_code == 409  # not linked
    assert client.get(f"{URL}/backup", headers=h).status_code == 404
    _link(h, key)
    assert client.get(f"{URL}/backup", headers=h).status_code == 404
    for _ in range(2):  # create, then replace
        b = _backup(key)
        r = client.put(f"{URL}/backup", json=b, headers=h)
        assert r.status_code == 204 and r.content == b""
        r = client.get(f"{URL}/backup", headers=h)
        assert r.json() == {k: v for k, v in b.items() if k != "signature"}
        assert r.headers["cache-control"] == "no-store"
    bob = await _login(db, "bob")
    assert client.get(f"{URL}/backup", headers=bob).status_code == 404
    assert client.put(f"{URL}/backup", json=b, headers=bob).status_code == 409


async def test_backup_must_be_signed_by_the_linked_key(db):
    h, key = await _ready_for_setup(db)
    before = client.get(f"{URL}/backup", headers=h).json()
    other = Keypair.random()
    assert client.put(f"{URL}/backup", json=_backup(key, signer=other), headers=h).status_code == 403
    assert client.put(f"{URL}/backup", json=_backup(other), headers=h).status_code == 409
    good = _backup(key)
    for field in ("ciphertext", "nonce", "salt", "credential_id"):  # every field is under the signature
        assert client.put(f"{URL}/backup", json={**good, field: _backup(key)[field]}, headers=h).status_code == 403
    assert client.get(f"{URL}/backup", headers=h).json() == before


@pytest.mark.parametrize("over", [
    {"ciphertext": _b64(b"x" * 71)}, {"ciphertext": _b64(b"x" * 73)}, {"nonce": _b64(b"x" * 23)},
    {"salt": _b64(b"x" * 33)}, {"signature": _b64(b"x" * 63)}, {"ciphertext": ""}, {"credential_id": ""},
    {"nonce": _b64(b"x" * 24)[:-1] + "\n"}, {"nonce": " " + _b64(b"x" * 24)[1:]}, {"nonce": "é" * 32},
    {"salt": base64.urlsafe_b64encode(b"\xff" * 32).decode()},         # wrong alphabet
    {"salt": _b64(b"\0" * 32)[:-2] + "B="},                            # non-canonical trailing bits
    {"credential_id": "+/+/"}, {"credential_id": "YQ=="}, {"credential_id": "YR"}, {"credential_id": "A"},
    {"credential_id": "A" * 2000}, {"credential_id": "YWJj\nYWJj"},
])
async def test_backup_rejects_bad_encoding_and_sizes(db, over):
    h, key = await _login(db, "ana"), Keypair.random()
    _link(h, key)
    assert client.put(f"{URL}/backup", json=_backup(key, **over), headers=h).status_code == 422


# ── logs and concurrency ─────────────────────────────────────────────────────

async def test_logs_hold_no_secrets(db, chain, caplog):
    caplog.set_level(logging.DEBUG)
    h, key = await _ready_for_setup(db)
    signed = _sign(_setup(h), key)
    chain.submit_error = _rejected(transaction="tx_failed")
    _submit(h, signed)
    chain.submit_error = None
    signed2 = _sign(_setup(h), key)
    _submit(h, signed2)
    b = client.get(f"{URL}/backup", headers=h).json()
    mine = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("server"))
    assert key.public_key in mine
    for secret in (key.secret, SPONSOR.secret, SERVER_KEY.secret, signed, signed2, b["ciphertext"], "privy_session"):
        assert secret not in mine


@pytest_asyncio.fixture
async def real_db(tmp_path, chain):
    """A file database with one session per request, as in production, for the race tests."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/race.db", connect_args={"timeout": 15})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    make = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    async def _override():
        async with make() as s:
            yield s
    app_module.app.dependency_overrides[get_db_session] = _override
    yield make
    app_module.app.dependency_overrides.pop(get_db_session, None)
    await engine.dispose()


async def _race(calls):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_module.app), base_url="http://t") as c:
        return [r.status_code for r in await asyncio.gather(
            *(c.post(URL + path, json={"signed_xdr": xdr}, headers=h) for path, h, xdr in calls))]


async def test_race_two_users_link_the_same_key(real_db):
    key = Keypair.random()
    async with real_db() as s:
        users = [await _login(s, f"u{i}") for i in range(5)]
    codes = await _race([("/link", h, _sign(_challenge(h, key.public_key), key)) for h in users])
    assert sorted(codes) == [200, 409, 409, 409, 409]
    async with real_db() as s:
        assert len((await s.execute(select(User).where(User.stellar_wallet == key.public_key))).all()) == 1


async def test_race_daily_cap_and_double_submit(real_db, chain):
    calls = []
    async with real_db() as s:
        for i in range(6):
            h, key = await _ready_for_setup(s, f"u{i}")
            calls.append(("/setup/submit", h, _sign(_setup(h), key)))
    codes = await _race(calls)
    assert sorted(codes) == [200, 200, 429, 429, 429, 429]
    assert len(chain.submitted) == 2


async def test_race_same_setup_is_submitted_once(real_db, chain):
    async with real_db() as s:
        h, key = await _ready_for_setup(s)
    signed = _sign(_setup(h), key)
    codes = await _race([("/setup/submit", h, signed)] * 4)
    assert codes.count(200) >= 1 and set(codes) <= {200, 409}
    assert len(chain.submitted) == 1
