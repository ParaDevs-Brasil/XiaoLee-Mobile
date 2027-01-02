"""
stellar_wallet_routes.py — API of the non-custodial Stellar wallet (Instawards D2).

    GET  /v1/stellar/wallet               linked account, whether it can hold USDC, USDC balance
    POST /v1/stellar/wallet/challenge     SEP-10 challenge for a key generated on the device
    POST /v1/stellar/wallet/link          signed challenge -> link that public key to the user
    POST /v1/stellar/wallet/setup         unsigned tx: sponsored account (0 XLM) + USDC trustline
    POST /v1/stellar/wallet/setup/submit  user-signed setup -> sponsor signs, fee-bumps, submits
    PUT  /v1/stellar/wallet/backup        store the backup encrypted on the device (signed by the key)
    GET  /v1/stellar/wallet/backup        read it back (owner only)

Rules: Xiaolee never sees a secret key. The sponsor signs only a transaction this module built and
still remembers by hash (operations, sequence, fee, memo and time bounds are all inside the hash),
carrying exactly one signature, valid, from the linked key. Each user gets at most one confirmed setup
per 24 h and all users together STELLAR_WALLET_MAX_SETUPS_PER_DAY. Same on/off gate as the escrow
(404 when off, Testnet only). If Horizon does not answer, nothing changes and the answer is 503.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from stellar_sdk import Asset, Keypair, Server, StrKey, TransactionBuilder, TransactionEnvelope
from stellar_sdk.exceptions import BadRequestError, BadSignatureError, BaseRequestError
from stellar_sdk.operation import (
    BeginSponsoringFutureReserves, ChangeTrust, CreateAccount, EndSponsoringFutureReserves)
from stellar_sdk.sep.stellar_web_authentication import (
    build_challenge_transaction, verify_challenge_transaction_signed_by_client_master_key)

from database.database import get_db_session
from database.models import StellarEscrow, StellarWallet, User
from server import stellar_escrow_routes as escrow_routes
from server.campaigns_routes import _resolve_user
from server.integrations import stellar_escrow as se
from server.rate_limiter import get_rate_limiter
from server.settings import settings

log = logging.getLogger(__name__)

TTL = 300                      # seconds a challenge or an unsigned setup can be used
DAY = timedelta(hours=24)
IN_FLIGHT = timedelta(seconds=2 * TTL)  # after this a setup with unknown result can no longer land
MAX_ISSUED = 5_000
MAX_REQUESTS_PER_MINUTE = 30     # per user
BACKUP_BYTES = {"ciphertext": 72, "nonce": 24, "salt": 32}
MAX_CREDENTIAL_ID = 1023       # bytes, WebAuthn limit
STALE_CODES = {"tx_bad_seq", "tx_too_late"}

# Transactions handed out and not used yet: (kind, user id) -> (account, tx hash, expires at).
# One per user and kind, single use, bounded. A restart only makes the app ask again.
# ponytail: in-memory, right for the single uvicorn worker (railway.toml); with more workers a request
# may land on one that did not issue the tx and is refused (fails closed). Move to the DB then.
_issued: dict[tuple[str, int], tuple[str, bytes, float]] = {}
_setup_lock = asyncio.Lock()   # ponytail: makes count + reserve atomic in this process only (same reason)


def _remember(kind: str, user_id: int, account: str, tx_hash: bytes) -> None:
    now = time.time()
    key = (kind, user_id)
    if key not in _issued and len(_issued) >= MAX_ISSUED:
        for k in [k for k, v in _issued.items() if v[2] <= now]:
            del _issued[k]
        if len(_issued) >= MAX_ISSUED:
            raise HTTPException(429, "too many pending requests, try again in a few minutes")
    _issued[key] = (account, tx_hash, now + TTL)


def _take(kind: str, user_id: int) -> Optional[tuple[str, bytes]]:
    entry = _issued.pop((kind, user_id), None)
    return entry[:2] if entry and entry[2] > time.time() else None


def _misconfigured(name: str) -> HTTPException:
    log.error("stellar wallet: %s is missing or invalid", name)
    return HTTPException(503, "the Stellar wallet is not available right now")


async def _gate() -> tuple[Server, Keypair, Asset]:
    try:
        return escrow_routes._ctx()
    except ValueError:  # the SDK puts a malformed secret in the error text: never let it reach the logs
        raise _misconfigured("STELLAR_ESCROW_SPONSOR_SECRET") from None


# Runs before the body is validated, so with the flag off (or no session) nothing else is revealed.
async def _user(_: tuple = Depends(_gate), authorization: Optional[str] = Header(default=None),
                db: AsyncSession = Depends(get_db_session)) -> User:
    user = await _resolve_user(db, authorization, strict=True)
    await db.commit()  # stable user id, and no open DB transaction while we wait for Horizon
    # Horizon limits requests by our IP: one user must not spend everybody's share.
    await (await get_rate_limiter()).check(f"stellar-wallet:{user.id}", limit=MAX_REQUESTS_PER_MINUTE)
    return user


router = APIRouter(prefix="/v1/stellar/wallet", tags=["stellar-wallet"])


async def _horizon(fn, *args):
    """Read from Horizon. Any error (down, rate limited, not JSON) = 503, never a guess."""
    try:
        return await escrow_routes.in_thread(fn, *args)
    except (BaseRequestError, ValueError) as e:
        raise _unavailable(e)


def _unavailable(e: Exception) -> HTTPException:
    log.warning("stellar wallet: Horizon unavailable (%s)", type(e).__name__)
    return HTTPException(503, "the Stellar network is not answering, try again")


class WalletView(BaseModel):
    account: Optional[str]
    ready: bool
    usdc: Optional[str]
    network: str = "testnet"


class ChallengeRequest(BaseModel):
    account: str = Field(max_length=56)


class SignedTx(BaseModel):
    signed_xdr: str = Field(max_length=8192)


class Backup(BaseModel):
    ciphertext: str = Field(max_length=96)
    nonce: str = Field(max_length=32)
    salt: str = Field(max_length=44)
    credential_id: str = Field(max_length=1364)
    public_key: str = Field(max_length=56)


class SignedBackup(Backup):
    signature: str = Field(max_length=88)


async def _view(server: Server, asset: Asset, account: Optional[str]) -> WalletView:
    line = await _horizon(se._line, server, account, asset) if account else None
    return WalletView(account=account, ready=line is not None, usdc=line["balance"] if line else None)


async def _wallet(db: AsyncSession, user: User) -> StellarWallet:
    row = (await db.execute(select(StellarWallet).where(
        StellarWallet.user_id == user.id, StellarWallet.account == user.stellar_wallet))).scalars().first()
    if row is None:
        raise HTTPException(409, "link your Stellar wallet first")
    await db.commit()  # do not hold a DB connection while waiting for Horizon
    return row


@router.get("", response_model=WalletView)
async def get_wallet(ctx: tuple = Depends(_gate), user: User = Depends(_user)):
    server, _, asset = ctx
    return await _view(server, asset, user.stellar_wallet)


# ── Link ────────────────────────────────────────────────────────────────────────────────────

def _server_key() -> Keypair:
    try:
        return Keypair.from_secret(settings.stellar_server_secret)
    except ValueError:  # empty or malformed
        raise _misconfigured("STELLAR_SERVER_SECRET") from None


@router.post("/challenge")
async def challenge(body: ChallengeRequest, user: User = Depends(_user)):
    key = _server_key()
    if not StrKey.is_valid_ed25519_public_key(body.account):
        raise HTTPException(422, "account is not a valid Stellar account")
    domain = settings.stellar_home_domain
    xdr = build_challenge_transaction(key.secret, body.account, domain, domain, se.TESTNET, timeout=TTL)
    _remember("link", user.id, body.account, TransactionEnvelope.from_xdr(xdr, se.TESTNET).hash())
    return {"xdr": xdr, "network_passphrase": se.TESTNET}


def _signed_challenge(xdr: str, tx_hash: bytes, key: Keypair) -> bool:
    """The exact challenge we issued, signed by the server and by the client key, nothing else."""
    domain = settings.stellar_home_domain
    try:
        verify_challenge_transaction_signed_by_client_master_key(xdr, key.public_key, domain, domain, se.TESTNET)
        return TransactionEnvelope.from_xdr(xdr, se.TESTNET).hash() == tx_hash
    except Exception:  # any malformed input
        return False


@router.post("/link", response_model=WalletView)
async def link(body: SignedTx, ctx: tuple = Depends(_gate), user: User = Depends(_user),
               db: AsyncSession = Depends(get_db_session)):
    server, _, asset = ctx
    key = _server_key()
    issued = _take("link", user.id)
    if issued is None:
        raise HTTPException(400, "challenge expired or already used, ask for a new one")
    account, tx_hash = issued
    if not _signed_challenge(body.signed_xdr, tx_hash, key):
        raise HTTPException(400, "signed transaction is not the challenge issued to you")
    await _link(db, server, user, account)
    log.info("stellar wallet linked %s user %s", account, user.id)
    return await _view(server, asset, account)


async def _link(db: AsyncSession, server: Server, user: User, account: str) -> None:
    """Link `account` to `user`. The caller already proved the user holds the key.

    users.stellar_wallet is not unique, so the SELECT below only covers rows written before
    stellar_wallets existed. Two users linking the same key at the same time are settled by the
    database: UNIQUE(stellar_wallets.account) lets one commit and the other gets IntegrityError.
    """
    taken = HTTPException(409, "this Stellar wallet belongs to another user")
    if (await db.execute(select(User.id).where(User.stellar_wallet == account, User.id != user.id))).first():
        raise taken
    old = user.stellar_wallet
    if old and old != account:
        await _require_unused(db, server, old)
    row = (await db.execute(select(StellarWallet).where(StellarWallet.user_id == user.id))).scalars().first()
    try:
        if row is None:
            db.add(StellarWallet(user_id=user.id, account=account))
        elif row.account != account:
            # Old backup belongs to the old key. A setup with unknown result may still land, so wait it out.
            # A confirmed one keeps setup_at: relinking must not give a second sponsored account today.
            now = datetime.now(timezone.utc)
            moved = await db.execute(update(StellarWallet).where(
                StellarWallet.id == row.id, StellarWallet.account == old,
                or_(StellarWallet.setup_at.is_(None), StellarWallet.setup_at < now - IN_FLIGHT),
            ).values(account=account, ciphertext=None, nonce=None, salt=None, credential_id=None))
            if moved.rowcount != 1:
                raise HTTPException(409, "your current Stellar wallet is still being set up, try again later")
        await db.execute(update(User).where(User.id == user.id).values(stellar_wallet=account))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise taken


async def _require_unused(db: AsyncSession, server: Server, account: str) -> None:
    """409 unless nothing depends on the current key: no escrow and no account on-chain."""
    conflict = HTTPException(409, "you already have a Stellar wallet in use; recover it instead")
    if (await db.execute(select(StellarEscrow.id).where(or_(
            StellarEscrow.brand_account == account, StellarEscrow.creator_account == account)))).first():
        raise conflict
    if await _horizon(se.get_account, server, account) is not None:
        raise conflict


# ── Setup ───────────────────────────────────────────────────────────────────────────────────

def setup_ops(account: str, asset: Asset, create: bool) -> list:
    """Sponsored USDC trustline, preceded by the account itself unless it already exists."""
    return [
        BeginSponsoringFutureReserves(sponsored_id=account),
        *([CreateAccount(destination=account, starting_balance="0")] if create else []),
        ChangeTrust(asset=asset, source=account),
        EndSponsoringFutureReserves(source=account),
    ]


def _build_setup(server: Server, sponsor: str, ops: list) -> TransactionEnvelope:
    # Own builder: se._builder leaves the time limit open; 60 s, as in the escrow setup, is short for someone reading a summary and confirming.
    b = TransactionBuilder(server.load_account(sponsor), se.TESTNET, se.BASE_FEE)
    for op in ops:
        b.append_operation(op)
    return b.set_timeout(TTL).build()


async def _needed_ops(server: Server, asset: Asset, account: str) -> Optional[list]:
    """Operations still missing on-chain; None when the account can already hold USDC."""
    if await _horizon(se._line, server, account, asset):
        return None
    return setup_ops(account, asset, create=await _horizon(se.get_account, server, account) is None)


async def _check_quota(db: AsyncSession, row: StellarWallet) -> None:
    """429 if this user already got a setup in the last 24 h or the global cap is reached.
    A retry for the same account after an unknown or failed result is not a second setup."""
    since = datetime.now(timezone.utc) - DAY
    mine = row.setup_at is not None and escrow_routes._utc(row.setup_at) > since
    if mine and row.setup_tx_hash:
        raise HTTPException(429, "your Stellar wallet was already set up today, try again tomorrow")
    if mine:
        return
    used = (await db.execute(select(func.count()).select_from(StellarWallet).where(
        StellarWallet.setup_at > since))).scalar() or 0
    if used >= settings.stellar_wallet_max_setups_per_day:
        log.warning("stellar wallet: daily setup cap reached (%d)", used)
        raise HTTPException(429, "too many new Stellar wallets today, try again tomorrow")


def _stale() -> HTTPException:
    return HTTPException(409, {"error": "stale_setup", "message": "the setup expired, confirm it again"})


@router.post("/setup")
async def setup(ctx: tuple = Depends(_gate), user: User = Depends(_user),
                db: AsyncSession = Depends(get_db_session)):
    server, sponsor, asset = ctx
    row = await _wallet(db, user)
    if not row.ciphertext:
        raise HTTPException(409, "back up your Stellar wallet first")  # after setup the key cannot be replaced
    ops = await _needed_ops(server, asset, row.account)
    if ops is None:
        raise HTTPException(409, {"error": "already_set_up", "message": "your Stellar wallet is ready"})
    await _check_quota(db, row)
    tx = await _horizon(_build_setup, server, sponsor.public_key, ops)
    _remember("setup", user.id, row.account, tx.hash())
    return {"unsigned_xdr": tx.to_xdr(), "network_passphrase": se.TESTNET}


def _signed_setup(xdr: str, account: str, tx_hash: bytes) -> TransactionEnvelope:
    """The transaction we built, with exactly one signature, valid, from the linked key. Else 400."""
    try:
        tx = TransactionEnvelope.from_xdr(xdr, se.TESTNET)
        if tx.hash() == tx_hash and len(tx.signatures) == 1:
            Keypair.from_public_key(account).verify(tx_hash, tx.signatures[0].signature)
            return tx
    except Exception:  # bad signature or any malformed input
        pass
    raise HTTPException(400, "signed transaction is not the setup transaction issued to you")


@router.post("/setup/submit", response_model=WalletView)
async def setup_submit(body: SignedTx, ctx: tuple = Depends(_gate), user: User = Depends(_user),
                       db: AsyncSession = Depends(get_db_session)):
    server, sponsor, asset = ctx
    row = await _wallet(db, user)
    account = row.account
    ops = await _needed_ops(server, asset, account)
    if ops is None:  # already done, e.g. the app retries after losing our answer
        return await _view(server, asset, account)
    issued = _take("setup", user.id)
    if issued is None or issued[0] != account:
        raise _stale()
    tx = _signed_setup(body.signed_xdr, account, issued[1])
    if not se.matches(body.signed_xdr, sponsor.public_key, ops):  # the account appeared or vanished since /setup
        raise _stale()

    # Reserve before signing: if we crash or lose the answer, the setup still counts.
    async with _setup_lock:
        await db.refresh(row)
        await _check_quota(db, row)
        reserved = await db.execute(update(StellarWallet).where(
            StellarWallet.id == row.id, StellarWallet.account == account,
        ).values(setup_at=datetime.now(timezone.utc), setup_tx_hash=None))
        await db.commit()
    if reserved.rowcount != 1:  # relinked meanwhile
        raise _stale()

    tx.sign(sponsor)
    try:
        tx_hash = await escrow_routes.in_thread(se.submit_signed, server, tx.to_xdr(), sponsor)
    except BaseRequestError as e:
        codes = (getattr(e, "extras", None) or {}).get("result_codes") or {}
        if not isinstance(e, BadRequestError) or not codes:  # unknown result: the app asks again
            raise _unavailable(e)
        log.warning("stellar wallet setup rejected user %s: %s", user.id, codes)
        if STALE_CODES & {codes.get("transaction"), codes.get("inner_transaction")}:
            raise _stale()
        raise escrow_routes._chain_error(e)
    log.info("stellar wallet setup %s user %s tx=%s", account, user.id, tx_hash)
    await db.execute(update(StellarWallet).where(StellarWallet.id == row.id, StellarWallet.account == account)
                     .values(setup_tx_hash=tx_hash))
    await db.commit()
    return await _view(server, asset, account)


# ── Backup ──────────────────────────────────────────────────────────────────────────────────

def _b64(name: str, value: str, size: Optional[int], url: bool = False) -> bytes:
    """Strict, canonical base64 (one text per value: the signature covers the text)."""
    enc = base64.urlsafe_b64encode if url else base64.b64encode
    pad = "=" * (-len(value) % 4) if url else ""
    try:
        raw = base64.b64decode(value + pad, altchars=b"-_" if url else None, validate=True)
        ok = enc(raw).decode().rstrip("=" if url else "") == value
    except ValueError:
        ok = False
    if not ok or not (len(raw) == size if size else 1 <= len(raw) <= MAX_CREDENTIAL_ID):
        raise HTTPException(422, f"{name} is not valid")
    return raw


def backup_message(b: Backup) -> bytes:
    return ("xiaolee-stellar-backup-v1\n"
            + "\n".join([b.public_key, b.credential_id, b.salt, b.nonce, b.ciphertext])).encode()


@router.put("/backup", status_code=204)
async def put_backup(body: SignedBackup, user: User = Depends(_user), db: AsyncSession = Depends(get_db_session)):
    row = await _wallet(db, user)
    for name, size in BACKUP_BYTES.items():
        _b64(name, getattr(body, name), size)
    _b64("credential_id", body.credential_id, None, url=True)
    signature = _b64("signature", body.signature, 64)
    if body.public_key != row.account:
        raise HTTPException(409, "this backup is not of your linked Stellar wallet")
    try:
        Keypair.from_public_key(row.account).verify(backup_message(body), signature)
    except BadSignatureError:
        raise HTTPException(403, "the backup is not signed by your Stellar wallet")
    saved = await db.execute(update(StellarWallet).where(
        StellarWallet.id == row.id, StellarWallet.account == body.public_key,
    ).values(**body.model_dump(include={*BACKUP_BYTES, "credential_id"})))
    await db.commit()
    if saved.rowcount != 1:  # relinked meanwhile
        raise HTTPException(409, "this backup is not of your linked Stellar wallet")


@router.get("/backup", response_model=Backup)
async def get_backup(response: Response, user: User = Depends(_user), db: AsyncSession = Depends(get_db_session)):
    row = (await db.execute(select(StellarWallet).where(
        StellarWallet.user_id == user.id, StellarWallet.account == user.stellar_wallet))).scalars().first()
    if row is None or not row.ciphertext:
        raise HTTPException(404, "no backup")
    response.headers["Cache-Control"] = "no-store"
    # The signature is not stored nor returned: with it, a stolen session could replay an old backup.
    return Backup(ciphertext=row.ciphertext, nonce=row.nonce, salt=row.salt,
                  credential_id=row.credential_id, public_key=row.account)
