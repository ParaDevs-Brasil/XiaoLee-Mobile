"""
Offline tests for the escrow verifier (Annex A step 3) and the published refund
(step 4b). No network. Each mutation is one way a malicious or broken setup
could trap or steal funds; the verifier must flag all of them.
"""

import copy
import time

import pytest
from types import SimpleNamespace
from stellar_sdk import Account, Asset, Keypair, Server, TransactionBuilder, TransactionEnvelope
from stellar_sdk.exceptions import NotFoundError
from stellar_sdk.signer import Signer

from server.integrations import stellar_escrow as se

NET = se.TESTNET
AMOUNT = "100"
DEADLINE = 1_900_000_000
SEQ = 123456789


@pytest.fixture
def ctx():
    brand, creator, sponsor, escrow, issuer, other = (Keypair.random().public_key for _ in range(6))
    usd = Asset("USDC", issuer)
    refund = se.build_refund_tx(escrow, SEQ, brand, usd, AMOUNT, DEADLINE)
    refund_key = Signer.pre_auth_tx(refund.hash(), 2).signer_key.encoded_signer_key
    acc = {
        "account_id": escrow,
        "sequence": str(SEQ),
        "signers": [
            {"key": brand, "weight": 1},
            {"key": creator, "weight": 1},
            {"key": refund_key, "weight": 2},
            {"key": escrow, "weight": 0},
        ],
        "thresholds": {"low_threshold": 2, "med_threshold": 2, "high_threshold": 2},
        "balances": [
            {"asset_type": "credit_alphanum4", "asset_code": "USDC", "asset_issuer": issuer,
             "limit": "100.0000000", "balance": "0.0000000", "is_authorized": True},
            {"asset_type": "native", "balance": "0.0000000"},
        ],
        "subentry_count": 4,
        "flags": {"auth_required": False, "auth_revocable": False, "auth_immutable": False},
        "num_sponsoring": 0,
    }
    return dict(brand=brand, creator=creator, sponsor=sponsor, escrow=escrow, usd=usd, other=other,
                refund_xdr=refund.to_xdr(), acc=acc)


def check(c, acc=None, refund_xdr=None):
    return se.check_escrow_account(acc or c["acc"], refund_xdr or c["refund_xdr"], c["brand"], c["creator"],
                                   c["sponsor"], c["usd"], AMOUNT, DEADLINE)


def test_valid_escrow_passes(ctx):
    assert check(ctx) == []


def _mut(ctx, fn):
    acc = copy.deepcopy(ctx["acc"])
    fn(acc, ctx)
    return check(ctx, acc=acc)


ACCOUNT_MUTATIONS = {
    "master key still active": lambda a, c: a["signers"][3].update(weight=1),
    "xiaolee is a signer": lambda a, c: a["signers"].append({"key": c["sponsor"], "weight": 1}),
    "extra unknown signer": lambda a, c: a["signers"].append({"key": c["other"], "weight": 1}),
    "brand weight 2 (brand alone could move)": lambda a, c: a["signers"][0].update(weight=2),
    "creator missing": lambda a, c: a["signers"].pop(1),
    "refund signer missing": lambda a, c: a["signers"].pop(2),
    "low threshold 1 (single party bumps seq, kills refund)":
        lambda a, c: a["thresholds"].update(low_threshold=1),
    "med threshold 1": lambda a, c: a["thresholds"].update(med_threshold=1),
    "sequence moved (refund dead)": lambda a, c: a.update(sequence=str(SEQ + 1)),
    "trustline limit above amount": lambda a, c: a["balances"][0].update(limit="101.0000000"),
    "trustline wrong issuer": lambda a, c: a["balances"][0].update(asset_issuer=c["other"]),
    "second trustline": lambda a, c: a["balances"].append(
        {"asset_type": "credit_alphanum4", "asset_code": "EURC", "asset_issuer": c["other"],
         "limit": "100.0000000", "balance": "0.0000000", "is_authorized": True}),
    "no trustline": lambda a, c: a["balances"].pop(0),
    "extra entry (offer or data, blocks the closing)": lambda a, c: a.update(subentry_count=5),
    "immutable (blocks the closing)": lambda a, c: a["flags"].update(auth_immutable=True),
    "sponsors others (blocks the closing)": lambda a, c: a.update(num_sponsoring=1),
    "trustline frozen": lambda a, c: a["balances"][0].update(is_authorized=False),
    "already funded": lambda a, c: a["balances"][0].update(balance="100.0000000"),
}


@pytest.mark.parametrize("name", ACCOUNT_MUTATIONS)
def test_verifier_rejects_bad_account(ctx, name):
    assert _mut(ctx, ACCOUNT_MUTATIONS[name]), name


def _refund(ctx, **over):
    p = dict(escrow=ctx["escrow"], seq=SEQ, dest=ctx["brand"], merge=ctx["brand"], amount=AMOUNT,
             min_time=DEADLINE, max_time=0, merge_op=True, op_source=None)
    p.update(over)
    b = (TransactionBuilder(Account(p["escrow"], p["seq"]), NET, 100)
         .add_time_bounds(p["min_time"], p["max_time"])
         .append_payment_op(p["dest"], ctx["usd"], p["amount"], source=p["op_source"])
         .append_change_trust_op(ctx["usd"], limit="0"))
    if p["merge_op"]:
        b = b.append_account_merge_op(p["merge"])
    return b.build()


REFUND_MUTATIONS = {
    "pays someone else": dict(dest="other"),
    "merges to someone else": dict(merge="other"),
    "smaller amount": dict(amount="99"),
    "no account merge": dict(merge_op=False),
    "earlier deadline": dict(min_time=DEADLINE - 1),
    "has an expiry": dict(max_time=DEADLINE + 3600),
    "op with foreign source": dict(op_source="other"),
}


@pytest.mark.parametrize("name", REFUND_MUTATIONS)
def test_verifier_rejects_bad_refund(ctx, name):
    over = {k: (ctx["other"] if v == "other" else v) for k, v in REFUND_MUTATIONS[name].items()}
    bad = _refund(ctx, **over)
    # signer set points at the bad refund, so only the content check can catch it
    acc = copy.deepcopy(ctx["acc"])
    acc["signers"][2]["key"] = Signer.pre_auth_tx(bad.hash(), 2).signer_key.encoded_signer_key
    assert check(ctx, acc=acc, refund_xdr=bad.to_xdr()), name


def test_published_refund_must_match_signer_hash(ctx):
    # a correct-looking refund that is not the one registered as signer
    other_valid = _refund(ctx, seq=SEQ).to_xdr()
    acc = copy.deepcopy(ctx["acc"])
    acc["signers"][2]["key"] = Signer.pre_auth_tx(b"\x01" * 32, 2).signer_key.encoded_signer_key
    assert check(ctx, acc=acc, refund_xdr=other_valid)


def test_refund_from_other_account_rejected(ctx):
    assert se.check_refund_tx(_refund(ctx, escrow=ctx["other"]).to_xdr(), ctx["escrow"], ctx["brand"],
                              ctx["usd"], AMOUNT, DEADLINE)


@pytest.mark.parametrize("brand,creator,amount", [("same", "same", "100"), ("b", "sponsor", "100"), ("b", "c", "0")])
def test_create_rejects_bad_inputs(ctx, brand, creator, amount):
    sponsor = Keypair.random()
    keys = {"same": ctx["brand"], "b": ctx["brand"], "c": ctx["creator"], "sponsor": sponsor.public_key}
    with pytest.raises(ValueError):
        se.create_escrow(None, sponsor, keys[brand], keys[creator], ctx["usd"], amount, DEADLINE)


@pytest.mark.parametrize("seconds_left,ok", [(se.MIN_FUNDING_WINDOW + 60, True), (se.MIN_FUNDING_WINDOW - 1, False),
                                             (0, False), (-3600, False)])
def test_funding_refused_close_to_or_after_deadline(ctx, seconds_left, ok):
    # a refund submitted on an empty escrow after the deadline fails and burns its sequence
    problems = se.check_escrow_account(ctx["acc"], ctx["refund_xdr"], ctx["brand"], ctx["creator"], ctx["sponsor"],
                                       ctx["usd"], AMOUNT, DEADLINE, now=DEADLINE - seconds_left)
    assert (problems == []) is ok, problems


def test_matches_accepts_only_the_exact_tx(ctx):
    ops = se.close_ops(ctx["creator"], ctx["usd"], AMOUNT)
    good = TransactionBuilder(Account(ctx["escrow"], 1), NET, 100)
    for op in ops:
        good.append_operation(op)
    assert se.matches(good.set_timeout(60).build().to_xdr(), ctx["escrow"], ops)
    assert not se.matches("garbage", ctx["escrow"], ops)
    assert not se.matches(ctx["refund_xdr"], ctx["escrow"], ops)  # refund pays brand, not creator


# ── pre-checks before submitting (Horizon account records faked) ────────────

class _Accounts:
    def __init__(self, balances):
        self.balances = balances

    def accounts(self):
        return self

    def account_id(self, _):
        return self

    def call(self):
        if self.balances is None:
            raise NotFoundError(type("R", (), {"status_code": 404, "text": "", "json": lambda s=None: {}})())
        return {"balances": self.balances}


_USD = Asset("USDC", Keypair.random().public_key)


def _usd_line(**over):
    return {"asset_code": "USDC", "asset_issuer": _USD.issuer, "balance": "150", "limit": "1000",
            "buying_liabilities": "0", "selling_liabilities": "0", **over}


@pytest.mark.parametrize("balances,receive,spend", [
    ([_usd_line()], True, True),
    ([_usd_line(balance="99.9999999")], True, False),
    ([_usd_line(selling_liabilities="60")], True, False),
    ([_usd_line(limit="249")], False, True),
    ([_usd_line(buying_liabilities="800")], False, True),
    ([_usd_line(is_authorized=False)], False, False),
    ([_usd_line(asset_issuer=Keypair.random().public_key)], False, False),
    ([{"asset_type": "native", "balance": "5000"}], False, False),
    (None, False, False),  # account does not exist
])
def test_can_receive_and_can_spend(balances, receive, spend):
    server = _Accounts(balances)
    assert se.can_receive(server, "G", _USD, "100") is receive
    assert se.can_spend(server, "G", _USD, "100") is spend


@pytest.mark.parametrize("balances,held", [
    ([_usd_line(balance="100.0000000"), {"asset_type": "native", "balance": "5"}], "100"),
    ([_usd_line(balance="100.0000000", is_authorized=False)], "100"),  # frozen is not "never funded"
    ([_usd_line(asset_issuer=Keypair.random().public_key)], "0"),
])
def test_balance(balances, held):
    assert se.balance({"balances": balances}, _USD) == se.Decimal(held)


# ── transactions signed by people ────────────────────────────────────────────

def _release(c, **over):
    p = dict(refund_xdr=c["refund_xdr"], escrow_id=c["escrow"], creator=c["creator"],
             asset=c["usd"], amount=AMOUNT, deadline=DEADLINE)
    return se.build_release_tx(**{**p, **over})


def test_release_is_deterministic_and_excludes_the_refund(ctx):
    release, refund = _release(ctx), TransactionEnvelope.from_xdr(ctx["refund_xdr"], NET).transaction
    tx = release.transaction
    assert release.hash() == _release(ctx).hash()
    assert (tx.source.account_id, tx.sequence, tx.fee) == (ctx["escrow"], refund.sequence, 300)
    bounds = tx.preconditions.time_bounds
    assert (bounds.min_time, bounds.max_time) == (0, DEADLINE)  # the refund opens at DEADLINE
    assert refund.preconditions.time_bounds.min_time == DEADLINE
    assert se.matches(release.to_xdr(), ctx["escrow"], se.close_ops(ctx["creator"], ctx["usd"], AMOUNT))


def test_the_brand_account_has_no_part_in_the_release(ctx):
    """Or the brand could undo its approval by closing its own account."""
    assert ctx["brand"] not in [getattr(op.destination, "account_id", None)
                                for op in _release(ctx).transaction.operations if hasattr(op, "destination")]


def test_setup_leaves_no_gap_for_brand_and_creator():
    """They weigh 2 together and may be one person: until the lock, only the escrow key can act."""
    sponsor, brand, creator, escrow = (Keypair.random() for _ in range(4))
    sent = []

    class FakeServer:
        def load_account(self, account):
            return Account(account, SEQ)

        def submit_transaction(self, bumped):
            sent.append(bumped.transaction.inner_transaction_envelope.transaction.operations)
            return {"hash": "h"}

    se.create_escrow(FakeServer(), sponsor, brand.public_key, creator.public_key, _USD, "1", DEADLINE, escrow=escrow)
    step = [next(op for op in ops if getattr(op, "low_threshold", None)) for ops in sent]
    got = [(o.master_weight, o.low_threshold, o.med_threshold, o.high_threshold) for o in step]
    assert got == [(3, 3, 3, 3), (0, 2, 2, 2)]


@pytest.mark.parametrize("records,closed", [
    ([{"type": "account_merge", "account": "GE"}], True),
    ([{"type": "account_merge", "account": "GOTHER"}], False),  # another account closed into it
    ([{"type": "payment"}], False), ([], False),
])
def test_is_closed(records, closed):
    calls = SimpleNamespace(call=lambda: {"_embedded": {"records": records}})
    calls.for_account = calls.order = calls.limit = lambda *a, **k: calls
    assert se.is_closed(SimpleNamespace(operations=lambda: calls), "GE") is closed


def test_release_golden_vector():
    """Fixed inputs, fixed hashes, computed separately with the JavaScript SDK the app uses: both sides must
    build the same transaction or nobody can sign."""
    escrow, brand, creator, issuer = (Keypair.from_raw_ed25519_seed(bytes([i]) * 32).public_key for i in (1, 2, 3, 4))
    usd = Asset("USDC", issuer)
    refund = se.build_refund_tx(escrow, SEQ, brand, usd, "12.5", DEADLINE)
    release = se.build_release_tx(refund.to_xdr(), escrow, creator, usd, "12.5", DEADLINE)
    assert release.hash_hex() == "fcd3f6438437ee7a225c64779395b0fe96f1b9371dc6beeac939b7fececbad68"
    assert refund.hash_hex() == "d59a5877b391abe316e083cf4d4f7ec3b2922fe28309d22790082f8a70a42c11"


def test_signature_of_keeps_only_a_valid_signature_over_the_expected_tx(ctx):
    brand, creator = Keypair.random(), Keypair.random()
    c = {**ctx, "brand": brand.public_key, "creator": creator.public_key}
    expected, tx = _release(c), _release(c)
    assert se.signature_of(tx.to_xdr(), expected, brand.public_key) is None
    tx.sign(creator)
    tx.signatures[0].signature_hint = brand.signature_hint()  # hints prove nothing
    assert se.signature_of(tx.to_xdr(), expected, brand.public_key) is None
    tx.sign(brand)
    signature = se.signature_of(tx.to_xdr(), expected, brand.public_key)
    assert signature == brand.sign(expected.hash())
    other = _release(c, amount="99")
    other.sign(brand)
    assert se.signature_of(other.to_xdr(), expected, brand.public_key) is None  # valid, but of another tx
    tx.transaction.sequence += 1  # changed after signing: the signature is still valid over `expected`
    assert se.signature_of(tx.to_xdr(), expected, brand.public_key) is None
    out = se.with_signatures(expected, {brand.public_key: signature})
    assert [(s.signature_hint, s.signature) for s in out.signatures] == [(brand.signature_hint(), signature)]


def test_fund_tx_gives_people_five_minutes(ctx, monkeypatch):
    monkeypatch.setattr(Server, "load_account", lambda self, a: Account(a, SEQ))
    tx = se.build_fund_tx(Server(), ctx["brand"], ctx["escrow"], ctx["usd"], AMOUNT, DEADLINE)
    assert tx.transaction.sequence == SEQ + 1
    assert 295 <= tx.transaction.preconditions.time_bounds.max_time - time.time() <= 300
    assert se.expected_fund_tx(tx.to_xdr(), ctx["brand"], ctx["escrow"], ctx["usd"], AMOUNT, DEADLINE).hash() == tx.hash()
    assert se.expected_fund_tx("garbage", ctx["brand"], ctx["escrow"], ctx["usd"], AMOUNT, DEADLINE) is None


def test_fund_tx_is_never_valid_after_the_deadline(ctx, monkeypatch):
    monkeypatch.setattr(Server, "load_account", lambda self, a: Account(a, SEQ))
    args = (ctx["brand"], ctx["escrow"], ctx["usd"], AMOUNT)
    deadline = int(time.time()) + 100
    tx = se.build_fund_tx(Server(), *args, deadline)
    assert tx.transaction.preconditions.time_bounds.max_time == deadline
    assert se.expected_fund_tx(tx.to_xdr(), *args, deadline).hash() == tx.hash()
    assert se.expected_fund_tx(tx.to_xdr(), *args, deadline - 1) is None


class _Transactions:
    def __init__(self, record):
        self.record = record

    def transactions(self):
        return self

    def transaction(self, _):
        return self

    def call(self):
        if self.record is None:
            raise NotFoundError(type("R", (), {"status_code": 404, "text": "", "json": lambda s=None: {}})())
        return self.record


@pytest.mark.parametrize("record,expected", [
    (None, None),
    ({"hash": "inner", "successful": True, "fee_bump_transaction": {"hash": "outer"}}, (True, "outer")),
    ({"hash": "plain", "successful": True}, (True, "plain")),  # someone sent the refund without a fee-bump
    ({"hash": "x", "successful": False}, (False, "x")),
])
def test_tx_result(record, expected):
    assert se.tx_result(_Transactions(record), "x") == expected


def test_submit_skips_the_memo_check():
    """The flag is set by the destination: a brand could block its own refund (and every later one)."""
    class S:
        def submit_transaction(self, tx, skip_memo_required_check=False):
            assert skip_memo_required_check
            return {"hash": "h"}
    assert se.submit(S(), None) == "h"
