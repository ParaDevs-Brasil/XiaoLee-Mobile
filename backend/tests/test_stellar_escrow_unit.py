"""
Offline tests for the escrow verifier (Annex A step 3) and the published refund
(step 4b). No network. Each mutation is one way a malicious or broken setup
could trap or steal funds; the verifier must flag all of them.
"""

import copy

import pytest
from stellar_sdk import Account, Asset, Keypair, TransactionBuilder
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
             "limit": "100.0000000", "balance": "0.0000000"},
            {"asset_type": "native", "balance": "0.0000000"},
        ],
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
         "limit": "100.0000000", "balance": "0.0000000"}),
    "no trustline": lambda a, c: a["balances"].pop(0),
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
    ops = se.close_ops(ctx["creator"], ctx["brand"], ctx["usd"], AMOUNT)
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
