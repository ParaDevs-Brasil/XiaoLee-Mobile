"""
test_stellar_escrow_routes.py — API and refund job of the native Stellar escrow (`/v1/stellar/escrows`).

Rules these tests lock:
- off (404) unless STELLAR_ESCROW_ENABLED, a sponsor key and Testnet are all set;
- input validation: wallet registered, valid and distinct creator, amount, deadline window;
- per-brand cap on unfunded escrows (each one holds Xiaolee's reserves);
- the escrow is public (anyone can verify), but only its parties get or submit transactions;
- Xiaolee fee-bumps only the exact fund/release tx of that escrow, never anything else;
- funding is refused if the on-chain verification finds any problem;
- nothing is submitted that would fail on-chain (brand without USDC, creator or brand without trustline);
- the job refunds only funded escrows past the deadline whose brand can receive, and marks escrows closed elsewhere.
Network calls (Horizon) are faked; tx matching runs for real.
"""
from __future__ import annotations

import dataclasses
import importlib
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select
from stellar_sdk import Account, Asset, Keypair, TransactionBuilder
from stellar_sdk.exceptions import BadRequestError

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

from database.database import get_db_session
from database.models import StellarEscrow, User, WebSession

app_module = importlib.import_module("server.app")
routes = importlib.import_module("server.stellar_escrow_routes")
se = routes.se
client = TestClient(app_module.app)

SPONSOR = Keypair.random()
BRAND, CREATOR, OUTSIDER = (Keypair.random().public_key for _ in range(3))
ISSUER = Keypair.random().public_key
USD = Asset("USDC", ISSUER)
pytestmark = pytest.mark.asyncio


class Fake:
    """Stands in for the Horizon-touching functions of the escrow module."""

    def __init__(self):
        self.created, self.submitted, self.refunds = [], [], []
        self.problems: list = []
        self.reject: BadRequestError | None = None
        self.gone: set = set()
        self.no_receive: set = set()
        self.no_spend: set = set()

    def get_account(self, server, account):
        return None if account in self.gone else {}

    def can_receive(self, server, account, asset, amount):
        return account not in self.no_receive

    def can_spend(self, server, account, asset, amount):
        return account not in self.no_spend

    def create_escrow(self, server, sponsor, brand, creator, asset, amount, deadline):
        self.created.append((brand, creator, amount, deadline))
        eid = Keypair.random().public_key
        return se.EscrowSetup(escrow_id=eid, refund_xdr="REFUND", refund_hash="h" * 64, deadline=deadline,
                              amount=amount, setup_hashes=["a" * 64, "b" * 64])

    def verify_escrow(self, *a, **k):
        return self.problems

    def build_unsigned(self, server, source, ops, passphrase=se.TESTNET):
        return _tx(source, ops)

    def submit_signed(self, server, xdr, sponsor, passphrase=se.TESTNET):
        if self.reject:
            raise self.reject
        self.submitted.append(xdr)
        return "f" * 64

    def submit_refund(self, server, xdr, sponsor, passphrase=se.TESTNET):
        if self.reject:
            raise self.reject
        self.refunds.append(xdr)
        return "r" * 64


def _tx(source, ops):
    b = TransactionBuilder(Account(source, 1), se.TESTNET, 100)
    for op in ops:
        b.append_operation(op)
    return b.set_timeout(60).build()


def _rejected():
    class R:
        status_code = 400
        text = ""
        json = staticmethod(lambda: {"extras": {"result_codes": {"transaction": "tx_bad_auth"}}})
    e = BadRequestError(R())
    e.extras = {"result_codes": {"transaction": "tx_bad_auth"}}
    return e


@pytest_asyncio.fixture
async def db(db_session, monkeypatch):
    async def _override():
        yield db_session

    app_module.app.dependency_overrides[get_db_session] = _override
    monkeypatch.setattr(routes, "settings", dataclasses.replace(
        routes.settings, stellar_escrow_enabled=True, stellar_escrow_sponsor_secret=SPONSOR.secret,
        stellar_network="testnet", stellar_escrow_usdc_issuer=ISSUER, stellar_escrow_max_unfunded=2))
    fake = Fake()
    for name in ("create_escrow", "verify_escrow", "build_unsigned", "submit_signed", "submit_refund",
                 "get_account", "can_receive", "can_spend"):
        monkeypatch.setattr(se, name, getattr(fake, name))
    db_session.fake = fake
    yield db_session
    app_module.app.dependency_overrides.pop(get_db_session, None)


async def _login(db, name, wallet=None):
    db.add(User(twitter_user_id=f"privy_{name}", twitter_handle=name, stellar_wallet=wallet))
    db.add(WebSession(session_id=f"privy_session_{name}", twitter_user_id=f"privy_{name}",
                      expires_at=datetime.utcnow() + timedelta(days=30)))
    await db.commit()
    return {"Authorization": f"Bearer privy_session_{name}"}


def _body(**over):
    b = {"creator_account": CREATOR, "amount": "100", "deadline": int(time.time()) + 7200}
    b.update(over)
    return b


async def _escrow(db, status="created", deadline_in=7200):
    row = StellarEscrow(
        user_id=1, escrow_account=Keypair.random().public_key, brand_account=BRAND, creator_account=CREATOR,
        amount="100", deadline=datetime.now(timezone.utc) + timedelta(seconds=deadline_in),
        refund_xdr=f"REFUND-{status}", refund_hash="h" * 64, status=status, setup_tx_hashes="a,b")
    db.add(row)
    await db.commit()
    return row


# ── feature flag ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("over", [{"stellar_escrow_enabled": False}, {"stellar_escrow_sponsor_secret": ""},
                                  {"stellar_network": "mainnet"}])
async def test_off_unless_enabled_with_sponsor_on_testnet(db, monkeypatch, over):
    monkeypatch.setattr(routes, "settings", dataclasses.replace(routes.settings, **over))
    h = await _login(db, "brand", BRAND)
    assert client.post("/v1/stellar/escrows", json=_body(), headers=h).status_code == 404


# ── create ───────────────────────────────────────────────────────────────────

async def test_create_uses_the_logged_brand_wallet(db):
    h = await _login(db, "brand", BRAND)
    r = client.post("/v1/stellar/escrows", json=_body(amount="12.5000000"), headers=h)
    assert r.status_code == 201, r.text
    v = r.json()
    assert (v["brand_account"], v["creator_account"], v["amount"], v["status"]) == (BRAND, CREATOR, "12.5", "created")
    assert v["explorer_url"].endswith(v["escrow_account"])
    assert db.fake.created[0][:3] == (BRAND, CREATOR, "12.5")
    row = (await db.execute(select(StellarEscrow))).scalars().one()
    assert row.refund_xdr == "REFUND"


async def test_create_needs_a_registered_wallet(db):
    h = await _login(db, "nowallet")
    assert client.post("/v1/stellar/escrows", json=_body(), headers=h).status_code == 409


@pytest.mark.parametrize("over", [
    {"creator_account": "GNOTVALID"},
    {"creator_account": BRAND},
    {"creator_account": SPONSOR.public_key},
    {"amount": "0"}, {"amount": "-1"}, {"amount": "abc"}, {"amount": "1.00000001"}, {"amount": "1000001"},
    {"deadline": int(time.time()) + 60},
    {"deadline": int(time.time()) + 200 * 86400},
])
async def test_create_rejects_bad_input(db, over):
    h = await _login(db, "brand", BRAND)
    assert client.post("/v1/stellar/escrows", json=_body(**over), headers=h).status_code == 422
    assert db.fake.created == []


async def test_unfunded_cap_per_brand(db):
    h = await _login(db, "brand", BRAND)
    for _ in range(2):
        assert client.post("/v1/stellar/escrows", json=_body(), headers=h).status_code == 201
    assert client.post("/v1/stellar/escrows", json=_body(), headers=h).status_code == 429


async def test_daily_cap_for_all_brands(db, monkeypatch):
    monkeypatch.setattr(routes, "settings", dataclasses.replace(routes.settings, stellar_escrow_max_per_day=2))
    codes = []
    for name in ("one", "two", "three"):
        h = await _login(db, name, Keypair.random().public_key)
        codes.append(client.post("/v1/stellar/escrows", json=_body(), headers=h).status_code)
    assert codes == [201, 201, 429] and len(db.fake.created) == 2
    for row in (await db.execute(select(StellarEscrow))).scalars():
        row.created_at -= timedelta(days=1, minutes=1)
    await db.commit()
    assert client.post("/v1/stellar/escrows", json=_body(), headers=h).status_code == 201


async def test_create_reports_network_rejection(db, monkeypatch):
    h = await _login(db, "brand", BRAND)

    def boom(*a, **k):
        raise _rejected()
    monkeypatch.setattr(se, "create_escrow", boom)
    r = client.post("/v1/stellar/escrows", json=_body(), headers=h)
    assert r.status_code == 409 and "tx_bad_auth" in r.text
    assert (await db.execute(select(StellarEscrow))).scalars().first() is None


# ── read ─────────────────────────────────────────────────────────────────────

async def test_escrow_is_public_and_list_shows_both_parties(db):
    row = await _escrow(db)
    r = client.get(f"/v1/stellar/escrows/{row.escrow_account}")
    assert r.status_code == 200 and r.json()["refund_xdr"] == "REFUND-created"
    assert client.get(f"/v1/stellar/escrows/{OUTSIDER}").status_code == 404
    h = await _login(db, "creator", CREATOR)
    assert [e["escrow_account"] for e in client.get("/v1/stellar/escrows", headers=h).json()] == [row.escrow_account]
    h2 = await _login(db, "outsider", OUTSIDER)
    assert client.get("/v1/stellar/escrows", headers=h2).json() == []


# ── fund / release ───────────────────────────────────────────────────────────

async def test_fund_flow(db):
    row = await _escrow(db)
    h = await _login(db, "brand", BRAND)
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/tx", json={"action": "fund"}, headers=h)
    assert r.status_code == 200, r.text
    signed = r.json()["unsigned_xdr"]  # signatures are checked by the network, not by us
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/submit",
                    json={"action": "fund", "signed_xdr": signed}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "funded" and r.json()["fund_tx_hash"] == "f" * 64


async def test_fund_refused_when_verification_fails(db):
    row = await _escrow(db)
    db.fake.problems = ["master key weight is not 0"]
    h = await _login(db, "brand", BRAND)
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/tx", json={"action": "fund"}, headers=h)
    assert r.status_code == 409 and "master key" in r.text


async def test_only_parties_get_transactions(db):
    row = await _escrow(db, status="funded")
    for name, wallet in (("outsider", OUTSIDER), ("nowallet", None)):
        h = await _login(db, name, wallet)
        r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/tx", json={"action": "release"}, headers=h)
        assert r.status_code == 404
    h = await _login(db, "creator", CREATOR)  # creator cannot fund, can release
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/tx", json={"action": "fund"}, headers=h)
    assert r.status_code == 404
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/tx", json={"action": "release"}, headers=h)
    assert r.status_code == 200


async def test_state_machine(db):
    h = await _login(db, "brand", BRAND)
    created = await _escrow(db, "created")
    assert client.post(f"/v1/stellar/escrows/{created.escrow_account}/tx", json={"action": "release"},
                       headers=h).status_code == 409
    for status in ("funded", "released", "refunded", "closed"):
        row = await _escrow(db, status)
        assert client.post(f"/v1/stellar/escrows/{row.escrow_account}/tx", json={"action": "fund"},
                           headers=h).status_code == 409


async def test_release_flow(db):
    row = await _escrow(db, status="funded")
    h = await _login(db, "creator", CREATOR)
    xdr = _tx(row.escrow_account, se.close_ops(CREATOR, BRAND, USD, "100")).to_xdr()
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/submit",
                    json={"action": "release", "signed_xdr": xdr}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "released"


@pytest.mark.parametrize("name,source,ops", [
    ("pays someone else", "escrow", lambda e: se.close_ops(OUTSIDER, BRAND, USD, "100")),
    ("merges elsewhere", "escrow", lambda e: se.close_ops(CREATOR, OUTSIDER, USD, "100")),
    ("smaller amount", "escrow", lambda e: se.close_ops(CREATOR, BRAND, USD, "99")),
    ("other asset", "escrow", lambda e: se.close_ops(CREATOR, BRAND, Asset("USDC", BRAND), "100")),
    ("extra op", "escrow", lambda e: se.close_ops(CREATOR, BRAND, USD, "100") + se.fund_ops(OUTSIDER, USD, "1")),
    ("other source", "outsider", lambda e: se.close_ops(CREATOR, BRAND, USD, "100")),
    ("fund tx sent as release", "brand", lambda e: se.fund_ops(e, USD, "100")),
])
async def test_xiaolee_fee_bumps_only_the_exact_tx(db, name, source, ops):
    row = await _escrow(db, status="funded")
    src = {"escrow": row.escrow_account, "outsider": OUTSIDER, "brand": BRAND}[source]
    h = await _login(db, "brand", BRAND)
    xdr = _tx(src, ops(row.escrow_account)).to_xdr()
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/submit",
                    json={"action": "release", "signed_xdr": xdr}, headers=h)
    assert r.status_code == 400, name
    assert db.fake.submitted == []


async def test_garbage_xdr_rejected(db):
    row = await _escrow(db, status="funded")
    h = await _login(db, "brand", BRAND)
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/submit",
                    json={"action": "release", "signed_xdr": "not-xdr"}, headers=h)
    assert r.status_code == 400


async def test_submit_reports_network_rejection_and_keeps_status(db):
    row = await _escrow(db, status="funded")
    db.fake.reject = _rejected()
    h = await _login(db, "brand", BRAND)
    xdr = _tx(row.escrow_account, se.close_ops(CREATOR, BRAND, USD, "100")).to_xdr()
    r = client.post(f"/v1/stellar/escrows/{row.escrow_account}/submit",
                    json={"action": "release", "signed_xdr": xdr}, headers=h)
    assert r.status_code == 409 and "tx_bad_auth" in r.text
    await db.refresh(row)
    assert row.status == "funded"


# ── refund job ───────────────────────────────────────────────────────────────

async def test_refund_job_only_funded_and_past_deadline(db):
    due = await _escrow(db, "funded", deadline_in=-10)
    not_due = await _escrow(db, "funded", deadline_in=3600)
    unfunded = await _escrow(db, "created", deadline_in=-10)  # refund would fail and burn its sequence
    released = await _escrow(db, "released", deadline_in=-10)
    assert await routes.refund_due(db, None, SPONSOR, USD) == 1
    assert db.fake.refunds == [due.refund_xdr]
    for row, status in ((due, "refunded"), (not_due, "funded"), (unfunded, "created"), (released, "released")):
        await db.refresh(row)
        assert row.status == status
    assert due.close_tx_hash == "r" * 64


async def test_refund_job_marks_closed_when_account_is_gone(db):
    row = await _escrow(db, "funded", deadline_in=-10)
    db.fake.reject = _rejected()
    db.fake.gone = {row.escrow_account}
    assert await routes.refund_due(db, None, SPONSOR, USD) == 0
    await db.refresh(row)
    assert row.status == "closed"


async def test_refund_job_keeps_funded_on_transient_rejection(db):
    row = await _escrow(db, "funded", deadline_in=-10)
    db.fake.reject = _rejected()
    await routes.refund_due(db, None, SPONSOR, USD)
    await db.refresh(row)
    assert row.status == "funded"  # retried next cycle


# ── nothing that would fail on-chain is submitted ────────────────────────────

@pytest.mark.parametrize("action,status,attr,who", [
    ("fund", "created", "no_spend", BRAND),
    ("release", "funded", "no_receive", CREATOR),
    ("release", "funded", "gone", BRAND),
])
async def test_blocked_on_tx_and_on_submit(db, action, status, attr, who):
    row = await _escrow(db, status=status)
    h = await _login(db, "brand", BRAND)
    url = f"/v1/stellar/escrows/{row.escrow_account}"
    signed = client.post(f"{url}/tx", json={"action": action}, headers=h).json()["unsigned_xdr"]
    setattr(db.fake, attr, {who})  # state changes after the device got the tx
    assert client.post(f"{url}/tx", json={"action": action}, headers=h).status_code == 409
    r = client.post(f"{url}/submit", json={"action": action, "signed_xdr": signed}, headers=h)
    assert r.status_code == 409 and db.fake.submitted == []
    await db.refresh(row)
    assert row.status == status


async def test_fund_submit_reverifies_the_escrow(db):
    row = await _escrow(db)
    h = await _login(db, "brand", BRAND)
    url = f"/v1/stellar/escrows/{row.escrow_account}"
    signed = client.post(f"{url}/tx", json={"action": "fund"}, headers=h).json()["unsigned_xdr"]
    db.fake.problems = ["escrow already holds funds"]
    r = client.post(f"{url}/submit", json={"action": "fund", "signed_xdr": signed}, headers=h)
    assert r.status_code == 409 and db.fake.submitted == []


async def test_refund_job_waits_for_the_brand_trustline(db):
    row = await _escrow(db, "funded", deadline_in=-10)
    db.fake.no_receive = {BRAND}
    assert await routes.refund_due(db, None, SPONSOR, USD) == 0
    await db.refresh(row)
    assert (row.status, db.fake.refunds) == ("funded", [])  # not submitted: it would burn the refund
    db.fake.no_receive = set()
    assert await routes.refund_due(db, None, SPONSOR, USD) == 1


def test_malformed_sponsor_secret_never_reaches_the_error_text(monkeypatch):
    """The refund loop logs whatever `_ctx` raises."""
    bad = SPONSOR.secret[:-1] + ("A" if SPONSOR.secret[-1] != "A" else "B")
    monkeypatch.setattr(routes, "settings", dataclasses.replace(
        routes.settings, stellar_escrow_enabled=True, stellar_escrow_sponsor_secret=bad, stellar_network="testnet"))
    with pytest.raises(ValueError) as e:
        routes._ctx()
    assert bad not in str(e.value) and "STELLAR_ESCROW_SPONSOR_SECRET" in str(e.value)
    assert e.value.__suppress_context__
