"""
test_stellar_escrow_routes.py — API and refund job of the native Stellar escrow (`/v1/stellar/escrows`).

Rules these tests lock:
- off (404) unless STELLAR_ESCROW_ENABLED, a sponsor key and Testnet are all set; rate limit per user;
- input validation: wallet registered, valid, distinct and ready creator, amount, deadline window, own campaign;
- per-brand cap on unfunded escrows (each one holds Xiaolee's reserves), expired ones included for a day;
- the escrow is public (anyone can verify), but only its parties get or submit transactions;
- two-step release: the brand approves, the creator releases, both sign the same deterministic tx;
- Xiaolee fee-bumps only the exact fund/release tx of that escrow, with the valid signatures of its parties;
- funding is refused if the on-chain verification finds any problem;
- nothing is submitted that would fail on-chain (brand without USDC, creator or brand without trustline);
- a lost answer never leaves a wrong status, and Horizon being down is never read as a result;
- the job refunds only funded escrows past the deadline whose brand can receive, and expires unfunded ones.
Horizon is faked; transactions, hashes and signatures are real.
"""
from __future__ import annotations

import dataclasses
import importlib
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select
from stellar_sdk import Account, AccountMerge, Asset, Keypair, Server, TransactionBuilder, TransactionEnvelope
from stellar_sdk.exceptions import BadRequestError, BadResponseError, ConnectionError as HorizonDown

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

from database.database import get_db_session
from database.models import Campaign, StellarEscrow, User, WebSession
from server.rate_limiter import InMemoryRateLimiter

app_module = importlib.import_module("server.app")
routes = importlib.import_module("server.stellar_escrow_routes")
se = routes.se
client = TestClient(app_module.app)

URL = "/v1/stellar/escrows"
DEFAULT_LIMIT = routes.MAX_REQUESTS_PER_MINUTE  # the fixture raises it; each test has its own limiter
SPONSOR, BRAND_KEY, CREATOR_KEY, OUTSIDER_KEY = (Keypair.random() for _ in range(4))
BRAND, CREATOR, OUTSIDER = BRAND_KEY.public_key, CREATOR_KEY.public_key, OUTSIDER_KEY.public_key
ISSUER = Keypair.random().public_key
USD = Asset("USDC", ISSUER)
SEQ = 1000
pytestmark = pytest.mark.asyncio


class Chain:
    """Fake Horizon: escrow balances, transactions in ledgers, and ways to fail."""

    def __init__(self):
        self.created, self.submitted = [], []
        self.balances: dict[str, str] = {}   # open escrow accounts
        self.ledger: dict[str, tuple] = {}   # hash (fee-bump or inner) -> (successful, fee-bump hash)
        self.problems: list = []
        self.gone: set = set()
        self.merged: set = set()             # closed by a transaction nobody here knows
        self.no_receive: set = set()
        self.no_spend: set = set()
        self.sequence = 7
        self.down = False                    # reads fail
        self.fail: Exception | None = None   # the submission answers this ...
        self.lands = False                   # ... but the transaction is in a ledger anyway
        self.down_after_submit = False
        self.on_submit = lambda: None

    def _read(self):
        if self.down:
            raise HorizonDown("no answer")

    def get_account(self, server, account):
        self._read()
        if account in (BRAND, CREATOR):
            return None if account in self.gone else {"balances": []}
        if account not in self.balances:
            return None
        return {"balances": [{"asset_code": "USDC", "asset_issuer": ISSUER, "balance": self.balances[account]}]}

    def can_receive(self, server, account, asset, amount):
        self._read()
        return account not in self.no_receive

    def can_spend(self, server, account, asset, amount):
        self._read()
        return account not in self.no_spend

    def is_closed(self, server, account):
        self._read()
        return account in self.merged

    def load_account(self, server, account):
        self._read()
        return Account(account, self.sequence)

    def verify_escrow(self, *a, **k):
        self._read()
        return self.problems

    def tx_result(self, server, tx_hash):
        self._read()
        return self.ledger.get(tx_hash)

    def create_escrow(self, server, sponsor, brand, creator, asset, amount, deadline):
        self.created.append((brand, creator, amount, deadline))
        eid = Keypair.random().public_key
        refund = se.build_refund_tx(eid, SEQ, brand, asset, amount, deadline)
        self.balances[eid] = "0.0000000"
        return se.EscrowSetup(escrow_id=eid, refund_xdr=refund.to_xdr(), refund_hash=refund.hash_hex(),
                              deadline=deadline, amount=amount, setup_hashes=["a" * 64, "b" * 64])

    def land(self, inner, tx_hash=None, ok=True):
        """Put `inner` in a ledger, fee-bumped as `tx_hash` by anyone."""
        tx_hash = tx_hash or "9" * 64
        self.ledger[inner.hash_hex()] = self.ledger[tx_hash] = (ok, tx_hash)
        first = inner.transaction.operations[0]
        if not ok:
            return
        if first.destination.account_id in self.balances:
            self.balances[first.destination.account_id] = "100.0000000"
        else:
            self.balances.pop(inner.transaction.source.account_id, None)

    def submit(self, server, bumped):
        self.submitted.append(bumped)
        self.on_submit()
        if self.fail is None or self.lands:
            self.land(bumped.transaction.inner_transaction_envelope, bumped.hash_hex())
        self.down = self.down or self.down_after_submit
        if self.fail:
            raise self.fail
        return bumped.hash_hex()

    @property
    def inner(self):
        return [b.transaction.inner_transaction_envelope for b in self.submitted]


class _Response:
    def __init__(self, status):
        self.status_code, self.text = status, ""

    def json(self):
        return {}


def _rejected(code="tx_bad_auth"):
    e = BadRequestError(_Response(400))
    e.extras = {"result_codes": {"transaction": code}}
    return e


LOST = [HorizonDown("read timed out"), BadResponseError(_Response(504)), BadRequestError(_Response(429)), KeyError("hash")]


@pytest_asyncio.fixture
async def db(db_session, monkeypatch):
    async def _override():
        yield db_session

    app_module.app.dependency_overrides[get_db_session] = _override
    monkeypatch.setattr(routes, "settings", dataclasses.replace(
        routes.settings, stellar_escrow_enabled=True, stellar_escrow_sponsor_secret=SPONSOR.secret,
        stellar_network="testnet", stellar_escrow_usdc_issuer=ISSUER, stellar_escrow_max_unfunded=2))
    monkeypatch.setattr(routes, "MAX_REQUESTS_PER_MINUTE", 1000)
    monkeypatch.setattr(routes, "MAX_RETRY_S", 0)
    routes._retry_at.clear()
    limiter = InMemoryRateLimiter()

    async def _limiter():
        return limiter
    monkeypatch.setattr(routes, "get_rate_limiter", _limiter)
    chain = Chain()
    for name in ("create_escrow", "verify_escrow", "get_account", "can_receive", "can_spend", "tx_result", "submit", "is_closed"):
        monkeypatch.setattr(se, name, getattr(chain, name))
    monkeypatch.setattr(Server, "load_account", lambda self, a: chain.load_account(self, a))
    db_session.chain = chain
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


async def _escrow(db, status="created", deadline_in=7200, approved=False):
    eid, deadline = Keypair.random().public_key, int(time.time()) + deadline_in
    refund = se.build_refund_tx(eid, SEQ, BRAND, USD, "100", deadline)
    row = StellarEscrow(
        user_id=1, escrow_account=eid, brand_account=BRAND, creator_account=CREATOR,
        amount="100", deadline=datetime.fromtimestamp(deadline, timezone.utc),
        refund_xdr=refund.to_xdr(), refund_hash=refund.hash_hex(), status=status, setup_tx_hashes="a,b")
    if approved:
        row.brand_signature = routes.base64.b64encode(BRAND_KEY.sign(routes._release_tx(row).hash())).decode()
    db.add(row)
    await db.commit()
    if status in ("created", "funded", "expired"):
        db.chain.balances[eid] = "100.0000000" if status == "funded" else "0.0000000"
    return row


def _post(row, path, headers, **body):
    return client.post(f"{URL}/{row.escrow_account}/{path}", json=body, headers=headers)


def _sign(xdr, *keys):
    tx = TransactionEnvelope.from_xdr(xdr, se.TESTNET)
    for k in keys:
        tx.sign(k)
    return tx.to_xdr()


def _do(row, action, headers, *keys):
    """What the app does: ask for the tx, sign it, submit it."""
    r = _post(row, "tx", headers, action=action)
    assert r.status_code == 200, r.text
    return _post(row, "submit", headers, action=action, signed_xdr=_sign(r.json()["unsigned_xdr"], *keys))


def _is(response, status, code):
    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    assert detail["error"] == code and detail["message"], detail
    return detail


def _job(db):
    return routes.refund_due(db, None, SPONSOR)


def _signers(envelope):
    """Who signed, by verifying every signature."""
    out = []
    for s in envelope.signatures:
        for name, key in (("brand", BRAND_KEY), ("creator", CREATOR_KEY)):
            try:
                key.verify(envelope.hash(), s.signature)
                out.append(name)
            except Exception:
                pass
    assert len(out) == len(envelope.signatures)
    return sorted(out)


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
    assert db.chain.created[0][:3] == (BRAND, CREATOR, "12.5")
    row = (await db.execute(select(StellarEscrow))).scalars().one()
    assert row.refund_xdr == v["refund_xdr"] and row.refund_hash == v["refund_hash"]
    assert (v["approved"], v["fund_tx_hash"], v["close_tx_hash"]) == (False, None, None)


async def test_create_needs_a_registered_wallet(db):
    h = await _login(db, "nowallet")
    _is(client.post("/v1/stellar/escrows", json=_body(), headers=h), 409, "wallet_required")


@pytest.mark.parametrize("over", [
    {"creator_account": "GNOTVALID"},
    {"creator_account": BRAND},
    {"creator_account": SPONSOR.public_key},
    {"amount": "0"}, {"amount": "-1"}, {"amount": "abc"}, {"amount": "NaN"}, {"amount": "Infinity"}, {"amount": "1.00000001"}, {"amount": "1000001"},
    {"deadline": int(time.time()) + 60},
    {"deadline": int(time.time()) + 200 * 86400},
    {"campaign_id": 999}, {"campaign_id": 2**40},
])
async def test_create_rejects_bad_input(db, over):
    h = await _login(db, "brand", BRAND)
    assert client.post("/v1/stellar/escrows", json=_body(**over), headers=h).status_code == 422
    assert db.chain.created == []


async def test_unfunded_cap_per_brand(db):
    h = await _login(db, "brand", BRAND)
    for _ in range(2):
        assert client.post("/v1/stellar/escrows", json=_body(), headers=h).status_code == 201
    _is(client.post("/v1/stellar/escrows", json=_body(), headers=h), 429, "too_many_open")


async def test_expired_escrows_count_for_a_day(db):
    """They free the brand, but not at once: each one still holds our reserves."""
    h = await _login(db, "brand", BRAND)
    rows = [await _escrow(db, "expired", deadline_in=-10) for _ in range(2)]
    _is(client.post(URL, json=_body(), headers=h), 429, "too_many_open")
    rows[0].created_at -= timedelta(days=1, minutes=1)
    await db.commit()
    assert client.post(URL, json=_body(), headers=h).status_code == 201
    _is(client.post(URL, json=_body(), headers=h), 429, "too_many_open")  # one created + one expired today


async def test_old_escrows_that_nobody_can_fund_do_not_block_the_brand(db):
    """A stranger can send dust to an escrow, and then it can never be funded."""
    h = await _login(db, "brand", BRAND)
    for _ in range(2):
        (await _escrow(db)).created_at -= timedelta(days=1, minutes=1)
    await db.commit()
    assert client.post(URL, json=_body(), headers=h).status_code == 201


async def test_failed_creates_count_for_the_day(db, monkeypatch):
    """They leave no row, but may leave our reserves locked."""
    h = await _login(db, "brand", BRAND)
    tries = []

    def fails(*a):
        tries.append(a)
        raise LOST[0]
    monkeypatch.setattr(se, "create_escrow", fails)
    for _ in range(routes.MAX_CREATES_PER_DAY):
        _is(client.post(URL, json=_body(), headers=h), 503, "unavailable")
    _is(client.post(URL, json=_body(), headers=h), 429, "daily_limit")
    assert len(tries) == routes.MAX_CREATES_PER_DAY


async def test_closed_escrows_do_not_count(db):
    h = await _login(db, "brand", BRAND)
    for status in ("funded", "released", "refunded", "closed"):
        await _escrow(db, status)
    assert client.post(URL, json=_body(), headers=h).status_code == 201


async def test_create_needs_a_creator_that_can_receive(db):
    h = await _login(db, "brand", BRAND)
    db.chain.no_receive = {CREATOR}
    _is(client.post(URL, json=_body(), headers=h), 409, "creator_not_ready")
    db.chain.no_receive, db.chain.down = set(), True
    _is(client.post(URL, json=_body(), headers=h), 503, "unavailable")


async def test_horizon_answering_something_else_is_unavailable(db, monkeypatch):
    def html(*a):
        raise ValueError("Expecting value: line 1 column 1")
    monkeypatch.setattr(se, "can_receive", html)
    _is(client.post(URL, json=_body(), headers=await _login(db, "brand", BRAND)), 503, "unavailable")
    assert db.chain.created == []


async def test_campaign_must_belong_to_the_brand(db):
    h = await _login(db, "brand", BRAND)
    for i, owner in ((1, "privy_brand"), (2, "privy_other")):
        db.add(Campaign(id=i, creator_twitter_user_id=owner, name=f"c{i}", description="d", reward_token="USDC",
                        reward_per_participant=1, max_participants=1, reward_pool=1))
    await db.commit()
    _is(client.post(URL, json=_body(campaign_id=2), headers=h), 422, "invalid_input")
    assert db.chain.created == []
    assert client.post(URL, json=_body(campaign_id=1), headers=h).status_code == 201


async def test_rate_limit_per_user(db, monkeypatch):
    assert DEFAULT_LIMIT == 30
    monkeypatch.setattr(routes, "MAX_REQUESTS_PER_MINUTE", 2)
    h, other = await _login(db, "brand", BRAND), await _login(db, "creator", CREATOR)
    assert [client.get(URL, headers=h).status_code for _ in range(3)] == [200, 200, 429]
    assert client.get(URL, headers=other).status_code == 200


async def test_daily_cap_for_all_brands(db, monkeypatch):
    monkeypatch.setattr(routes, "settings", dataclasses.replace(routes.settings, stellar_escrow_max_per_day=2))
    codes = []
    for name in ("one", "two", "three"):
        h = await _login(db, name, Keypair.random().public_key)
        codes.append(client.post("/v1/stellar/escrows", json=_body(), headers=h).status_code)
    assert codes == [201, 201, 429] and len(db.chain.created) == 2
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
    assert _is(r, 409, "rejected")["result_codes"] == {"transaction": "tx_bad_auth"}
    assert (await db.execute(select(StellarEscrow))).scalars().first() is None


async def test_create_with_a_lost_answer_is_not_a_rejection(db, monkeypatch):
    h = await _login(db, "brand", BRAND)

    def boom(*a, **k):
        raise HorizonDown("timeout")
    monkeypatch.setattr(se, "create_escrow", boom)
    _is(client.post(URL, json=_body(), headers=h), 503, "unavailable")


# ── read ─────────────────────────────────────────────────────────────────────

async def test_escrow_is_public_and_list_shows_both_parties(db):
    row, newer = await _escrow(db), await _escrow(db, "funded")
    r = client.get(f"{URL}/{row.escrow_account}")
    assert r.status_code == 200 and r.json()["refund_xdr"] == row.refund_xdr
    _is(client.get(f"{URL}/{OUTSIDER}"), 404, "not_found")
    both = [newer.escrow_account, row.escrow_account]  # newest first
    for name, wallet in (("creator", CREATOR), ("brand", BRAND)):
        h = await _login(db, name, wallet)
        assert [e["escrow_account"] for e in client.get(URL, headers=h).json()] == both
        assert [e.escrow_account for e in await routes.list_for_wallet(db, wallet)] == both
    for name, wallet in (("outsider", OUTSIDER), ("nowallet", None)):
        assert client.get(URL, headers=await _login(db, name, wallet)).json() == []


async def test_session_is_required(db):
    row = await _escrow(db)
    assert client.get(URL).status_code == 401
    for path in ("tx", "submit"):
        assert _post(row, path, {}, action="fund", signed_xdr="x").status_code == 401


# ── fund ─────────────────────────────────────────────────────────────────────

async def test_fund_flow(db):
    row = await _escrow(db)
    h = await _login(db, "brand", BRAND)
    seen = []
    db.chain.on_submit = lambda: seen.append((row.status, row.fund_tx_hash, row.pending_until is not None))
    r = _do(row, "fund", h, BRAND_KEY)
    assert r.status_code == 200, r.text
    v, [sent] = r.json(), db.chain.submitted
    assert (v["status"], v["fund_tx_hash"], row.pending_until) == ("funded", sent.hash_hex(), None)
    assert seen == [("created", db.chain.inner[0].hash_hex(), True)]  # stored before sending
    tx = db.chain.inner[0].transaction
    assert 0 < tx.preconditions.time_bounds.max_time - time.time() <= 300
    assert _signers(db.chain.inner[0]) == ["brand"]


async def test_fund_refused_when_verification_fails(db):
    row = await _escrow(db)
    db.chain.problems = ["master key weight is not 0"]
    h = await _login(db, "brand", BRAND)
    assert _is(_post(row, "tx", h, action="fund"), 409, "verification_failed")["problems"] == db.chain.problems


def _fund(eid, *, seq=8, amount="100", dest=None, source=BRAND, asset=USD, low=0, high=299, fee=100,
          memo=None, extra=False, pre=None):
    b = TransactionBuilder(Account(source, seq - 1), se.TESTNET, fee)
    b.append_payment_op(dest or eid, asset, amount)
    if extra:
        b.append_bump_sequence_op(0)
    if high is not None:
        b.add_time_bounds(low, high and int(time.time()) + high)
    if memo:
        b.add_text_memo(memo)
    if pre:
        pre(b)
    return b.build()


async def test_the_fund_helper_builds_an_accepted_tx(db):
    """Otherwise the refusals below would prove nothing."""
    row = await _escrow(db)
    h = await _login(db, "brand", BRAND)
    xdr = _sign(_fund(row.escrow_account).to_xdr(), BRAND_KEY)
    assert _post(row, "submit", h, action="fund", signed_xdr=xdr).status_code == 200


@pytest.mark.parametrize("name,over", [
    ("never expires", {"high": 0}), ("no time bounds", {"high": None}), ("expires too late", {"high": 330}),
    ("has a start", {"low": 5}), ("memo", {"memo": "hi"}), ("other fee", {"fee": 101}),
    ("other amount", {"amount": "99"}), ("pays someone else", {"dest": OUTSIDER}),
    ("other asset", {"asset": Asset("USDC", BRAND)}), ("extra op", {"extra": True}), ("other source", {"source": OUTSIDER}),
    ("ledger bounds", {"pre": lambda b: b.set_ledger_bounds(0, 9)}),
    ("min sequence", {"pre": lambda b: b.set_min_sequence_number(1)}),
    ("extra signer", {"pre": lambda b: b.add_extra_signer(
        routes.se.Signer.ed25519_public_key(OUTSIDER, 1).signer_key)}),
])
async def test_only_the_exact_fund_tx_is_accepted(db, name, over):
    row = await _escrow(db)
    h = await _login(db, "brand", BRAND)
    xdr = _sign(_fund(row.escrow_account, **over).to_xdr(), BRAND_KEY)
    _is(_post(row, "submit", h, action="fund", signed_xdr=xdr), 400, "invalid_transaction")
    assert db.chain.submitted == [] and row.pending_until is None


async def test_fund_sequence_changed_after_signing(db):
    row = await _escrow(db)
    h = await _login(db, "brand", BRAND)
    signed = TransactionEnvelope.from_xdr(_sign(_fund(row.escrow_account).to_xdr(), BRAND_KEY), se.TESTNET)
    signed.transaction.sequence += 1
    _is(_post(row, "submit", h, action="fund", signed_xdr=signed.to_xdr()), 400, "invalid_transaction")


# ── signatures, for every action ─────────────────────────────────────────────

def _forged(tx, key):
    """Right hint, wrong signature."""
    tx.sign(OUTSIDER_KEY)
    tx.signatures[0].signature_hint = key.signature_hint()


BAD_SIGNATURES = {
    "unsigned": lambda tx, own, other, key: None,
    "forged": lambda tx, own, other, key: _forged(tx, key),
    "outsider": lambda tx, own, other, key: tx.sign(OUTSIDER_KEY),
    "the other party": lambda tx, own, other, key: tx.sign(CREATOR_KEY if key is BRAND_KEY else BRAND_KEY),
    "sponsor": lambda tx, own, other, key: tx.sign(SPONSOR),
    "another escrow": lambda tx, own, other, key: (other.sign(key), tx.signatures.extend(other.signatures)),
}


@pytest.mark.parametrize("name", BAD_SIGNATURES)
@pytest.mark.parametrize("action,key", [("fund", BRAND_KEY), ("approve", BRAND_KEY), ("release", CREATOR_KEY)])
async def test_a_valid_signature_of_the_caller_is_required(db, action, key, name):
    status = "created" if action == "fund" else "funded"
    row, other = [await _escrow(db, status, approved=action == "release") for _ in range(2)]
    h = await _login(db, "caller", key.public_key)
    tx, other_tx = (TransactionEnvelope.from_xdr(_post(r, "tx", h, action=action).json()["unsigned_xdr"], se.TESTNET)
                    for r in (row, other))
    BAD_SIGNATURES[name](tx, row, other_tx, key)
    _is(_post(row, "submit", h, action=action, signed_xdr=tx.to_xdr()), 400, "invalid_transaction")
    assert db.chain.submitted == [] and (row.status, row.pending_until) == (status, None)
    assert (row.brand_signature is None) == (action != "release")


async def test_extra_signatures_are_never_forwarded(db):
    row = await _escrow(db)
    hb, hc = await _login(db, "brand", BRAND), await _login(db, "creator", CREATOR)
    assert _do(row, "fund", hb, OUTSIDER_KEY, BRAND_KEY, SPONSOR).status_code == 200
    assert _do(row, "approve", hb, CREATOR_KEY, BRAND_KEY).status_code == 200
    assert _do(row, "release", hc, OUTSIDER_KEY, CREATOR_KEY, BRAND_KEY).status_code == 200
    assert [_signers(tx) for tx in db.chain.inner] == [["brand"], ["brand", "creator"]]


# ── approve / release ────────────────────────────────────────────────────────

async def test_approve_then_release(db):
    row = await _escrow(db, "funded")
    hb, hc = await _login(db, "brand", BRAND), await _login(db, "creator", CREATOR)
    _is(_post(row, "tx", hc, action="release"), 409, "not_approved")
    approve_xdr = _post(row, "tx", hb, action="approve").json()["unsigned_xdr"]
    r = _do(row, "approve", hb, BRAND_KEY)
    assert (r.status_code, r.json()["approved"], r.json()["status"]) == (200, True, "funded")
    assert db.chain.submitted == []  # only stored
    assert row.brand_signature not in client.get(f"{URL}/{row.escrow_account}").text
    db.chain.sequence = 99  # the release does not depend on when it is asked for
    assert _post(row, "tx", hc, action="release").json()["unsigned_xdr"] == approve_xdr
    seen = []
    db.chain.on_submit = lambda: seen.append((row.status, row.close_tx_hash))
    r = _do(row, "release", hc, CREATOR_KEY)
    sent = db.chain.submitted[0].hash_hex()
    assert (r.status_code, r.json()["status"], r.json()["close_tx_hash"]) == (200, "released", sent)
    assert seen == [("funded", db.chain.inner[0].hash_hex())] and _signers(db.chain.inner[0]) == ["brand", "creator"]


async def test_release_without_approval(db):
    row = await _escrow(db, "funded")
    h = await _login(db, "creator", CREATOR)
    xdr = _sign(routes._release_tx(row).to_xdr(), CREATOR_KEY)
    _is(_post(row, "submit", h, action="release", signed_xdr=xdr), 409, "not_approved")
    # not even with both signatures in the creator's envelope: the approval is an act of the brand here
    both = _sign(xdr, BRAND_KEY)
    _is(_post(row, "submit", h, action="release", signed_xdr=both), 409, "not_approved")
    assert db.chain.submitted == []


async def test_approve_is_idempotent(db):
    row = await _escrow(db, "funded")
    h = await _login(db, "brand", BRAND)
    first = _do(row, "approve", h, BRAND_KEY).json()
    signature = row.brand_signature
    assert signature and _do(row, "approve", h, BRAND_KEY).json() == first
    assert row.brand_signature == signature


@pytest.mark.parametrize("action,key,approved", [("approve", BRAND_KEY, False), ("approve", BRAND_KEY, True),
                                                 ("release", CREATOR_KEY, True)])
async def test_nothing_is_signed_after_the_deadline(db, action, key, approved):
    row = await _escrow(db, "funded", deadline_in=0, approved=approved)
    h = await _login(db, "caller", key.public_key)
    _is(_post(row, "tx", h, action=action), 409, "deadline_passed")
    xdr = _sign(routes._release_tx(row).to_xdr(), key)
    _is(_post(row, "submit", h, action=action, signed_xdr=xdr), 409, "deadline_passed")
    assert db.chain.submitted == [] and (row.brand_signature is not None) is approved


async def test_only_the_right_party_gets_each_transaction(db):
    created, funded = await _escrow(db), await _escrow(db, "funded", approved=True)
    for name, wallet in (("outsider", OUTSIDER), ("nowallet", None)):
        h = await _login(db, name, wallet)
        for row, action in ((created, "fund"), (funded, "approve"), (funded, "release")):
            _is(_post(row, "tx", h, action=action), 404, "not_found")
            _is(_post(row, "submit", h, action=action, signed_xdr="x"), 404, "not_found")
    hb, hc = await _login(db, "brand", BRAND), await _login(db, "creator", CREATOR)
    for row, action, h in ((created, "fund", hc), (funded, "approve", hc), (funded, "release", hb)):
        _is(_post(row, "tx", h, action=action), 404, "not_found")
    assert _post(created, "tx", hb, action="other").status_code == 422


async def test_state_machine(db):
    hb, hc = await _login(db, "brand", BRAND), await _login(db, "creator", CREATOR)
    allowed = {"created": "fund", "funded": "approve release"}
    for status in ("created", "funded", "released", "refunded", "expired", "closed"):
        row = await _escrow(db, status, approved=True)
        for action, h in (("fund", hb), ("approve", hb), ("release", hc)):
            r = _post(row, "tx", h, action=action)
            if action in allowed.get(status, ""):
                assert r.status_code == 200, (status, action, r.text)
            else:
                _is(r, 409, "wrong_status")


def _tx(source, ops, seq=SEQ + 1, low=0, high=None, memo=None, fee=100):
    b = TransactionBuilder(Account(source, seq - 1), se.TESTNET, fee).add_time_bounds(low, high)
    for op in ops:
        b.append_operation(op)
    if memo:
        b.add_text_memo(memo)
    return b.build()


def GOOD_OPS(_):
    return se.close_ops(CREATOR, USD, "100")


@pytest.mark.parametrize("name,source,ops,over", [
    ("exact", "escrow", GOOD_OPS, {}),
    ("pays someone else", "escrow", lambda e: se.close_ops(OUTSIDER, USD, "100"), {}),
    ("merges elsewhere", "escrow", lambda e: [*se.close_ops(CREATOR, USD, "100")[:2], AccountMerge(OUTSIDER)], {}),
    ("smaller amount", "escrow", lambda e: se.close_ops(CREATOR, USD, "99"), {}),
    ("other asset", "escrow", lambda e: se.close_ops(CREATOR, Asset("USDC", BRAND), "100"), {}),
    ("extra op", "escrow", lambda e: GOOD_OPS(e) + se.fund_ops(OUTSIDER, USD, "1"), {}),
    ("other source", "outsider", GOOD_OPS, {}),
    ("fund tx", "brand", lambda e: se.fund_ops(e, USD, "100"), {}),
    ("other sequence", "escrow", GOOD_OPS, {"seq": SEQ + 2}),
    ("never expires", "escrow", GOOD_OPS, {"high": 0}),
    ("expires after the deadline", "escrow", GOOD_OPS, {"late": 1}),
    ("has a start", "escrow", GOOD_OPS, {"low": 5}),
    ("memo", "escrow", GOOD_OPS, {"memo": "hi"}),
    ("other fee", "escrow", GOOD_OPS, {"fee": 200}),
])
@pytest.mark.parametrize("action,key", [("approve", BRAND_KEY), ("release", CREATOR_KEY)])
async def test_only_the_exact_release_tx_is_accepted(db, action, key, name, source, ops, over):
    row = await _escrow(db, "funded", approved=action == "release")
    src = {"escrow": row.escrow_account, "outsider": OUTSIDER, "brand": BRAND}[source]
    over = dict(over)
    over.setdefault("high", routes._deadline(row) + over.pop("late", 0))
    h = await _login(db, "caller", key.public_key)
    xdr = _sign(_tx(src, ops(row.escrow_account), **over).to_xdr(), key)
    r = _post(row, "submit", h, action=action, signed_xdr=xdr)
    if name == "exact":  # otherwise the refusals would prove nothing
        assert r.status_code == 200, r.text
        return
    _is(r, 400, "invalid_transaction")
    assert db.chain.submitted == [] and (row.brand_signature is None) == (action == "approve")


@pytest.mark.parametrize("xdr,status", [("not-xdr", 400), ("", 400), ("A" * 9000, 422)])
async def test_garbage_xdr_rejected(db, xdr, status):
    created, funded = await _escrow(db), await _escrow(db, "funded", approved=True)
    hb, hc = await _login(db, "brand", BRAND), await _login(db, "creator", CREATOR)
    for row, action, h in ((created, "fund", hb), (funded, "approve", hb), (funded, "release", hc)):
        assert _post(row, "submit", h, action=action, signed_xdr=xdr).status_code == status
    bumped = se.fee_bump(routes._release_tx(funded), SPONSOR, se.TESTNET).to_xdr()
    _is(_post(funded, "submit", hc, action="release", signed_xdr=bumped), 400, "invalid_transaction")


async def test_prepare_tx_for_the_assistant(db):
    """Same checks as the API, callable without a request."""
    row = await _escrow(db, "funded")
    got, xdr = await routes.prepare_tx(db, row.escrow_account, "approve", BRAND)
    assert got.escrow_account == row.escrow_account and xdr == routes._release_tx(row).to_xdr()
    for action, wallet, status in (("approve", OUTSIDER, 404), ("release", CREATOR, 409), ("drop", BRAND, 422)):
        with pytest.raises(HTTPException) as e:
            await routes.prepare_tx(db, row.escrow_account, action, wallet)
        assert e.value.status_code == status and e.value.detail["error"]


# ── nothing that would fail on-chain is submitted ────────────────────────────

@pytest.mark.parametrize("action,key,attr,who,code", [
    ("fund", BRAND_KEY, "no_spend", BRAND, "insufficient_usdc"),
    ("release", CREATOR_KEY, "no_receive", CREATOR, "creator_not_ready"),
    ("release", CREATOR_KEY, "no_spend", "escrow", "verification_failed"),  # frozen by the issuer
])
async def test_blocked_on_tx_and_on_submit(db, action, key, attr, who, code):
    row = await _escrow(db, "created" if action == "fund" else "funded", approved=True)
    status = row.status
    h = await _login(db, "caller", key.public_key)
    signed = _sign(_post(row, "tx", h, action=action).json()["unsigned_xdr"], key)
    setattr(db.chain, attr, {row.escrow_account if who == "escrow" else who})  # state changes after the device got the tx
    _is(_post(row, "tx", h, action=action), 409, code)
    _is(_post(row, "submit", h, action=action, signed_xdr=signed), 409, code)
    assert db.chain.submitted == [] and (row.status, row.pending_until) == (status, None)


async def test_approval_is_not_offered_while_the_creator_cannot_receive(db):
    row = await _escrow(db, "funded")
    db.chain.no_receive = {CREATOR}
    _is(_post(row, "tx", await _login(db, "brand", BRAND), action="approve"), 409, "creator_not_ready")


async def test_fund_submit_reverifies_the_escrow(db):
    row = await _escrow(db)
    h = await _login(db, "brand", BRAND)
    signed = _sign(_post(row, "tx", h, action="fund").json()["unsigned_xdr"], BRAND_KEY)
    db.chain.problems = ["escrow already holds funds"]
    _is(_post(row, "submit", h, action="fund", signed_xdr=signed), 409, "verification_failed")
    assert db.chain.submitted == []


# ── lost answers ─────────────────────────────────────────────────────────────

CASES = [("fund", "created", "funded", "fund_tx_hash", BRAND_KEY),
         ("release", "funded", "released", "close_tx_hash", CREATOR_KEY)]


async def _lose(db, action, status, key, error, lands):
    """Submit, lose the answer and the follow-up read. Returns (row, headers, signed xdr)."""
    row = await _escrow(db, status, approved=action == "release")
    h = await _login(db, "caller", key.public_key)
    signed = _sign(_post(row, "tx", h, action=action).json()["unsigned_xdr"], key)
    c = db.chain
    c.fail, c.lands, c.down_after_submit = error, lands, True
    _is(_post(row, "submit", h, action=action, signed_xdr=signed), 503, "pending")
    v = client.get(f"{URL}/{row.escrow_account}").json()
    assert (v["status"], v["fund_tx_hash"], v["close_tx_hash"]) == (status, None, None)  # nothing confirmed
    # still down: no conclusion is drawn from silence
    _is(_post(row, "submit", h, action=action, signed_xdr=signed), 503, "unavailable")
    assert await _job(db) == 0
    assert (row.status, row.pending_until is not None, len(c.submitted)) == (status, True, 1)
    c.fail, c.down, c.down_after_submit = None, False, False
    return row, h, signed


@pytest.mark.parametrize("error", LOST, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("settled_by", ["job", "submit", "tx"])
@pytest.mark.parametrize("action,before,after,column,key", CASES)
async def test_lost_answer_of_a_confirmed_tx(db, action, before, after, column, key, settled_by, error):
    row, h, signed = await _lose(db, action, before, key, error, lands=True)
    if settled_by == "job":
        assert await _job(db) == 0
    elif settled_by == "submit":
        r = _post(row, "submit", h, action=action, signed_xdr=signed)
        assert r.status_code == 200 and r.json()["status"] == after
    else:
        _is(_post(row, "tx", h, action=action), 409, "wrong_status")
    sent = db.chain.submitted[0].hash_hex()
    v = client.get(f"{URL}/{row.escrow_account}").json()
    assert (v["status"], v[column], row.pending_until, len(db.chain.submitted)) == (after, sent, None, 1)


@pytest.mark.parametrize("action,before,after,column,key", CASES)
async def test_lost_answer_found_at_once(db, action, before, after, column, key):
    row = await _escrow(db, before, approved=True)
    h = await _login(db, "caller", key.public_key)
    db.chain.fail, db.chain.lands = LOST[0], True
    r = _do(row, action, h, key)
    assert (r.status_code, r.json()["status"], r.json()[column]) == (200, after, db.chain.submitted[0].hash_hex())


@pytest.mark.parametrize("action,before,after,column,key", CASES)
async def test_lost_tx_that_never_landed_can_be_sent_again(db, action, before, after, column, key):
    row, h, signed = await _lose(db, action, before, key, LOST[0], lands=False)
    assert await _job(db) == 0
    assert (row.status, row.pending_until is not None) == (before, True)  # it may still land
    r = _post(row, "submit", h, action=action, signed_xdr=signed)
    assert (r.status_code, r.json()["status"]) == (200, after)


async def test_no_second_fund_tx_while_the_first_may_land(db):
    row, h, _ = await _lose(db, "fund", "created", BRAND_KEY, LOST[0], lands=False)
    _is(_post(row, "tx", h, action="fund"), 503, "pending")
    other = _sign(_fund(row.escrow_account, seq=9).to_xdr(), BRAND_KEY)
    first = row.fund_tx_hash
    _is(_post(row, "submit", h, action="fund", signed_xdr=other), 503, "pending")
    assert len(db.chain.submitted) == 1 and row.fund_tx_hash == first
    row.pending_until = datetime.now(timezone.utc) - timedelta(seconds=30)  # Horizon may be a bit behind
    await db.commit()
    _is(_post(row, "tx", h, action="fund"), 503, "pending")
    row.pending_until -= timedelta(seconds=40)
    await db.commit()
    assert _do(row, "fund", h, BRAND_KEY).json()["status"] == "funded"


async def test_pending_fund_that_failed_in_a_ledger(db):
    row, h, signed = await _lose(db, "fund", "created", BRAND_KEY, LOST[0], lands=False)
    db.chain.land(TransactionEnvelope.from_xdr(signed, se.TESTNET), row.fund_tx_hash, ok=False)
    await _job(db)
    assert (row.status, row.fund_tx_hash, row.pending_until) == ("created", None, None)


@pytest.mark.parametrize("action,before,after,column,key", CASES)
async def test_network_rejection_keeps_the_status(db, action, before, after, column, key):
    row = await _escrow(db, before, approved=True)
    h = await _login(db, "caller", key.public_key)
    db.chain.fail = _rejected("tx_insufficient_fee")
    assert _is(_do(row, action, h, key), 409, "rejected")["result_codes"] == {"transaction": "tx_insufficient_fee"}
    assert (row.status, getattr(row, column), row.pending_until) == (before, None, None)
    # rejected because an earlier try is already in a ledger
    db.chain.lands = True
    r = _do(row, action, h, key)
    assert (r.status_code, r.json()["status"]) == (200, after)


@pytest.mark.parametrize("codes", [{"transaction": "tx_bad_seq"}, {"transaction": "tx_no_source_account"},
                                   {"transaction": "tx_fee_bump_inner_failed", "inner_transaction": "tx_bad_seq"}])
@pytest.mark.parametrize("action,before,after,column,key", CASES)
async def test_used_sequence_may_be_a_success_we_cannot_see_yet(db, action, before, after, column, key, codes):
    """Someone else sent the signed transaction with their own fee-bump, and this Horizon is behind."""
    row = await _escrow(db, before, approved=True)
    h = await _login(db, "caller", key.public_key)
    db.chain.fail = _rejected()
    db.chain.fail.extras = {"result_codes": codes}
    _is(_do(row, action, h, key), 503, "pending")
    assert row.status == before and row.pending_until is not None
    db.chain.land(db.chain.inner[0], "5" * 64)
    await _job(db)
    assert (row.status, getattr(row, column), len(db.chain.submitted)) == (after, "5" * 64, 1)


async def test_funded_outside_the_api_is_noticed(db):
    row = await _escrow(db)
    db.chain.balances[row.escrow_account] = "100.0000000"
    r = _post(row, "tx", await _login(db, "brand", BRAND), action="approve")
    assert r.status_code == 200 and (row.status, row.fund_tx_hash) == ("funded", None)


async def test_horizon_down_is_unavailable_and_changes_nothing(db):
    hb, hc = await _login(db, "brand", BRAND), await _login(db, "creator", CREATOR)
    due = [await _escrow(db, s, deadline_in=-10) for s in ("created", "funded")]
    created, funded = await _escrow(db), await _escrow(db, "funded", approved=True)
    db.chain.down = True
    for row, action, h in ((created, "fund", hb), (funded, "approve", hb), (funded, "release", hc)):
        _is(_post(row, "tx", h, action=action), 503, "unavailable")
    assert await _job(db) == 0 and db.chain.submitted == []
    for row, status in zip(due + [created, funded], ("created", "funded", "created", "funded")):
        await db.refresh(row)
        assert row.status == status


async def test_account_read_error_is_never_account_gone(db, monkeypatch):
    """Only that read fails; everything else answers, so a wrong guess would be written down."""
    row = await _escrow(db, "funded", deadline_in=-10)

    def down(*a):
        raise BadResponseError(_Response(500))
    monkeypatch.setattr(se, "get_account", down)
    assert await _job(db) == 0
    assert row.status == "funded" and db.chain.submitted == []


@pytest.mark.parametrize("action,before,after,column,key", CASES)
async def test_not_in_a_ledger_yet_is_pending_not_rejected(db, action, before, after, column, key):
    row = await _escrow(db, before, approved=True)
    h = await _login(db, "caller", key.public_key)
    db.chain.fail = LOST[0]  # Horizon answers the lookup: it does not know the transaction (yet)
    _is(_do(row, action, h, key), 503, "pending")
    assert (row.status, getattr(row, column), row.pending_until is not None) == (
        before, db.chain.inner[0].hash_hex(), True)
    db.chain.land(db.chain.inner[0], db.chain.submitted[0].hash_hex())
    await _job(db)
    assert row.status == after


async def test_new_escrow_not_seen_by_horizon_yet_stays_created(db):
    row = await _escrow(db)
    db.chain.balances.clear()
    _is(_post(row, "tx", await _login(db, "brand", BRAND), action="fund"), 503, "unavailable")
    assert row.status == "created"


async def test_no_secret_in_logs(db, caplog):
    caplog.set_level(logging.DEBUG)
    row, _, signed = await _lose(db, "fund", "created", BRAND_KEY, LOST[0], lands=False)
    for text in (SPONSOR.secret, BRAND_KEY.secret, signed):
        assert text not in caplog.text


# ── refund job ───────────────────────────────────────────────────────────────

async def test_refund_job_only_funded_and_past_deadline(db):
    due = await _escrow(db, "funded", deadline_in=-10)
    not_due = await _escrow(db, "funded", deadline_in=3600)
    unfunded = await _escrow(db, "created", deadline_in=-700)  # refund would fail and burn its sequence
    waiting = await _escrow(db, "created")
    released = await _escrow(db, "released", deadline_in=-10)
    assert await _job(db) == 1
    [sent] = db.chain.submitted
    assert db.chain.inner[0].hash_hex() == due.refund_hash and db.chain.inner[0].signatures == []
    for row, status in ((due, "refunded"), (not_due, "funded"), (unfunded, "expired"), (waiting, "created"),
                        (released, "released")):
        await db.refresh(row)
        assert row.status == status
    assert due.close_tx_hash == sent.hash_hex()


async def test_funded_but_marked_created_is_refunded(db):
    row = await _escrow(db, "created", deadline_in=-10)
    db.chain.balances[row.escrow_account] = "100.0000000"
    assert await _job(db) == 1
    assert row.status == "refunded"


async def test_expired_waits_for_a_horizon_that_is_behind(db):
    """"expired" is final and stops the refund."""
    row = await _escrow(db, "created", deadline_in=-10)
    assert await _job(db) == 0 and row.status == "created"
    db.chain.balances[row.escrow_account] = "100.0000000"  # now it sees the deposit
    assert await _job(db) == 1 and row.status == "refunded"


async def test_dust_is_not_funding(db):
    row = await _escrow(db, "created", deadline_in=-700)
    db.chain.balances[row.escrow_account] = "99.9999999"
    assert await _job(db) == 0
    assert row.status == "expired" and db.chain.submitted == []


@pytest.mark.parametrize("before", ["created", "funded"])
@pytest.mark.parametrize("closed_by,after", [("release", "released"), ("refund", "refunded"), (None, None)])
async def test_closed_account_says_which_tx_closed_it(db, before, closed_by, after):
    row = await _escrow(db, before, deadline_in=-10)
    if closed_by:
        inner = (routes._release_tx(row) if closed_by == "release"
                 else TransactionEnvelope.from_xdr(row.refund_xdr, se.TESTNET))
        db.chain.land(inner, "7" * 64)
    db.chain.balances.pop(row.escrow_account, None)
    db.chain.merged = {row.escrow_account}
    assert await _job(db) == 0
    after = after or "closed"
    v = client.get(f"{URL}/{row.escrow_account}").json()
    assert (v["status"], v["close_tx_hash"]) == (after, "7" * 64 if closed_by else None)


@pytest.mark.parametrize("before,deadline_in", [("funded", -10), ("funded", 7200), ("created", -700)])
async def test_a_wrong_not_found_is_never_final(db, before, deadline_in):
    """A proxy or a Horizon being rebuilt answers 404 for everything. The refund must still happen later."""
    row = await _escrow(db, before, deadline_in=deadline_in)
    held = db.chain.balances.pop(row.escrow_account)
    _is(_post(row, "tx", await _login(db, "brand", BRAND), action="approve"), 503, "unavailable")
    assert await _job(db) == 0 and row.status == before
    db.chain.balances[row.escrow_account] = held
    if before == "funded" and deadline_in < 0:
        assert await _job(db) == 1 and row.status == "refunded"


async def test_refund_waits_while_the_issuer_freezes_the_escrow(db):
    """It would fail in a ledger and never work again."""
    row = await _escrow(db, "funded", deadline_in=-10)
    db.chain.no_spend = {row.escrow_account}
    assert await _job(db) == 0 and db.chain.submitted == []
    db.chain.no_spend = set()
    assert await _job(db) == 1


async def test_refunds_that_cannot_happen_are_retried_less_and_less(db, monkeypatch):
    monkeypatch.setattr(routes, "MAX_RETRY_S", 3600)
    db.chain.no_receive = {BRAND}
    recent, old = await _escrow(db, "funded", deadline_in=-50), await _escrow(db, "funded", deadline_in=-90000)
    await _job(db)
    now = time.time()
    assert 40 < routes._retry_at[recent.escrow_account] - now < 60
    assert 3500 < routes._retry_at[old.escrow_account] - now <= 3600
    db.chain.no_receive = set()
    assert await _job(db) == 0  # too soon for both
    routes._retry_at[recent.escrow_account] = now - 1
    assert await _job(db) == 1 and recent.status == "refunded" and recent.escrow_account not in routes._retry_at


async def test_the_asset_is_the_one_of_the_escrow_not_of_the_settings(db, monkeypatch):
    row = await _escrow(db, "funded")
    monkeypatch.setattr(routes, "settings", dataclasses.replace(routes.settings, stellar_escrow_usdc_issuer=OUTSIDER))
    xdr = _post(row, "tx", await _login(db, "brand", BRAND), action="approve").json()["unsigned_xdr"]
    assert TransactionEnvelope.from_xdr(xdr, se.TESTNET).transaction.operations[0].asset == USD
    assert client.get(f"{URL}/{row.escrow_account}").json()["asset"] == f"USDC:{ISSUER}"


async def test_lost_answer_of_the_refund(db):
    row = await _escrow(db, "funded", deadline_in=-10)
    db.chain.fail, db.chain.lands, db.chain.down_after_submit = LOST[0], True, True
    assert await _job(db) == 0 and row.status == "funded"
    db.chain.fail, db.chain.down, db.chain.down_after_submit = None, False, False
    assert await _job(db) == 0
    assert (row.status, row.close_tx_hash) == ("refunded", db.chain.submitted[0].hash_hex())
    assert len(db.chain.submitted) == 1


async def test_refund_job_keeps_funded_on_transient_rejection(db):
    row = await _escrow(db, "funded", deadline_in=-10)
    db.chain.fail = _rejected("tx_too_early")
    await _job(db)
    assert row.status == "funded"  # retried next cycle
    db.chain.fail = None
    assert await _job(db) == 1


async def test_one_bad_row_does_not_stop_the_others(db):
    bad, good = [await _escrow(db, "funded", deadline_in=-10) for _ in range(2)]
    bad.refund_xdr = "garbage"
    await db.commit()
    assert await _job(db) == 1
    await db.refresh(good)
    assert good.status == "refunded"


async def test_refund_job_waits_for_the_brand_trustline(db):
    row = await _escrow(db, "funded", deadline_in=-10)
    db.chain.no_receive = {BRAND}
    assert await _job(db) == 0
    assert (row.status, db.chain.submitted) == ("funded", [])  # not submitted: it would burn the refund
    db.chain.no_receive = set()
    assert await _job(db) == 1


def test_malformed_sponsor_secret_never_reaches_the_error_text(monkeypatch):
    """The refund loop logs whatever `_ctx` raises."""
    bad = SPONSOR.secret[:-1] + ("A" if SPONSOR.secret[-1] != "A" else "B")
    monkeypatch.setattr(routes, "settings", dataclasses.replace(
        routes.settings, stellar_escrow_enabled=True, stellar_escrow_sponsor_secret=bad, stellar_network="testnet"))
    with pytest.raises(ValueError) as e:
        routes._ctx()
    assert bad not in str(e.value) and "STELLAR_ESCROW_SPONSOR_SECRET" in str(e.value)
    assert e.value.__suppress_context__


async def test_same_deposit_sent_twice_at_once_is_done_for_both(db, monkeypatch):
    """The slower request finds the row already funded when it is about to send: that is a success."""
    h = await _login(db, "brand", BRAND)
    row = await _escrow(db)
    preflight = routes._preflight

    async def other_request_wins(*a):
        await preflight(*a)
        await db.execute(routes.update(StellarEscrow).values(status="funded", fund_tx_hash="c" * 64)
                         .execution_options(synchronize_session=False))

    r = _post(row, "tx", h, action="fund")
    monkeypatch.setattr(routes, "_preflight", other_request_wins)
    r = _post(row, "submit", h, action="fund", signed_xdr=_sign(r.json()["unsigned_xdr"], BRAND_KEY))
    assert (r.status_code, r.json()["status"]) == (200, "funded"), r.text
    assert db.chain.submitted == []
