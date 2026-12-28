"""
stellar_escrow_routes.py — API of the native Stellar milestone escrow (Instawards D1).

    POST /v1/stellar/escrows                    brand creates an escrow (Annex A steps 1-2)
    GET  /v1/stellar/escrows                    escrows where I am the brand or the creator
    GET  /v1/stellar/escrows/{account}          public: rules, refund tx, status (anyone can verify)
    POST /v1/stellar/escrows/{account}/tx       unsigned fund (brand) or release (brand + creator) tx
    POST /v1/stellar/escrows/{account}/submit   fee-bump and submit the signed fund/release tx

run_forever (lifespan task) submits the pre-authorized refund of funded escrows after the deadline.

Rules: Xiaolee fee-bumps only the exact fund/release tx of an escrow it created (se.matches), never
anything else, and only after checking on-chain that it can succeed (_preflight): a failed tx would
burn the escrow sequence and kill the refund. The network, not this API, decides who can move funds. Off unless
STELLAR_ESCROW_ENABLED=true, and Testnet only (SOW). The chain is the source of truth.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from stellar_sdk import Asset, Keypair, Server, StrKey
from stellar_sdk.exceptions import BadRequestError

import database.database as _dbmod
from database.database import get_db_session
from database.models import StellarEscrow
from server.campaigns_routes import _resolve_user
from server.integrations import stellar_escrow as se
from server.settings import settings

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/stellar/escrows", tags=["stellar-escrow"])

HORIZON = "https://horizon-testnet.stellar.org"
EXPLORER = "https://stellar.expert/explorer/testnet"
MIN_DEADLINE_S = 3600          # gives the brand time to fund before the refund window opens
MAX_DEADLINE_S = 180 * 86400
MAX_AMOUNT = Decimal("1000000")  # Testnet sanity cap


def _ctx() -> tuple[Server, Keypair, Asset]:
    if not (settings.stellar_escrow_enabled and settings.stellar_escrow_sponsor_secret
            and settings.stellar_network == "testnet"):
        raise HTTPException(404, "Not Found")
    try:
        sponsor = Keypair.from_secret(settings.stellar_escrow_sponsor_secret)
    except ValueError:  # the SDK puts the malformed secret in the error text, and callers log it
        raise ValueError("STELLAR_ESCROW_SPONSOR_SECRET is invalid") from None
    return (Server(settings.stellar_horizon_url or HORIZON), sponsor,
            Asset("USDC", settings.stellar_escrow_usdc_issuer))


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _chain_error(e: BadRequestError) -> HTTPException:
    return HTTPException(409, {"error": "rejected by the Stellar network",
                               "result_codes": (e.extras or {}).get("result_codes")})


class CreateEscrow(BaseModel):
    creator_account: str
    amount: str
    deadline: int                  # unix seconds; refund opens after it
    campaign_id: Optional[int] = None


class EscrowView(BaseModel):
    escrow_account: str
    brand_account: str
    creator_account: str
    asset: str
    amount: str
    deadline: datetime
    status: str
    refund_xdr: str
    refund_hash: str
    setup_tx_hashes: list[str]
    fund_tx_hash: Optional[str]
    close_tx_hash: Optional[str]
    explorer_url: str


class TxRequest(BaseModel):
    action: Literal["fund", "release"]


class SubmitRequest(TxRequest):
    signed_xdr: str


def _view(e: StellarEscrow) -> EscrowView:
    return EscrowView(
        escrow_account=e.escrow_account, brand_account=e.brand_account, creator_account=e.creator_account,
        asset=f"USDC:{settings.stellar_escrow_usdc_issuer}", amount=e.amount, deadline=_utc(e.deadline),
        status=e.status, refund_xdr=e.refund_xdr, refund_hash=e.refund_hash,
        setup_tx_hashes=e.setup_tx_hashes.split(","), fund_tx_hash=e.fund_tx_hash,
        close_tx_hash=e.close_tx_hash, explorer_url=f"{EXPLORER}/account/{e.escrow_account}",
    )


def _amount(raw: str) -> str:
    try:
        d = Decimal(raw)
    except InvalidOperation:
        raise HTTPException(422, "amount must be a decimal number")
    if not (0 < d <= MAX_AMOUNT) or d != d.quantize(Decimal("0.0000001")):
        raise HTTPException(422, f"amount must be > 0, at most {MAX_AMOUNT} and have up to 7 decimals")
    return format(d.normalize(), "f")


async def _get(db: AsyncSession, account: str) -> StellarEscrow:
    row = (await db.execute(select(StellarEscrow).where(StellarEscrow.escrow_account == account))).scalars().first()
    if row is None:
        raise HTTPException(404, "escrow not found")
    return row


def _expected(row: StellarEscrow, action: str, asset: Asset) -> tuple[str, list]:
    """(tx source, exact operations) the device must sign for this escrow and action."""
    if action == "fund":
        return row.brand_account, se.fund_ops(row.escrow_account, asset, row.amount)
    return row.escrow_account, se.close_ops(row.creator_account, row.brand_account, asset, row.amount)


def _require(row: StellarEscrow, action: str, wallet: Optional[str]) -> None:
    parties = {"fund": {row.brand_account}, "release": {row.brand_account, row.creator_account}}[action]
    if wallet not in parties:
        raise HTTPException(404, "escrow not found")  # do not confirm it exists to non-parties
    wanted = {"fund": "created", "release": "funded"}[action]
    if row.status != wanted:
        raise HTTPException(409, f"escrow is {row.status}; {action} needs {wanted}")


async def _preflight(server: Server, sponsor: Keypair, asset: Asset, row: StellarEscrow, action: str) -> None:
    """409 if the tx would fail on-chain (or, for funding, if the escrow is not safe to fund)."""
    if action == "fund":
        problems = await run_in_threadpool(
            se.verify_escrow, server, row.escrow_account, row.refund_xdr, row.brand_account,
            row.creator_account, sponsor.public_key, asset, row.amount, int(_utc(row.deadline).timestamp()))
        if problems:
            raise HTTPException(409, {"error": "escrow failed verification; do not fund", "problems": problems})
        if not await run_in_threadpool(se.can_spend, server, row.brand_account, asset, row.amount):
            raise HTTPException(409, "your Stellar wallet does not have enough USDC")
        return
    if not await run_in_threadpool(se.can_receive, server, row.creator_account, asset, row.amount):
        raise HTTPException(409, "the creator cannot receive USDC yet (missing account or USDC trustline)")
    if await run_in_threadpool(se.get_account, server, row.brand_account) is None:
        raise HTTPException(409, "the brand account no longer exists")


@router.post("", response_model=EscrowView, status_code=201)
async def create(body: CreateEscrow, authorization: Optional[str] = Header(default=None),
                 db: AsyncSession = Depends(get_db_session)):
    server, sponsor, asset = _ctx()
    user = await _resolve_user(db, authorization, strict=True)
    if not user.stellar_wallet:
        raise HTTPException(409, "register your Stellar wallet first")
    if not StrKey.is_valid_ed25519_public_key(body.creator_account):
        raise HTTPException(422, "creator_account is not a valid Stellar account")
    if body.creator_account in (user.stellar_wallet, sponsor.public_key):
        raise HTTPException(422, "the creator must be a different account")
    amount = _amount(body.amount)
    now = time.time()
    if not (now + MIN_DEADLINE_S <= body.deadline <= now + MAX_DEADLINE_S):
        raise HTTPException(422, "deadline must be between 1 hour and 180 days from now")
    unfunded = (await db.execute(select(func.count()).select_from(StellarEscrow).where(
        StellarEscrow.user_id == user.id, StellarEscrow.status == "created"))).scalar() or 0
    if unfunded >= settings.stellar_escrow_max_unfunded:
        raise HTTPException(429, "fund or wait for your open escrows before creating new ones")
    # created_at is naive UTC (Base)
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    today = (await db.execute(select(func.count()).select_from(StellarEscrow).where(
        StellarEscrow.created_at > since))).scalar() or 0
    if today >= settings.stellar_escrow_max_per_day:
        log.warning("stellar escrow: daily cap reached (%d)", today)
        raise HTTPException(429, "too many new escrows today, try again tomorrow")

    try:
        setup = await run_in_threadpool(se.create_escrow, server, sponsor, user.stellar_wallet,
                                        body.creator_account, asset, amount, body.deadline)
    except BadRequestError as e:
        raise _chain_error(e)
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


@router.get("", response_model=list[EscrowView])
async def mine(authorization: Optional[str] = Header(default=None), db: AsyncSession = Depends(get_db_session)):
    _ctx()
    user = await _resolve_user(db, authorization, strict=True)
    wallet = user.stellar_wallet or "-"
    rows = (await db.execute(select(StellarEscrow).where(or_(
        StellarEscrow.user_id == user.id, StellarEscrow.creator_account == wallet,
    )).order_by(StellarEscrow.id.desc()))).scalars().all()
    return [_view(r) for r in rows]


@router.get("/{account}", response_model=EscrowView)
async def public(account: str, db: AsyncSession = Depends(get_db_session)):
    _ctx()
    return _view(await _get(db, account))


@router.post("/{account}/tx")
async def unsigned_tx(account: str, body: TxRequest, authorization: Optional[str] = Header(default=None),
                      db: AsyncSession = Depends(get_db_session)):
    server, sponsor, asset = _ctx()
    user = await _resolve_user(db, authorization, strict=True)
    row = await _get(db, account)
    _require(row, body.action, user.stellar_wallet)
    await _preflight(server, sponsor, asset, row, body.action)
    source, ops = _expected(row, body.action, asset)
    tx = await run_in_threadpool(se.build_unsigned, server, source, ops)
    return {"action": body.action, "unsigned_xdr": tx.to_xdr(), "network_passphrase": se.TESTNET}


@router.post("/{account}/submit", response_model=EscrowView)
async def submit(account: str, body: SubmitRequest, authorization: Optional[str] = Header(default=None),
                 db: AsyncSession = Depends(get_db_session)):
    server, sponsor, asset = _ctx()
    user = await _resolve_user(db, authorization, strict=True)
    row = await _get(db, account)
    _require(row, body.action, user.stellar_wallet)
    source, ops = _expected(row, body.action, asset)
    if not se.matches(body.signed_xdr, source, ops):
        raise HTTPException(400, f"signed transaction is not the {body.action} transaction of this escrow")
    await _preflight(server, sponsor, asset, row, body.action)  # state may have changed since /tx
    try:
        tx_hash = await run_in_threadpool(se.submit_signed, server, body.signed_xdr, sponsor)
    except BadRequestError as e:
        raise _chain_error(e)
    if body.action == "fund":
        row.status, row.fund_tx_hash = "funded", tx_hash
    else:
        row.status, row.close_tx_hash = "released", tx_hash
    await db.commit()
    log.info("stellar escrow %s %s tx=%s", account, row.status, tx_hash)
    return _view(row)


# ── Refund job ──────────────────────────────────────────────────────────────────────────────

async def refund_due(db: AsyncSession, server: Server, sponsor: Keypair, asset: Asset) -> int:
    """Submit the pre-authorized refund of every funded escrow past its deadline.
    Only when it can succeed: a failed refund burns its sequence number. So the escrow must be funded
    and the brand able to receive; otherwise wait (the refund never expires)."""
    now = datetime.now(timezone.utc)
    # ponytail: filters deadlines in Python (funded rows are few); move to SQL if they grow.
    rows = (await db.execute(select(StellarEscrow).where(StellarEscrow.status == "funded"))).scalars().all()
    done = 0
    for row in (r for r in rows if _utc(r.deadline) <= now):
        blocker = "brand cannot receive USDC (trustline missing or full)"
        if await run_in_threadpool(se.can_receive, server, row.brand_account, asset, row.amount):
            try:
                row.close_tx_hash = await run_in_threadpool(se.submit_refund, server, row.refund_xdr, sponsor)
                row.status = "refunded"
                done += 1
                await db.commit()
                continue
            except BadRequestError as e:
                blocker = (e.extras or {}).get("result_codes")
        # account gone = someone already closed it (e.g. the brand submitted the refund)
        if await run_in_threadpool(se.get_account, server, row.escrow_account) is None:
            row.status = "closed"
            await db.commit()
        else:
            log.warning("stellar escrow refund %s waiting: %s", row.escrow_account, blocker)
    return done


async def run_forever() -> None:
    """Lifespan task. Never brings the app down."""
    if _dbmod.SessionLocal is None or not settings.stellar_escrow_enabled:
        return
    while True:
        try:
            server, sponsor, asset = _ctx()
            async with _dbmod.SessionLocal() as db:
                n = await refund_due(db, server, sponsor, asset)
            if n:
                log.info("stellar escrow: %d refunds submitted", n)
        except Exception as exc:
            log.warning("stellar escrow refund cycle failed: %s", exc)
        await asyncio.sleep(settings.stellar_escrow_refund_check_s)
