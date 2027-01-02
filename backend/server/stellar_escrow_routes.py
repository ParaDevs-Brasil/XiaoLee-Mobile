"""
stellar_escrow_routes.py — API of the native Stellar milestone escrow (Instawards D1).

    POST /v1/stellar/escrows                    brand creates an escrow (Annex A steps 1-2)
    GET  /v1/stellar/escrows                    escrows where I am the brand or the creator
    GET  /v1/stellar/escrows/{account}          public: rules, refund tx, status (anyone can verify)
    POST /v1/stellar/escrows/{account}/tx       unsigned tx: fund, approve (brand) or release (creator)
    POST /v1/stellar/escrows/{account}/submit   the same tx, signed

Two people on two phones: the brand approves (its signature is stored, nothing is sent), then the creator
releases (both signatures go to the network). Both sign the same deterministic tx (se.build_release_tx).

run_forever (lifespan task) submits the pre-authorized refund of funded escrows after the deadline and
settles the rows whose status may be behind the chain.

Rules: Xiaolee fee-bumps only the exact fund/release tx of an escrow it created, carrying only the valid
signatures of its parties, and only after checking on-chain that it can succeed (_preflight): a failed tx
would burn the escrow sequence and kill the refund. The network, not this API, decides who can move funds.
The chain is the source of truth: the hash is stored before sending, so a lost answer is settled later
(_reconcile), and Horizon not answering is never read as a result. Off unless STELLAR_ESCROW_ENABLED=true,
and Testnet only (SOW).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal, Optional

import anyio
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from stellar_sdk import Asset, Keypair, Server, StrKey, TransactionEnvelope
from stellar_sdk.client.requests_client import RequestsClient
from stellar_sdk.exceptions import BadRequestError, BaseRequestError

import database.database as _dbmod
from database.database import get_db_session
from database.models import Campaign, StellarEscrow, User
from server.campaigns_routes import _resolve_user
from server.integrations import stellar_escrow as se
from server.rate_limiter import get_rate_limiter
from server.settings import settings

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/stellar/escrows", tags=["stellar-escrow"])

HORIZON = "https://horizon-testnet.stellar.org"
EXPLORER = "https://stellar.expert/explorer/testnet"
MIN_DEADLINE_S = 3600          # gives the brand time to fund before the refund window opens
MAX_DEADLINE_S = 180 * 86400
MAX_AMOUNT = Decimal("1000000")  # Testnet sanity cap
MAX_REQUESTS_PER_MINUTE = 30     # per user
MAX_CREATES_PER_DAY = 10         # per user, failed ones included: each may lock our reserves
EXPIRE_MARGIN = timedelta(minutes=10)   # "expired" is final: a Horizon that is behind must not cause it
MAX_RETRY_S = 3600               # a refund that cannot happen yet is retried less and less
LANDING_MARGIN = timedelta(seconds=60)  # our clock and Horizon may be behind the ledger

Action = Literal["fund", "approve", "release"]
PARTY = {"fund": "brand_account", "approve": "brand_account", "release": "creator_account"}
NEEDS = {"fund": "created", "approve": "funded", "release": "funded"}
DONE = {"fund": "funded", "release": "released", "refund": "refunded"}

# One create at a time: makes the caps hold, and two setups at once would reuse the sponsor's sequence.
# ponytail: in-memory, right for the single uvicorn worker (railway.toml); a DB lock if there are more.
_create_lock = asyncio.Lock()
# Horizon calls have their own threads: if it hangs, the rest of the API keeps working.
_threads = anyio.CapacityLimiter(20)
_retry_at: dict[str, float] = {}  # escrow -> when the job looks at it again


def _ctx() -> tuple[Server, Keypair, Asset]:
    if not (settings.stellar_escrow_enabled and settings.stellar_escrow_sponsor_secret
            and settings.stellar_network == "testnet"):
        raise HTTPException(404, "Not Found")
    try:
        sponsor = Keypair.from_secret(settings.stellar_escrow_sponsor_secret)
    except ValueError:  # the SDK puts the malformed secret in the error text, and callers log it
        raise ValueError("STELLAR_ESCROW_SPONSOR_SECRET is invalid") from None
    # No retries here: they would hold a thread for minutes, and a lost answer is settled by the hash.
    client = RequestsClient(num_retries=0, request_timeout=8)
    return (Server(settings.stellar_horizon_url or HORIZON, client), sponsor,
            Asset("USDC", settings.stellar_escrow_usdc_issuer))


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Errors ──────────────────────────────────────────────────────────────────────────────────

def _err(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status, {"error": code, "message": message, **extra})


def _not_found() -> HTTPException:  # the same for non-parties: do not confirm that it exists
    return _err(404, "not_found", "escrow not found")


def _unavailable(e: Exception) -> HTTPException:
    log.warning("stellar escrow: Horizon unavailable (%s)", type(e).__name__)
    return _err(503, "unavailable", "the Stellar network is not answering, try again")


def _pending() -> HTTPException:
    return _err(503, "pending", "the transaction was sent but is not confirmed yet, check again in a minute")


def _codes(e: Exception) -> Optional[dict]:
    """The network's own verdict. None means the result is unknown (timeout, rate limit, proxy error)."""
    return (e.extras or {}).get("result_codes") if isinstance(e, BadRequestError) else None


def _chain_error(e: BadRequestError) -> HTTPException:
    return _rejected(_codes(e))


def _rejected(codes: Optional[dict]) -> HTTPException:
    return _err(409, "rejected", "the Stellar network rejected the transaction", result_codes=codes)


async def in_thread(fn, *args):
    return await anyio.to_thread.run_sync(fn, *args, limiter=_threads)


async def _horizon(fn, *args):
    """Read from Horizon. Any error (down, rate limited, not JSON) = 503, never a guess."""
    try:
        return await in_thread(fn, *args)
    except (BaseRequestError, ValueError) as e:
        raise _unavailable(e)


# ── Access ──────────────────────────────────────────────────────────────────────────────────

async def _gate() -> tuple[Server, Keypair, Asset]:
    try:
        return _ctx()
    except ValueError:
        log.error("stellar escrow: STELLAR_ESCROW_SPONSOR_SECRET is invalid")
        raise _err(503, "unavailable", "reserved payments are not available right now") from None


# Runs before the body is validated, so with the flag off (or no session) nothing else is revealed.
async def _user(_: tuple = Depends(_gate), authorization: Optional[str] = Header(default=None),
                db: AsyncSession = Depends(get_db_session)) -> User:
    user = await _resolve_user(db, authorization, strict=True)
    await db.commit()  # stable user id, and no open DB transaction while we wait for Horizon
    # Horizon limits requests by our IP: one user must not spend everybody's share.
    await (await get_rate_limiter()).check(f"stellar-escrow:{user.id}", limit=MAX_REQUESTS_PER_MINUTE)
    return user


class CreateEscrow(BaseModel):
    creator_account: str = Field(max_length=56)
    amount: str = Field(max_length=32)
    deadline: int                  # unix seconds; refund opens after it
    campaign_id: Optional[int] = Field(default=None, ge=1, le=2**31 - 1)


class EscrowView(BaseModel):
    escrow_account: str
    brand_account: str
    creator_account: str
    asset: str
    amount: str
    deadline: datetime
    status: str
    approved: bool                 # the brand already signed the release
    refund_xdr: str
    refund_hash: str
    setup_tx_hashes: list[str]
    fund_tx_hash: Optional[str]
    close_tx_hash: Optional[str]
    explorer_url: str


class TxRequest(BaseModel):
    action: Action


class SubmitRequest(TxRequest):
    signed_xdr: str = Field(max_length=8192)


def _view(e: StellarEscrow) -> EscrowView:
    asset = se.refund_asset(e.refund_xdr)
    funded = e.status not in ("created", "expired")  # a hash is shown only once the status confirms it
    return EscrowView(
        escrow_account=e.escrow_account, brand_account=e.brand_account, creator_account=e.creator_account,
        asset=f"{asset.code}:{asset.issuer}", amount=e.amount, deadline=_utc(e.deadline),
        status=e.status, approved=e.brand_signature is not None, refund_xdr=e.refund_xdr, refund_hash=e.refund_hash,
        setup_tx_hashes=e.setup_tx_hashes.split(","), fund_tx_hash=e.fund_tx_hash if funded else None,
        close_tx_hash=e.close_tx_hash if e.status in ("released", "refunded") else None,
        explorer_url=f"{EXPLORER}/account/{e.escrow_account}",
    )


def _amount(raw: str) -> str:
    try:
        d = Decimal(raw)
        ok = 0 < d <= MAX_AMOUNT and d == d.quantize(Decimal("0.0000001"))
    except InvalidOperation:  # not a number, NaN
        ok = False
    if not ok:
        raise _err(422, "invalid_input",
                   f"amount must be a number > 0, at most {MAX_AMOUNT} and with up to 7 decimals")
    return format(d.normalize(), "f")


async def _get(db: AsyncSession, account: str) -> StellarEscrow:
    row = (await db.execute(select(StellarEscrow).where(StellarEscrow.escrow_account == account)
                            .execution_options(populate_existing=True))).scalars().first()
    await db.commit()  # do not hold a DB connection while waiting for Horizon
    if row is None:
        raise _not_found()
    return row


async def _get_as_party(db: AsyncSession, account: str, action: str, wallet: Optional[str]) -> StellarEscrow:
    if action not in PARTY:
        raise _err(422, "invalid_input", "action must be fund, approve or release")
    row = await _get(db, account)
    if not wallet or wallet != getattr(row, PARTY[action]):
        raise _not_found()
    return row


def _deadline(row: StellarEscrow) -> int:
    return int(_utc(row.deadline).timestamp())


def _release_tx(row: StellarEscrow) -> TransactionEnvelope:
    return se.build_release_tx(row.refund_xdr, row.escrow_account, row.creator_account,
                               se.refund_asset(row.refund_xdr), row.amount, _deadline(row))


async def _save(db: AsyncSession, row: StellarEscrow, *where, **values) -> bool:
    """Write only if the row still has the status we read: the API and the job run at the same time."""
    done = await db.execute(update(StellarEscrow).where(
        StellarEscrow.id == row.id, StellarEscrow.status == row.status, *where).values(**values)
        .execution_options(synchronize_session=False))
    await db.refresh(row)
    await db.commit()
    return done.rowcount == 1


# ── Chain state ─────────────────────────────────────────────────────────────────────────────

async def _reconcile(db: AsyncSession, server: Server, row: StellarEscrow) -> None:
    """Bring an open row in line with the chain: lost answers, transactions sent outside the API, an escrow
    never funded. Raises 503 when Horizon does not answer; the row then stays as it is."""
    if row.status not in ("created", "funded"):
        return
    acc = await _horizon(se.get_account, server, row.escrow_account)
    if acc is None:
        return await _reconcile_closed(db, server, row)
    if row.status == "created":
        if se.balance(acc, se.refund_asset(row.refund_xdr)) == Decimal(row.amount):
            await _save(db, row, status="funded", pending_until=None,
                        fund_tx_hash=await _confirmed(server, row.fund_tx_hash))
        elif _utc(row.deadline) + EXPIRE_MARGIN <= _now():  # a fund tx expires before the deadline
            await _save(db, row, status="expired", pending_until=None, fund_tx_hash=None)
    if row.pending_until is None:
        return
    column = "fund_tx_hash" if row.status == "created" else "close_tx_hash"
    sent = getattr(row, column)
    result = await _horizon(se.tx_result, server, sent)
    # Failed in a ledger, or unknown and too late to land. A success shows in the account next time.
    if (result and not result[0]) or (not result and _utc(row.pending_until) + LANDING_MARGIN < _now()):
        await _save(db, row, getattr(StellarEscrow, column) == sent, pending_until=None, **{column: None})


async def _confirmed(server: Server, tx_hash: Optional[str]) -> Optional[str]:
    """The hash to show, only if that transaction succeeded."""
    result = await _horizon(se.tx_result, server, tx_hash) if tx_hash else None
    return result[1] if result and result[0] else None


async def _reconcile_closed(db: AsyncSession, server: Server, row: StellarEscrow) -> None:
    """The account is gone: find out which transaction closed it."""
    fund = await _confirmed(server, row.fund_tx_hash)
    for status, inner in (("released", _release_tx(row).hash_hex()), ("refunded", row.refund_hash)):
        closed_by = await _confirmed(server, inner)
        if closed_by:
            await _save(db, row, status=status, close_tx_hash=closed_by, fund_tx_hash=fund, pending_until=None)
            return
    # "closed" is final and stops the refund, so "not found" is not enough.
    if not await _horizon(se.is_closed, server, row.escrow_account):
        raise _unavailable(LookupError("escrow account not found"))
    await _save(db, row, status="closed", close_tx_hash=None, fund_tx_hash=fund, pending_until=None)


def _require_open(row: StellarEscrow, action: str) -> None:
    if row.status != NEEDS[action]:
        raise _err(409, "wrong_status", f"escrow is {row.status}; {action} needs {NEEDS[action]}")
    if _utc(row.deadline) <= _now():
        raise _err(409, "deadline_passed", "the deadline of this escrow has passed")
    if action == "release" and row.brand_signature is None:
        raise _err(409, "not_approved", "the brand has not approved the release yet")


async def _preflight(server: Server, sponsor: Keypair, row: StellarEscrow, action: str) -> None:
    """409 if the tx would fail on-chain (or, for funding, if the escrow is not safe to fund)."""
    asset = se.refund_asset(row.refund_xdr)
    if action == "fund":
        problems = await _horizon(
            se.verify_escrow, server, row.escrow_account, row.refund_xdr, row.brand_account,
            row.creator_account, sponsor.public_key, asset, row.amount, _deadline(row))
        if problems:
            raise _err(409, "verification_failed", "escrow failed verification; do not fund", problems=problems)
        if not await _horizon(se.can_spend, server, row.brand_account, asset, row.amount):
            raise _err(409, "insufficient_usdc", "your Stellar wallet does not have enough USDC")
        return
    await _require_creator_ready(server, row.creator_account, asset, row.amount)
    if not await _horizon(se.can_spend, server, row.escrow_account, asset, row.amount):
        raise _err(409, "verification_failed", "the escrow cannot pay right now",
                   problems=["the escrow's USDC is missing or frozen by the issuer"])


async def _require_creator_ready(server: Server, creator: str, asset: Asset, amount: str) -> None:
    if not await _horizon(se.can_receive, server, creator, asset, amount):
        raise _err(409, "creator_not_ready", "the creator cannot receive this amount of USDC yet")


async def _send(db: AsyncSession, server: Server, sponsor: Keypair, row: StellarEscrow, action: str,
                inner: TransactionEnvelope, until: int) -> None:
    """Fee-bump and submit. The inner hash is stored first, so whatever happens to the answer (or to us) the
    result can be found later, even if someone else paid the fee. `until`: last moment it can land (unix seconds)."""
    bumped = se.fee_bump(inner, sponsor, se.TESTNET)
    tx_hash = inner.hash_hex()
    column = "fund_tx_hash" if action == "fund" else "close_tx_hash"
    # Another fund tx may still land: sending a second one would only fail. Release and refund are always the
    # same transaction, so they can be sent again.
    free = [or_(StellarEscrow.pending_until.is_(None), StellarEscrow.fund_tx_hash == tx_hash)] if action == "fund" else []
    if not await _save(db, row, *free, pending_until=datetime.fromtimestamp(until, timezone.utc), **{column: tx_hash}):
        if row.status == DONE[action]:  # the same transaction, sent at the same time, got there first
            return
        raise _pending()
    try:
        sent_as = await in_thread(se.submit, server, bumped)
    except Exception as e:  # anything: from here on it may be in a ledger
        codes = _codes(e)
        log.warning("stellar escrow %s %s tx=%s: %s", row.escrow_account, action, tx_hash, codes or type(e).__name__)
        try:  # it may have landed before, sent by us or by someone else
            result = await in_thread(se.tx_result, server, tx_hash)
        except Exception:
            raise _pending()
        # A sequence already used or an account already closed is also what a success looks like.
        if result is None and (not codes or {"tx_bad_seq", "tx_no_source_account"} & set(codes.values())):
            raise _pending()
        if result is None or not result[0]:
            await _save(db, row, getattr(StellarEscrow, column) == tx_hash, pending_until=None, **{column: None})
            raise _rejected(codes)
        sent_as = result[1]
    await _save(db, row, status=DONE[action], pending_until=None, **{column: sent_as})
    log.info("stellar escrow %s %s tx=%s", row.escrow_account, row.status, sent_as)


# ── Routes ──────────────────────────────────────────────────────────────────────────────────

async def _require_quota(db: AsyncSession, user: User) -> None:
    # created_at is naive UTC (Base)
    since = _now().replace(tzinfo=None) - timedelta(days=1)
    # Each one keeps our reserves locked. It counts for a day, expired or not: a stranger can make an escrow
    # impossible to fund (threat T9), and that must not block the brand until the deadline.
    unfunded = (await db.execute(select(func.count()).select_from(StellarEscrow).where(
        StellarEscrow.user_id == user.id, StellarEscrow.status.in_(("created", "expired")),
        StellarEscrow.created_at > since))).scalar() or 0
    if unfunded >= settings.stellar_escrow_max_unfunded:
        raise _err(429, "too_many_open", "fund or wait for your open escrows before creating new ones")
    today = (await db.execute(select(func.count()).select_from(StellarEscrow).where(
        StellarEscrow.created_at > since))).scalar() or 0
    if today >= settings.stellar_escrow_max_per_day:
        log.warning("stellar escrow: daily cap reached (%d)", today)
        raise _err(429, "daily_limit", "too many new escrows today, try again tomorrow")


@router.post("", response_model=EscrowView, status_code=201)
async def create(body: CreateEscrow, ctx: tuple = Depends(_gate), user: User = Depends(_user),
                 db: AsyncSession = Depends(get_db_session)):
    server, sponsor, asset = ctx
    if not user.stellar_wallet:
        raise _err(409, "wallet_required", "register your Stellar wallet first")
    if not StrKey.is_valid_ed25519_public_key(body.creator_account):
        raise _err(422, "invalid_input", "creator_account is not a valid Stellar account")
    if body.creator_account in (user.stellar_wallet, sponsor.public_key):
        raise _err(422, "invalid_input", "the creator must be a different account")
    amount = _amount(body.amount)
    now = time.time()
    if not (now + MIN_DEADLINE_S <= body.deadline <= now + MAX_DEADLINE_S):
        raise _err(422, "invalid_input", "deadline must be between 1 hour and 180 days from now")
    # Checked here because the foreign key would fail only after the escrow is on-chain.
    if body.campaign_id is not None and not (await db.execute(select(Campaign.id).where(
            Campaign.id == body.campaign_id,
            Campaign.creator_twitter_user_id == user.twitter_user_id))).first():
        raise _err(422, "invalid_input", "campaign not found")

    async with _create_lock:
        await _require_quota(db, user)
        await db.commit()  # do not hold a DB connection while waiting for Horizon
        await _require_creator_ready(server, body.creator_account, asset, amount)
        try:  # counted before anything is sent, because a failed create leaves no row
            await (await get_rate_limiter()).check(f"stellar-escrow-create:{user.id}", limit=MAX_CREATES_PER_DAY,
                                                   window_seconds=86400)
        except HTTPException:
            raise _err(429, "daily_limit", "too many new escrows today, try again tomorrow") from None
        try:
            setup = await in_thread(se.create_escrow, server, sponsor, user.stellar_wallet,
                                            body.creator_account, asset, amount, body.deadline)
        except BaseRequestError as e:
            # No money is involved yet; at worst an empty account is left behind (threat T18).
            raise _rejected(_codes(e)) if _codes(e) else _unavailable(e)
        # logged before the DB write: if it fails, the on-chain escrow can still be found
        log.info("stellar escrow created %s by user %s", setup.escrow_id, user.id)
        row = StellarEscrow(
            user_id=user.id, campaign_id=body.campaign_id, escrow_account=setup.escrow_id,
            brand_account=user.stellar_wallet, creator_account=body.creator_account, amount=amount,
            deadline=datetime.fromtimestamp(body.deadline, timezone.utc), refund_xdr=setup.refund_xdr,
            refund_hash=setup.refund_hash, setup_tx_hashes=",".join(setup.setup_hashes),
        )
        db.add(row)
        await db.commit()
    return _view(row)


async def list_for_wallet(db: AsyncSession, wallet: str) -> list[EscrowView]:
    """Escrows where `wallet` is the brand or the creator, newest first."""
    rows = (await db.execute(select(StellarEscrow).where(or_(
        StellarEscrow.brand_account == wallet, StellarEscrow.creator_account == wallet,
    )).order_by(StellarEscrow.id.desc()))).scalars().all()
    return [_view(r) for r in rows]


@router.get("", response_model=list[EscrowView])
async def mine(user: User = Depends(_user), db: AsyncSession = Depends(get_db_session)):
    return await list_for_wallet(db, user.stellar_wallet) if user.stellar_wallet else []


@router.get("/{account}", response_model=EscrowView)
async def public(account: str, _: tuple = Depends(_gate), db: AsyncSession = Depends(get_db_session)):
    return _view(await _get(db, account))


async def prepare_tx(db: AsyncSession, account: str, action: str, wallet: str) -> tuple[StellarEscrow, str]:
    """(row, unsigned xdr) for the device of `wallet` to sign. Raises HTTPException as the API does."""
    server, sponsor, _ = await _gate()
    row = await _get_as_party(db, account, action, wallet)
    await _reconcile(db, server, row)
    _require_open(row, action)
    if action == "fund" and row.pending_until is not None:
        raise _pending()  # the one already sent may still land
    await _preflight(server, sponsor, row, action)
    if action == "fund":
        tx = await _horizon(se.build_fund_tx, server, row.brand_account, row.escrow_account,
                            se.refund_asset(row.refund_xdr), row.amount, _deadline(row))
    else:
        tx = _release_tx(row)
    return row, tx.to_xdr()


@router.post("/{account}/tx")
async def unsigned_tx(account: str, body: TxRequest, user: User = Depends(_user),
                      db: AsyncSession = Depends(get_db_session)):
    _, xdr = await prepare_tx(db, account, body.action, user.stellar_wallet)
    return {"action": body.action, "unsigned_xdr": xdr, "network_passphrase": se.TESTNET}


def _signed(row: StellarEscrow, action: str, xdr: str, wallet: str) -> tuple[TransactionEnvelope, bytes]:
    """(the transaction we expect, the caller's valid signature over it). Anything else is 400."""
    if action == "fund":
        tx = se.expected_fund_tx(xdr, row.brand_account, row.escrow_account, se.refund_asset(row.refund_xdr),
                                 row.amount, _deadline(row))
    else:
        tx = _release_tx(row)
    signature = se.signature_of(xdr, tx, wallet) if tx else None
    if signature is None:
        raise _err(400, "invalid_transaction", f"this is not the {action} transaction of this escrow, signed by you")
    return tx, signature


@router.post("/{account}/submit", response_model=EscrowView)
async def submit(account: str, body: SubmitRequest, ctx: tuple = Depends(_gate), user: User = Depends(_user),
                 db: AsyncSession = Depends(get_db_session)):
    server, sponsor, _ = ctx
    action, wallet = body.action, user.stellar_wallet
    row = await _get_as_party(db, account, action, wallet)
    tx, signature = _signed(row, action, body.signed_xdr, wallet)
    if action == "approve":
        _require_open(row, action)
        if row.brand_signature is None and not await _save(
                db, row, brand_signature=base64.b64encode(signature).decode()):
            _require_open(row, action)  # closed meanwhile
        return _view(row)

    await _reconcile(db, server, row)
    if row.status == DONE[action]:  # the app retries after losing our answer
        return _view(row)
    _require_open(row, action)
    await _preflight(server, sponsor, row, action)  # state may have changed since /tx
    signatures = {wallet: signature}
    if action == "release":
        signatures[row.brand_account] = base64.b64decode(row.brand_signature)
    until = tx.transaction.preconditions.time_bounds.max_time
    await _send(db, server, sponsor, row, action, se.with_signatures(tx, signatures), until)
    return _view(row)


# ── Refund job ──────────────────────────────────────────────────────────────────────────────

async def refund_due(db: AsyncSession, server: Server, sponsor: Keypair) -> int:
    """Settle the open rows with a pending transaction or past the deadline, then submit the pre-authorized
    refund of every funded escrow past it. Only when it can succeed: a failed refund burns its sequence
    number. So the brand must be able to receive and the escrow to pay; otherwise wait (the refund never expires)."""
    now = _now()
    # ponytail: filters deadlines in Python (open rows are few); move to SQL if they grow.
    rows = (await db.execute(select(StellarEscrow).where(
        StellarEscrow.status.in_(("created", "funded"))))).scalars().all()
    due = [r.escrow_account for r in rows if (r.pending_until is not None or _utc(r.deadline) <= now)
           and _retry_at.get(r.escrow_account, 0) <= now.timestamp()]
    await db.commit()
    done = 0
    for account in due:
        try:
            row = await _get(db, account)  # fresh: the API may have changed it meanwhile
            # The later it is, the less often we look: one that can never be refunded must not delay the others.
            _retry_at[account] = now.timestamp() + min(max(now.timestamp() - _deadline(row), 0), MAX_RETRY_S)
            await _reconcile(db, server, row)
            if row.status != "funded" or _utc(row.deadline) > now:
                if row.status not in ("created", "funded"):
                    _retry_at.pop(account, None)
                continue
            asset = se.refund_asset(row.refund_xdr)
            if not await _horizon(se.can_receive, server, row.brand_account, asset, row.amount):
                log.warning("stellar escrow refund %s waiting: brand cannot receive USDC "
                            "(trustline missing or full)", account)
                continue
            if not await _horizon(se.can_spend, server, account, asset, row.amount):
                log.warning("stellar escrow refund %s waiting: USDC missing or frozen by the issuer", account)
                continue
            refund = TransactionEnvelope.from_xdr(row.refund_xdr, se.TESTNET)
            await _send(db, server, sponsor, row, "refund", refund, _deadline(row))
            _retry_at.pop(account, None)
            done += 1
        except HTTPException as e:  # retried next cycle
            log.warning("stellar escrow %s waiting: %s", account, e.detail)
        except Exception as e:  # one bad row must not stop the refunds of the others
            log.warning("stellar escrow %s failed: %s", account, type(e).__name__)
            await db.rollback()
    return done


async def run_forever() -> None:
    """Lifespan task. Never brings the app down."""
    if _dbmod.SessionLocal is None or not settings.stellar_escrow_enabled:
        return
    while True:
        try:
            server, sponsor, _ = _ctx()
            async with _dbmod.SessionLocal() as db:
                n = await refund_due(db, server, sponsor)
            if n:
                log.info("stellar escrow: %d refunds submitted", n)
        except Exception as exc:
            log.warning("stellar escrow refund cycle failed: %s", exc)
        await asyncio.sleep(settings.stellar_escrow_refund_check_s)
