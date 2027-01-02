"""
stellar_escrow.py — native Stellar milestone escrow (Instawards deliverable 1).

One escrow account per campaign milestone, built only with native Stellar
features (no smart contract). Follows Annex A of the approved Instawards SOW:

    1. Create   sponsored account (0 XLM), USDC trustline limited to the
                milestone amount, brand (w1) + creator (w1) signers,
                thresholds 2/2/2.
    2. Lock     pre-authorized refund (w2, valid only after the deadline) added
                as signer, master key set to weight 0.
    3. Fund     the app verifies the escrow on-chain (verify_escrow), then the
                brand pays exactly the milestone amount.
    4a. Release brand + creator sign: pay creator, drop trustline, merge.
                Deterministic (build_release_tx), so they can sign at different
                times; valid only until the deadline.
    4b. Refund  pre-authorized tx, anyone submits it after the deadline.

Every transaction is wrapped in a fee-bump paid by Xiaolee (the sponsor).
Xiaolee is never a signer on the escrow, so it cannot move the funds.

Note on step 2: the sponsor co-signs the lock tx only to authorize paying the
reserve of the pre-auth signer (the escrow holds 0 XLM). That signature gives
no authority over the escrow; tests prove it. See docs/stellar-escrow/.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from stellar_sdk import (
    AccountMerge,
    Account,
    Asset,
    ChangeTrust,
    DecoratedSignature,
    FeeBumpTransactionEnvelope,
    Keypair,
    Network,
    Payment,
    Server,
    TransactionBuilder,
    TransactionEnvelope,
)
from stellar_sdk.exceptions import BadSignatureError, NotFoundError
from stellar_sdk.signer import Signer

BASE_FEE = 100
FEE_BUMP_BASE_FEE = 10_000  # per op, in stroops; Testnet surge pricing headroom
TX_TIMEOUT = 60  # setup transactions, signed and sent at once by the backend
USER_TX_TIMEOUT = 300  # a person reads, confirms and signs on the phone
MIN_FUNDING_WINDOW = 600  # seconds between funding and the refund deadline
TESTNET = Network.TESTNET_NETWORK_PASSPHRASE


@dataclass
class EscrowSetup:
    escrow_id: str
    refund_xdr: str  # pre-authorized refund: publish it; anyone may submit after the deadline
    refund_hash: str
    deadline: int  # unix seconds
    amount: str
    setup_hashes: List[str]


def _builder(source: Account, passphrase: str, **kw) -> TransactionBuilder:
    return TransactionBuilder(source, network_passphrase=passphrase, base_fee=BASE_FEE, **kw)


def fee_bump(inner: TransactionEnvelope, sponsor: Keypair, passphrase: str) -> TransactionEnvelope:
    """Wrap an already-signed inner tx; the sponsor pays the fee and gains no authority over it."""
    fb = TransactionBuilder.build_fee_bump_transaction(
        fee_source=sponsor.public_key,
        base_fee=FEE_BUMP_BASE_FEE,
        inner_transaction_envelope=inner,
        network_passphrase=passphrase,
    )
    fb.sign(sponsor)
    return fb


def fund_ops(escrow_id: str, asset: Asset, amount: str) -> list:
    """Annex A step 3: the brand pays exactly the milestone amount."""
    return [Payment(destination=escrow_id, asset=asset, amount=amount)]


def close_ops(pay_to: str, asset: Asset, amount: str) -> list:
    """Annex A 4a/4b: pay `pay_to` (creator on release, brand on refund), remove the
    trustline, close the account (sponsored reserves go back to Xiaolee). It closes into whoever is paid: if the
    release needed the brand's account, the brand could undo an approval by closing it."""
    return [
        Payment(destination=pay_to, asset=asset, amount=amount),
        ChangeTrust(asset=asset, limit="0"),
        AccountMerge(destination=pay_to),
    ]


def build_refund_tx(escrow_id: str, sequence: int, brand: str, asset: Asset, amount: str,
                    deadline: int, passphrase: str = TESTNET) -> TransactionEnvelope:
    """Refund pre-authorized at setup. `sequence` is the escrow's seq after the lock tx (it uses +1)."""
    b = _builder(Account(escrow_id, sequence), passphrase).add_time_bounds(min_time=deadline, max_time=0)
    for op in close_ops(brand, asset, amount):
        b.append_operation(op)
    return b.build()


def create_escrow(
    server: Server,
    sponsor: Keypair,
    brand: str,
    creator: str,
    asset: Asset,
    amount: str,
    deadline: int,
    passphrase: str = TESTNET,
    escrow: Optional[Keypair] = None,  # tests only: lets the battery try the discarded key
) -> EscrowSetup:
    """Annex A steps 1 and 2. The escrow key is used here and then discarded (weight 0)."""
    if Decimal(amount) <= 0:
        raise ValueError("amount must be positive")
    if len({brand, creator, sponsor.public_key}) != 3:
        raise ValueError("brand, creator and sponsor must be different accounts")
    escrow = escrow or Keypair.random()
    eid = escrow.public_key

    # Step 1. Thresholds are 3 until step 2: brand + creator (weight 2) may be one person, who could otherwise
    # break step 2 and leave our reserves locked. Only the escrow key acts on the account until it is locked.
    a = (
        _builder(server.load_account(sponsor.public_key), passphrase)
        .append_begin_sponsoring_future_reserves_op(sponsored_id=eid)
        .append_create_account_op(destination=eid, starting_balance="0")
        .append_change_trust_op(asset=asset, limit=amount, source=eid)
        .append_ed25519_public_key_signer(account_id=brand, weight=1, source=eid)
        .append_ed25519_public_key_signer(account_id=creator, weight=1, source=eid)
        .append_set_options_op(master_weight=3, low_threshold=3, med_threshold=3, high_threshold=3, source=eid)
        .append_end_sponsoring_future_reserves_op(source=eid)
        .set_timeout(TX_TIMEOUT)
        .build()
    )
    a.sign(sponsor)
    a.sign(escrow)
    hash_a = server.submit_transaction(fee_bump(a, sponsor, passphrase))["hash"]

    # Step 2. Lock uses seq N+1, refund N+2; release will also use N+2, so they exclude each other.
    seq = server.load_account(eid).sequence
    refund = build_refund_tx(eid, seq + 1, brand, asset, amount, deadline, passphrase)
    lock = (
        _builder(Account(eid, seq), passphrase)
        .append_begin_sponsoring_future_reserves_op(sponsored_id=eid, source=sponsor.public_key)
        .append_pre_auth_tx_signer(pre_auth_tx_hash=refund.hash(), weight=2)
        .append_set_options_op(master_weight=0, low_threshold=2, med_threshold=2, high_threshold=2)
        .append_end_sponsoring_future_reserves_op()
        .set_timeout(TX_TIMEOUT)
        .build()
    )
    lock.sign(escrow)
    lock.sign(sponsor)  # authorizes the sponsorship op only (reserve of the pre-auth signer)
    hash_b = server.submit_transaction(fee_bump(lock, sponsor, passphrase))["hash"]

    return EscrowSetup(
        escrow_id=eid,
        refund_xdr=refund.to_xdr(),
        refund_hash=refund.hash_hex(),
        deadline=deadline,
        amount=amount,
        setup_hashes=[hash_a, hash_b],
    )


def check_refund_tx(refund_xdr: str, escrow_id: str, brand: str, asset: Asset, amount: str,
                    deadline: int, passphrase: str = TESTNET) -> List[str]:
    """Offline check that the published refund does exactly what Annex A step 4b says."""
    problems = []
    if not matches(refund_xdr, escrow_id, close_ops(brand, asset, amount), passphrase):
        problems.append("refund is not [pay brand the amount, remove trustline, close into brand] from the escrow")
    tx = TransactionEnvelope.from_xdr(refund_xdr, passphrase).transaction
    tb = tx.preconditions.time_bounds if tx.preconditions else None
    if tb is None or tb.min_time != deadline or tb.max_time != 0:
        problems.append("refund time bounds are not [deadline, no end]")
    return problems


def check_escrow_account(acc: dict, refund_xdr: str, brand: str, creator: str, sponsor: str,
                         asset: Asset, amount: str, deadline: int, passphrase: str = TESTNET,
                         now: Optional[float] = None) -> List[str]:
    """Pure check of a Horizon account record. Empty list = safe to fund (Annex A step 3)."""
    eid = acc["account_id"]
    problems = check_refund_tx(refund_xdr, eid, brand, asset, amount, deadline, passphrase)
    # A failed tx still consumes the sequence: a refund submitted on an empty escrow after the
    # deadline dies. So funding is only safe well before the deadline.
    if deadline < (now if now is not None else time.time()) + MIN_FUNDING_WINDOW:
        problems.append("deadline too close: funding must happen before the deadline")
    refund = TransactionEnvelope.from_xdr(refund_xdr, passphrase)
    refund_key = Signer.pre_auth_tx(refund.hash(), 2).signer_key.encoded_signer_key

    signers = {s["key"]: s["weight"] for s in acc["signers"] if s["weight"] > 0}
    if eid in signers:
        problems.append("master key weight is not 0")
    if sponsor in signers:
        problems.append("Xiaolee is a signer")
    if signers != {brand: 1, creator: 1, refund_key: 2}:
        problems.append(f"signer set is not exactly brand w1, creator w1, refund w2: {signers}")
    t = acc["thresholds"]
    if (t["low_threshold"], t["med_threshold"], t["high_threshold"]) != (2, 2, 2):
        problems.append(f"thresholds are not 2/2/2: {t}")
    if int(acc["sequence"]) + 1 != refund.transaction.sequence:
        problems.append("refund sequence no longer matches the account (refund would be dead)")
    lines = [b for b in acc["balances"] if b["asset_type"] != "native"]
    if (len(lines) != 1 or lines[0].get("asset_code") != asset.code
            or lines[0].get("asset_issuer") != asset.issuer
            or lines[0].get("is_authorized") is not True
            or Decimal(lines[0]["limit"]) != Decimal(amount)):
        problems.append("trustline is not exactly one authorized USDC line limited to the milestone amount")
    elif Decimal(lines[0]["balance"]) != 0:
        problems.append("escrow already holds funds")
    # Release and refund both end by closing the account. Any of these makes that fail, and the money stays locked.
    if acc.get("subentry_count") != 4:  # 1 USDC line + 3 signers
        problems.append("account has extra entries (an offer or a data entry)")
    if acc.get("flags", {}).get("auth_immutable") is not False:
        problems.append("account is immutable and cannot be closed")
    if acc.get("num_sponsoring") != 0:
        problems.append("account sponsors others and cannot be closed")
    return problems


def verify_escrow(server: Server, escrow_id: str, refund_xdr: str, brand: str, creator: str,
                  sponsor: str, asset: Asset, amount: str, deadline: int,
                  passphrase: str = TESTNET) -> List[str]:
    """Annex A step 3 check against live Horizon state. Empty list = safe to fund."""
    acc = server.accounts().account_id(escrow_id).call()
    return check_escrow_account(acc, refund_xdr, brand, creator, sponsor, asset, amount, deadline, passphrase)


# Pre-checks before Xiaolee submits anything. A tx that fails inside a ledger still charges the fee
# and consumes the source sequence; on an escrow that kills the pre-authorized refund.

def get_account(server: Server, account: str) -> Optional[dict]:
    try:
        return server.accounts().account_id(account).call()
    except NotFoundError:
        return None


def _line(server: Server, account: str, asset: Asset) -> Optional[dict]:
    acc = get_account(server, account)
    for b in acc["balances"] if acc else []:
        if (b.get("asset_code"), b.get("asset_issuer")) == (asset.code, asset.issuer) and b.get("is_authorized", True):
            return b
    return None


def can_receive(server: Server, account: str, asset: Asset, amount: str) -> bool:
    """The account exists and its trustline has room for `amount`."""
    b = _line(server, account, asset)
    return b is not None and (Decimal(b["limit"]) - Decimal(b["balance"])
                              - Decimal(b.get("buying_liabilities", "0"))) >= Decimal(amount)


def can_spend(server: Server, account: str, asset: Asset, amount: str) -> bool:
    """The account holds `amount` that is not committed to open offers."""
    b = _line(server, account, asset)
    return b is not None and (Decimal(b["balance"])
                              - Decimal(b.get("selling_liabilities", "0"))) >= Decimal(amount)


def balance(acc: dict, asset: Asset) -> Decimal:
    """What a Horizon account record holds of `asset`, even if it is frozen (unlike `_line`)."""
    return sum((Decimal(b["balance"]) for b in acc["balances"]
                if (b.get("asset_code"), b.get("asset_issuer")) == (asset.code, asset.issuer)), Decimal(0))


def is_closed(server: Server, account: str) -> bool:
    """Proof that the account was closed. "Not found" alone can come from a proxy or a server that is behind."""
    last = server.operations().for_account(account).order(desc=True).limit(1).call()["_embedded"]["records"]
    return bool(last) and last[0]["type"] == "account_merge" and last[0]["account"] == account


def refund_asset(refund_xdr: str, passphrase: str = TESTNET) -> Asset:
    """The asset an escrow was created with, whatever the current settings say."""
    return TransactionEnvelope.from_xdr(refund_xdr, passphrase).transaction.operations[0].asset


def tx_result(server: Server, tx_hash: str) -> Optional[Tuple[bool, str]]:
    """(successful, hash to show) of a transaction in a ledger; None if the network does not know it.
    Horizon also finds a fee-bumped transaction by its inner hash, whoever paid the fee."""
    try:
        tx = server.transactions().transaction(tx_hash).call()
    except NotFoundError:
        return None
    return tx["successful"], (tx.get("fee_bump_transaction") or tx)["hash"]


def _fund_tx(brand: str, sequence: int, escrow_id: str, asset: Asset, amount: str, max_time: int,
             passphrase: str) -> TransactionEnvelope:
    b = _builder(Account(brand, sequence - 1), passphrase).add_time_bounds(min_time=0, max_time=max_time)
    for op in fund_ops(escrow_id, asset, amount):
        b.append_operation(op)
    return b.build()


def build_fund_tx(server: Server, brand: str, escrow_id: str, asset: Asset, amount: str, deadline: int,
                  passphrase: str = TESTNET) -> TransactionEnvelope:
    """Unsigned tx for the brand to sign on its device. Never valid after the deadline."""
    sequence = server.load_account(brand).sequence + 1
    max_time = min(int(time.time()) + USER_TX_TIMEOUT, deadline)
    return _fund_tx(brand, sequence, escrow_id, asset, amount, max_time, passphrase)


def expected_fund_tx(signed_xdr: str, brand: str, escrow_id: str, asset: Asset, amount: str, deadline: int,
                     passphrase: str = TESTNET) -> Optional[TransactionEnvelope]:
    """The only fund tx we accept with the sequence and expiry of `signed_xdr`; the caller compares hashes.
    None if it never expires or expires too late: it could land after the deadline."""
    try:
        tx = TransactionEnvelope.from_xdr(signed_xdr, passphrase).transaction
        max_time = tx.preconditions.time_bounds.max_time
        if not 0 < max_time <= min(time.time() + USER_TX_TIMEOUT, deadline):
            return None
        return _fund_tx(brand, tx.sequence, escrow_id, asset, amount, max_time, passphrase)
    except Exception:  # not a transaction, no time bounds, impossible numbers
        return None


def build_release_tx(refund_xdr: str, escrow_id: str, creator: str, asset: Asset, amount: str,
                     deadline: int, passphrase: str = TESTNET) -> TransactionEnvelope:
    """Annex A step 4a, built offline and always the same, so brand and creator can sign at different times.
    It uses the refund's sequence (they exclude each other) and dies at the deadline, before the refund opens:
    a late release is refused before any ledger and burns nothing."""
    sequence = TransactionEnvelope.from_xdr(refund_xdr, passphrase).transaction.sequence
    b = _builder(Account(escrow_id, sequence - 1), passphrase).add_time_bounds(min_time=0, max_time=deadline)
    for op in close_ops(creator, asset, amount):
        b.append_operation(op)
    return b.build()


def signature_of(signed_xdr: str, expected: TransactionEnvelope, account: str) -> Optional[bytes]:
    """`account`'s valid signature if the envelope carries exactly the `expected` transaction, else None.
    The hash covers every field; hints prove nothing, so each signature is verified."""
    try:
        envelope = TransactionEnvelope.from_xdr(signed_xdr, expected.network_passphrase)
        if envelope.hash() != expected.hash():
            return None
    except Exception:  # any malformed input
        return None
    key = Keypair.from_public_key(account)
    for s in envelope.signatures:
        try:
            key.verify(expected.hash(), s.signature)
            return s.signature
        except BadSignatureError:
            continue
    return None


def with_signatures(tx: TransactionEnvelope, signatures: Dict[str, bytes]) -> TransactionEnvelope:
    """`tx` carrying only these signatures (account -> signature). An extra one would be tx_bad_auth_extra."""
    tx.signatures = [DecoratedSignature(Keypair.from_public_key(a).signature_hint(), sig)
                     for a, sig in signatures.items()]
    return tx


def matches(signed_xdr: str, source: str, ops: list, passphrase: str = TESTNET) -> bool:
    """True if the signed tx is exactly `ops` from `source`. Xiaolee fee-bumps nothing else."""
    try:
        tx = TransactionEnvelope.from_xdr(signed_xdr, passphrase).transaction
    except Exception:
        return False
    return tx.source.account_id == source and [o.to_xdr_object().to_xdr() for o in tx.operations] == [
        o.to_xdr_object().to_xdr() for o in ops
    ]


def submit(server: Server, bumped: FeeBumpTransactionEnvelope) -> str:
    # The SDK's memo check (SEP-29) reads a flag on the destination: a brand could set it and block its own
    # refund, and ours are personal wallets that need no memo.
    return server.submit_transaction(bumped, skip_memo_required_check=True)["hash"]


def submit_signed(server: Server, signed_xdr: str, sponsor: Keypair, passphrase: str = TESTNET) -> str:
    """Fee-bump and submit a user-signed tx (fund, release) or the pre-authorized refund."""
    return submit(server, fee_bump(TransactionEnvelope.from_xdr(signed_xdr, passphrase), sponsor, passphrase))


def submit_refund(server: Server, refund_xdr: str, sponsor: Keypair, passphrase: str = TESTNET) -> str:
    """Annex A step 4b: no signature needed; rejected by the network before the deadline."""
    return submit_signed(server, refund_xdr, sponsor, passphrase)
