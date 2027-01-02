"""
Stellar Testnet battery for the native milestone escrow (Instawards D1).
Hits the real Testnet (friendbot + Horizon), so it is opt-in:

    RUN_STELLAR_TESTNET=1 pytest tests/test_stellar_escrow_testnet.py -v -s -p no:cacheprovider --no-cov

Throwaway accounts and a test asset (USDC code, random issuer) issued by a random key. Every
attack must be rejected by the network itself, not by our code. Printed lines
(escrow ids, hashes) are the evidence for the test report.
"""

import os
import time

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

import httpx
import pytest
from stellar_sdk import Asset, Keypair, Server, TransactionBuilder
from stellar_sdk.exceptions import BadRequestError, ConnectionError as StellarConnectionError, NotFoundError

from server.integrations import stellar_escrow as se

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("RUN_STELLAR_TESTNET") != "1", reason="needs RUN_STELLAR_TESTNET=1"),
]

NET = se.TESTNET
AMOUNT = "100"


def _codes(e: BadRequestError) -> str:
    return str((e.extras or {}).get("result_codes"))


def _rejected(name, fn, code=None):
    with pytest.raises(BadRequestError) as ei:
        fn()
    got = _codes(ei.value)
    assert code is None or code in got, f"{name}: {got}"
    print(f"REJECTED  {name}: {got}")


def _acc(server, pk):
    return server.accounts().account_id(pk).call()


def _bal(server, pk, code="USDC"):
    for b in _acc(server, pk)["balances"]:
        if (code == "XLM" and b["asset_type"] == "native") or b.get("asset_code") == code:
            return b["balance"]


@pytest.fixture(scope="module")
def env():
    server = Server("https://horizon-testnet.stellar.org")
    sponsor, brand, creator, issuer, outsider = (Keypair.random() for _ in range(5))
    for kp in (sponsor, brand, creator, issuer, outsider):
        httpx.get("https://friendbot.stellar.org", params={"addr": kp.public_key}, timeout=60).raise_for_status()
    usd = Asset("USDC", issuer.public_key)
    for kp in (brand, creator):
        tx = (TransactionBuilder(server.load_account(kp.public_key), NET, 100)
              .append_change_trust_op(asset=usd).set_timeout(60).build())
        tx.sign(kp)
        server.submit_transaction(tx)
    tx = (TransactionBuilder(server.load_account(issuer.public_key), NET, 100)
          .append_payment_op(brand.public_key, usd, "1000").set_timeout(60).build())
    tx.sign(issuer)
    server.submit_transaction(tx)
    print(f"\nsponsor={sponsor.public_key} brand={brand.public_key} creator={creator.public_key}")
    return dict(server=server, sponsor=sponsor, brand=brand, creator=creator, outsider=outsider, usd=usd)


def _setup(env, deadline_secs):
    s, escrow_kp = env, Keypair.random()
    deadline = int(time.time()) + deadline_secs
    setup = se.create_escrow(s["server"], s["sponsor"], s["brand"].public_key, s["creator"].public_key,
                             s["usd"], AMOUNT, deadline, escrow=escrow_kp)
    print(f"escrow={setup.escrow_id} setup={setup.setup_hashes} refund_hash={setup.refund_hash}")
    assert se.verify_escrow(s["server"], setup.escrow_id, setup.refund_xdr, s["brand"].public_key,
                            s["creator"].public_key, s["sponsor"].public_key, s["usd"], AMOUNT, deadline) == []
    acc = _acc(s["server"], setup.escrow_id)
    assert _bal(s["server"], setup.escrow_id, "XLM") == "0.0000000"
    assert acc["num_sponsored"] > 0 and acc["sponsor"] == s["sponsor"].public_key
    fund = se.build_fund_tx(s["server"], s["brand"].public_key, setup.escrow_id, s["usd"], AMOUNT, deadline)
    fund.sign(s["brand"])
    print(f"fund={se.submit_signed(s['server'], fund.to_xdr(), s['sponsor'])}")
    assert _bal(s["server"], setup.escrow_id) == "100.0000000"
    return setup, escrow_kp


def _escrow_tx(env, eid, *ops):
    b = TransactionBuilder(env["server"].load_account(eid), NET, 100)
    for op in ops:
        b = op(b)
    return b.set_timeout(60).build()


def _release(env, setup):
    return se.build_release_tx(setup.refund_xdr, setup.escrow_id, env["creator"].public_key,
                               env["usd"], AMOUNT, setup.deadline)


def _try(env, tx, *signers):
    for kp in signers:
        tx.sign(kp)
    return se.submit_signed(env["server"], tx.to_xdr(), env["sponsor"])


def test_release_path_and_every_unauthorized_attempt(env):
    s = env
    server, sponsor, brand, creator, outsider, usd = (
        s["server"], s["sponsor"], s["brand"], s["creator"], s["outsider"], s["usd"])
    xlm_before = {k: _bal(server, s[k].public_key, "XLM") for k in ("brand", "creator")}
    setup, escrow_kp = _setup(env, 3600)
    eid = setup.escrow_id

    def pay_to(dest):
        return lambda b: b.append_payment_op(dest, usd, AMOUNT)

    _rejected("extra deposit of 1 USDC", lambda: _try(
        env, se.build_fund_tx(server, brand.public_key, eid, usd, "1", setup.deadline), brand), "op_line_full")

    for name, signers, dest in [
        ("Xiaolee (sponsor) alone takes funds", [sponsor], sponsor.public_key),
        ("escrow's old master key takes funds", [escrow_kp], outsider.public_key),
        ("brand alone takes funds back", [brand], brand.public_key),
        ("creator alone takes funds", [creator], creator.public_key),
        ("Xiaolee + brand together", [sponsor, brand], brand.public_key),
        ("Xiaolee + creator together", [sponsor, creator], creator.public_key),
        ("outsider", [outsider], outsider.public_key),
    ]:
        _rejected(name, lambda: _try(env, _escrow_tx(env, eid, pay_to(dest)), *signers), "tx_bad_auth")

    for who in (brand, creator, sponsor):
        _rejected(f"bump sequence to kill the refund, signed by {'brand creator sponsor'.split()[[brand, creator, sponsor].index(who)]}",
                  lambda: _try(env, _escrow_tx(env, eid, lambda b: b.append_bump_sequence_op(0)), who), "tx_bad_auth")

    _rejected("brand alone removes creator as signer", lambda: _try(env, _escrow_tx(
        env, eid, lambda b: b.append_ed25519_public_key_signer(creator.public_key, 0)), brand), "tx_bad_auth")
    _rejected("brand alone raises its own weight to 2", lambda: _try(env, _escrow_tx(
        env, eid, lambda b: b.append_ed25519_public_key_signer(brand.public_key, 2)), brand), "tx_bad_auth")
    _rejected("creator alone lowers thresholds", lambda: _try(env, _escrow_tx(
        env, eid, lambda b: b.append_set_options_op(low_threshold=1, med_threshold=1, high_threshold=1)),
        creator), "tx_bad_auth")
    _rejected("creator alone merges the account to itself", lambda: _try(env, _escrow_tx(
        env, eid, lambda b: b.append_account_merge_op(creator.public_key)), creator), "tx_bad_auth")

    tampered = se.build_refund_tx(eid, int(_acc(server, eid)["sequence"]), outsider.public_key, usd,
                                  AMOUNT, int(time.time()) - 60)
    _rejected("tampered refund (pays outsider, deadline already passed)",
              lambda: se.submit_refund(server, tampered.to_xdr(), sponsor), "tx_bad_auth")
    _rejected("real refund before the deadline", lambda: se.submit_refund(server, setup.refund_xdr, sponsor),
              "tx_too_early")
    assert _bal(server, eid) == "100.0000000"

    rel = _release(env, setup)
    print(f"RELEASE   brand+creator: {_try(env, rel, brand, creator)}")
    assert _bal(server, creator.public_key) == "100.0000000"
    with pytest.raises(NotFoundError):
        _acc(server, eid)  # escrow closed
    with pytest.raises(BadRequestError):
        se.submit_refund(server, setup.refund_xdr, sponsor)
    print("REJECTED  refund after release (account closed)")

    # fee-bump + sponsorship: users spent no XLM at all
    assert {k: _bal(server, s[k].public_key, "XLM") for k in ("brand", "creator")} == xlm_before


def test_refund_path_after_deadline(env, monkeypatch):
    monkeypatch.setattr(se, "MIN_FUNDING_WINDOW", 5)  # short deadline so the test waits seconds, not minutes
    s = env
    server, sponsor, brand, creator, usd = s["server"], s["sponsor"], s["brand"], s["creator"], s["usd"]
    before = _bal(server, brand.public_key)
    setup, _ = _setup(env, 45)
    rel = _release(env, setup)
    rel.sign(brand)
    rel.sign(creator)
    time.sleep(max(0, setup.deadline + 10 - time.time()))
    seq = int(_acc(server, setup.escrow_id)["sequence"])
    _rejected("release after the deadline (signed by both)",
              lambda: se.submit_signed(server, rel.to_xdr(), sponsor), "tx_too_late")
    assert int(_acc(server, setup.escrow_id)["sequence"]) == seq  # refused before the ledger: the refund still works
    print(f"REFUND    no signatures, submitted by Xiaolee: {se.submit_refund(server, setup.refund_xdr, sponsor)}")
    assert _bal(server, brand.public_key) == before
    _rejected("release after refund (already signed by both)",
              lambda: se.submit_signed(server, rel.to_xdr(), sponsor))
    assert _acc(server, sponsor.public_key)["num_sponsoring"] == 0  # all reserves back to Xiaolee


# ── Why the API and the refund job pre-check accounts (network behaviour) ───────────────────

def test_release_that_fails_on_chain_kills_the_refund(env, monkeypatch):
    """A tx that fails inside a ledger still consumes the escrow sequence, which the
    pre-authorized refund depends on. This is what `release_blocker` prevents."""
    monkeypatch.setattr(se, "MIN_FUNDING_WINDOW", 5)
    server, sponsor, brand, usd = env["server"], env["sponsor"], env["brand"], env["usd"]
    creator = Keypair.random()  # exists, but has no USDC trustline
    httpx.get("https://friendbot.stellar.org", params={"addr": creator.public_key}, timeout=60).raise_for_status()
    setup, _ = _setup(dict(env, creator=creator), 60)
    eid = setup.escrow_id
    # the pre-checks, against real Horizon records
    assert not se.can_receive(server, creator.public_key, usd, AMOUNT)  # no trustline
    assert se.can_receive(server, env["creator"].public_key, usd, AMOUNT)
    assert se.can_receive(server, brand.public_key, usd, AMOUNT) and se.can_spend(server, brand.public_key, usd, AMOUNT)
    assert not se.can_spend(server, brand.public_key, usd, "100000")
    assert se.get_account(server, Keypair.random().public_key) is None

    seq = int(_acc(server, eid)["sequence"])
    rel = _release(dict(env, creator=creator), setup)
    rel.sign(brand)
    rel.sign(creator)
    print(f"FAILED    release without trustline: {se.fee_bump(rel, sponsor, NET).hash_hex()}")
    _rejected("release to a creator without trustline",
              lambda: se.submit_signed(server, rel.to_xdr(), sponsor), "op_no_trust")
    assert int(_acc(server, eid)["sequence"]) == seq + 1  # consumed although it failed

    time.sleep(max(0, setup.deadline + 10 - time.time()))
    _rejected("refund after a failed release", lambda: se.submit_refund(server, setup.refund_xdr, sponsor),
              "tx_bad_seq")
    assert _bal(server, eid) == "100.0000000"  # money only leaves if brand and creator sign again


# ── End to end through the API (real Testnet, real signing, nothing faked) ──────────────────

@pytest.mark.asyncio
async def test_api_end_to_end(env, db_session, monkeypatch):
    import dataclasses
    import importlib
    from datetime import datetime as dt, timedelta

    from fastapi.testclient import TestClient
    from stellar_sdk import TransactionEnvelope

    from database.database import get_db_session
    from database.models import User, WebSession

    s = env
    app_module = importlib.import_module("server.app")
    routes = importlib.import_module("server.stellar_escrow_routes")

    async def _override():
        yield db_session
    app_module.app.dependency_overrides[get_db_session] = _override
    monkeypatch.setattr(routes, "settings", dataclasses.replace(
        routes.settings, stellar_escrow_enabled=True, stellar_escrow_sponsor_secret=s["sponsor"].secret,
        stellar_network="testnet", stellar_escrow_usdc_issuer=s["usd"].issuer))
    monkeypatch.setattr(routes, "MIN_DEADLINE_S", 20)
    monkeypatch.setattr(se, "MIN_FUNDING_WINDOW", 5)
    client = TestClient(app_module.app)

    async def login(name, kp):
        db_session.add(User(twitter_user_id=f"privy_{name}", twitter_handle=name, stellar_wallet=kp.public_key))
        db_session.add(WebSession(session_id=f"privy_session_{name}", twitter_user_id=f"privy_{name}",
                                  expires_at=dt.utcnow() + timedelta(days=1)))
        await db_session.commit()
        return {"Authorization": f"Bearer privy_session_{name}"}

    hb, hc = await login("e2e_brand", s["brand"]), await login("e2e_creator", s["creator"])

    def sign(xdr, *kps):
        env_ = TransactionEnvelope.from_xdr(xdr, NET)
        for kp in kps:
            env_.sign(kp)
        return env_.to_xdr()

    def create(deadline_in):
        r = client.post("/v1/stellar/escrows", headers=hb, json={
            "creator_account": s["creator"].public_key, "amount": AMOUNT, "deadline": int(time.time()) + deadline_in})
        assert r.status_code == 201, r.text
        return r.json()["escrow_account"]

    def do(eid, action, headers, *kps):
        r = client.post(f"/v1/stellar/escrows/{eid}/tx", headers=headers, json={"action": action})
        assert r.status_code == 200, r.text
        r = client.post(f"/v1/stellar/escrows/{eid}/submit", headers=headers,
                        json={"action": action, "signed_xdr": sign(r.json()["unsigned_xdr"], *kps)})
        assert r.status_code == 200, r.text
        return r.json()

    def refused(eid, action, headers, status, code):
        r = client.post(f"/v1/stellar/escrows/{eid}/tx", headers=headers, json={"action": action})
        assert (r.status_code, r.json()["detail"]["error"]) == (status, code), r.text
        print(f"API refuses {action}: {code}")

    try:
        # release: the brand funds and later approves on its phone; the creator releases on another one
        eid = create(3600)
        print(f"API escrow (release) {eid}")
        assert do(eid, "fund", hb, s["brand"])["status"] == "funded"
        assert _bal(s["server"], eid) == "100.0000000"
        print(f"API fund {client.get(f'/v1/stellar/escrows/{eid}').json()['fund_tx_hash']}")
        creator_before = float(_bal(s["server"], s["creator"].public_key))
        refused(eid, "release", hc, 409, "not_approved")
        refused(eid, "approve", hc, 404, "not_found")
        seq = _acc(s["server"], eid)["sequence"]
        assert do(eid, "approve", hb, s["brand"])["approved"]
        assert _acc(s["server"], eid)["sequence"] == seq and _bal(s["server"], eid) == "100.0000000"  # nothing sent
        time.sleep(65)  # longer than the old 60 s window: two people do not sign at the same time
        v = do(eid, "release", hc, s["creator"])
        print(f"API release {v['close_tx_hash']}")
        assert v["status"] == "released"
        assert float(_bal(s["server"], s["creator"].public_key)) == creator_before + 100

        # the real lookup, by the fee-bump hash and by the hash both people signed
        row = await routes._get(db_session, eid)
        for h in (v["close_tx_hash"], routes._release_tx(row).hash_hex()):
            assert se.tx_result(s["server"], h) == (True, v["close_tx_hash"])
        assert se.tx_result(s["server"], row.refund_hash) is None

        # lost answers: the network confirms, our side never hears about it
        real = se.submit

        def lost(server, bumped):
            real(server, bumped)
            raise StellarConnectionError("read timed out")
        down = lambda *a: (_ for _ in ()).throw(StellarConnectionError("down"))  # noqa: E731
        eid3 = create(3600)
        print(f"API escrow (lost answers) {eid3}")
        for action, headers, kp, after in (("fund", hb, s["brand"], "funded"), ("release", hc, s["creator"], "released")):
            if action == "release":
                do(eid3, "approve", hb, s["brand"])
            xdr = client.post(f"/v1/stellar/escrows/{eid3}/tx", headers=headers, json={"action": action}).json()["unsigned_xdr"]
            body = {"action": action, "signed_xdr": sign(xdr, kp)}
            with monkeypatch.context() as m:
                m.setattr(se, "submit", lost)
                m.setattr(se, "tx_result", down)
                r = client.post(f"/v1/stellar/escrows/{eid3}/submit", headers=headers, json=body)
            assert (r.status_code, r.json()["detail"]["error"]) == (503, "pending"), r.text
            if action == "fund":  # settled by the job
                await routes.refund_due(db_session, s["server"], s["sponsor"])
            else:                 # settled by the retry of the app
                r = client.post(f"/v1/stellar/escrows/{eid3}/submit", headers=headers, json=body)
                assert r.status_code == 200, r.text
            pub = client.get(f"/v1/stellar/escrows/{eid3}").json()
            tx_hash = pub["fund_tx_hash" if action == "fund" else "close_tx_hash"]
            print(f"API lost {action} recovered {tx_hash}")
            assert pub["status"] == after and se.tx_result(s["server"], tx_hash) == (True, tx_hash)

        # refund: funded escrow past its deadline is refunded by the job, with no signatures
        eid2 = create(25)
        print(f"API escrow (refund) {eid2}")
        do(eid2, "fund", hb, s["brand"])
        brand_before = float(_bal(s["server"], s["brand"].public_key))
        time.sleep(30)
        assert await routes.refund_due(db_session, s["server"], s["sponsor"]) == 1
        pub = client.get(f"/v1/stellar/escrows/{eid2}").json()
        print(f"API refund {pub['close_tx_hash']}")
        assert pub["status"] == "refunded"
        assert float(_bal(s["server"], s["brand"].public_key)) == brand_before + 100
    finally:
        app_module.app.dependency_overrides.pop(get_db_session, None)
