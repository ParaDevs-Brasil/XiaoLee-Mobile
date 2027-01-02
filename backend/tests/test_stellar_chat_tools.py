"""
test_stellar_chat_tools.py — chat tools for reserved payments.

Rules these tests lock:
- the wallet is the in-app wallet of the verified session, never a tool argument or message text;
- another user's payment cannot be read or prepared; a caller without a wallet gets nothing;
- the unsigned XDR goes to the app in `execution`, never to the model;
- with the feature off, or outside the app, the chat is exactly as before.
"""
from __future__ import annotations

import dataclasses
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

os.environ.setdefault("JWT_SECRET", "route-test-jwt-secret-32-chars-ok")
os.environ.setdefault("ENCRYPTION_KEY", "route-test-encryption-key-xxxxxx")

import database.database as dbmod
from server import stellar_chat_tools, stellar_escrow_routes
from server.caller_trust import app_stellar_wallet
from server.orchestration import service as service_module

MINE, OTHER, THIRD = ("G" + c * 55 for c in "ABC")
XDR = "AAAAunsignedxdr"
SOON = datetime.now(timezone.utc) + timedelta(days=3)
PAST = datetime.now(timezone.utc) - timedelta(days=1)


def payment(account="E1", brand=MINE, creator=OTHER, amount="10", status="funded", approved=False, deadline=SOON):
    return SimpleNamespace(escrow_account=account, brand_account=brand, creator_account=creator, amount=amount,
                           status=status, approved=approved, deadline=deadline, explorer_url=f"https://x/{account}")


@pytest.fixture
def service():
    import importlib
    return importlib.import_module("server.app").orchestrator


@pytest.fixture
def flag(monkeypatch):
    def set_(on: bool):
        monkeypatch.setattr(service_module, "settings",
                            dataclasses.replace(service_module.settings, stellar_escrow_enabled=on))
    set_(True)
    return set_


@pytest.fixture
def wallet():
    yield app_stellar_wallet.set
    app_stellar_wallet.set(None)


@pytest.fixture
def chain(monkeypatch):
    """Fake track A functions with the same party rule: a non-party gets 404."""
    state = SimpleNamespace(rows=[], calls=[], error=None)

    async def list_for_wallet(db, who):
        state.calls.append(("list", who))
        if state.error:
            raise state.error
        return [r for r in state.rows if who in (r.brand_account, r.creator_account)]

    async def prepare_tx(db, account, action, who):
        state.calls.append(("prepare", account, action, who))
        if state.error:
            raise state.error
        for r in state.rows:
            if r.escrow_account == account and who in (r.brand_account, r.creator_account):
                return r, XDR
        raise HTTPException(404, "escrow not found")

    @asynccontextmanager
    async def _session():
        yield None

    monkeypatch.setattr(stellar_escrow_routes, "list_for_wallet", list_for_wallet, raising=False)
    monkeypatch.setattr(stellar_escrow_routes, "prepare_tx", prepare_tx, raising=False)
    monkeypatch.setattr(dbmod, "SessionLocal", _session)
    return state


@pytest.fixture
def call(service, flag, chain):
    captured = {"actions": [], "execution": None}
    run = service._make_stellar_executor(OTHER, captured)

    async def _call(name, **args):
        raw = await run(name, args)
        return json.loads(raw), raw, captured

    return _call


@pytest.mark.asyncio
async def test_only_own_payments_and_injected_wallet_is_ignored(wallet, chain, call):
    chain.rows = [payment("MINE1"), payment("THEIRS", brand=OTHER, creator=THIRD)]
    wallet(MINE)
    out, _, _ = await call("stellar_escrow_status", wallet=OTHER)
    assert [p["account"] for p in out["payments"]] == ["MINE1"]
    out, _, captured = await call("stellar_escrow_prepare", action="release", account="THEIRS", wallet=OTHER)
    assert out["error"] == "not_found" and captured.get("escrow") is None
    assert chain.calls == [("list", MINE), ("prepare", "THEIRS", "release", MINE)]


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["", None])
async def test_no_wallet_gets_nothing(wallet, chain, call, who):
    chain.rows = [payment()]
    wallet(who)
    for name, args in (("stellar_escrow_status", {}), ("stellar_escrow_prepare", {"action": "approve"})):
        out, _, captured = await call(name, **args)
        # None = not the app: the tools do not even exist there
        assert out["error"] == ("no_wallet" if who == "" else "unknown_tool")
    assert chain.calls == [] and captured.get("escrow") is None


@pytest.mark.asyncio
async def test_status_totals_and_limit(wallet, chain, call):
    chain.rows = ([payment(f"B{i}", amount="0.1") for i in range(11)]
                  + [payment("C1", brand=OTHER, creator=MINE, amount="2.5"),
                     payment("C2", brand=OTHER, creator=MINE, amount="7", deadline=PAST),
                     payment("D", amount="99", status="released")])
    wallet(MINE)
    out, _, _ = await call("stellar_escrow_status")
    assert out["locked_as_brand_usdc"] == "1.1" and out["waiting_as_creator_usdc"] == "2.5"
    assert len(out["payments"]) == 10 and out["total_payments"] == 14 and "more" in out
    assert out["payments"][0]["counterparty"] == "GBBB…BBBB" and out["payments"][0]["role"] == "brand"


@pytest.mark.asyncio
async def test_prepare_picks_the_only_fit_and_hides_the_xdr(wallet, chain, call):
    chain.rows = [payment("DONE", approved=True), payment("OPEN"), payment("OLD", deadline=PAST)]
    wallet(MINE)
    out, raw, captured = await call("stellar_escrow_prepare", action="approve")
    assert out["prepared"] and out["account"] == "OPEN" and XDR not in raw
    assert captured["escrow"] == {"status": "escrow_ready", "escrow": {
        "account": "OPEN", "action": "approve", "amount": "10", "deadline": SOON.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "counterparty": OTHER, "unsigned_xdr": XDR, "network_passphrase": "Test SDF Network ; September 2015"}}


@pytest.mark.asyncio
async def test_ambiguous_and_missing_choices(wallet, chain, call):
    chain.rows = [payment("E1", status="created"), payment("E2", status="created")]
    wallet(MINE)
    out, _, captured = await call("stellar_escrow_prepare", action="fund")
    assert out["error"] == "choose_one" and [c["account"] for c in out["candidates"]] == ["E1", "E2"]
    out, _, _ = await call("stellar_escrow_prepare", action="release")  # brand cannot release
    assert out["error"] == "none_available"
    out, _, _ = await call("stellar_escrow_prepare", action="refund")
    assert out["error"] == "invalid_input"
    assert captured.get("escrow") is None and not [c for c in chain.calls if c[0] == "prepare"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error, code, message", [
    (HTTPException(409, {"error": "insufficient_usdc", "message": "Not enough USDC."}), "insufficient_usdc",
     "Not enough USDC."),
    (HTTPException(404, "escrow not found"), "not_found", "escrow not found"),
    (RuntimeError("Traceback secret internals"), "unavailable",
     "Reserved payments cannot be read right now. Nothing was sent."),
])
async def test_errors_become_code_and_message(wallet, chain, call, error, code, message):
    chain.error = error
    wallet(MINE)
    out, _, captured = await call("stellar_escrow_prepare", action="fund", account="E1")
    assert out == {"error": code, "message": message} and captured.get("escrow") is None


def test_offered_only_in_the_app_with_the_flag(service, flag, wallet):
    names = lambda: {t["function"]["name"] for t in service._tools_for(None, None)}
    prompt = lambda: service._build_agentic_system_prompt(None, "mobile")
    for who in (None, "", MINE):
        flag(False)
        wallet(who)
        off_prompt, off_tools = prompt(), service._tools_for(None, None)
        assert not names() & stellar_chat_tools.TOOL_NAMES and "RESERVED PAYMENTS" not in off_prompt
        if who is not None:  # the text the in-app channel had before this feature
            assert "Escrow screens, sending, swaps and anchor deposits" in off_prompt
        flag(True)
        if who is None:
            assert prompt() == off_prompt and service._tools_for(None, None) == off_tools
        else:
            assert stellar_chat_tools.TOOL_NAMES <= names() and stellar_chat_tools.PROMPT in prompt()


def test_intent(service):
    intent = service._synthesize_intent({"actions": ["stellar_escrow_status", "stellar_escrow_prepare"]}, None)
    assert intent.action == "stellar_escrow_prepare"


@pytest.mark.asyncio
async def test_a_later_tool_or_failure_never_leaves_a_wrong_card(wallet, chain, call):
    chain.rows = [payment("E1")]
    wallet(MINE)
    _, _, captured = await call("stellar_escrow_prepare", action="approve", account="E1")
    assert captured["escrow"]["escrow"]["account"] == "E1"
    await call("stellar_escrow_status")
    assert captured["escrow"]["escrow"]["account"] == "E1"
    await call("stellar_escrow_prepare", action="approve", account="NOPE")
    assert captured["escrow"] is None


@pytest.mark.asyncio
async def test_the_card_wins_over_other_executions_in_the_reply(service, monkeypatch, wallet, flag):
    async def run(**kw):
        return {"text": "ok"}

    def executor(stellar_wallet, captured, **kw):
        captured.update(escrow={"status": "escrow_ready"}, execution={"chain": "stellar"})

    monkeypatch.setattr(service, "claude_engine", SimpleNamespace(run=run))
    monkeypatch.setattr(service, "_make_stellar_executor", executor)
    wallet(MINE)
    assert (await service.execute("approve it", "u"))["execution"] == {"status": "escrow_ready"}


@pytest.mark.asyncio
async def test_prepare_is_limited_per_wallet(wallet, chain, call):
    who = "G" + "L" * 55
    chain.rows = [payment("E1", brand=who)]
    wallet(who)
    results = [(await call("stellar_escrow_prepare", action="approve", account="E1"))[0]
               for _ in range(stellar_chat_tools.MAX_PREPARES_PER_MINUTE + 3)]
    assert [r.get("error") for r in results[-3:]] == ["too_many"] * 3
    assert len(chain.calls) == stellar_chat_tools.MAX_PREPARES_PER_MINUTE


@pytest.mark.asyncio
async def test_late_payment_is_marked_as_late(wallet, chain, call):
    chain.rows = [payment("LATE", approved=True, deadline=PAST), payment("OK")]
    wallet(MINE)
    out, _, _ = await call("stellar_escrow_status")
    assert [p["deadline_passed"] for p in out["payments"]] == [True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("text, in_app, agentic", [
    ("release my payout", MINE, True),
    ("approve the payout for the creator", MINE, True),
    ("what is my USDC balance and where?", MINE, True),
    ("what is my USDC balance and where?", "", True),          # never answer with our treasury
    ("pay creator on arc", MINE, False),                       # names the other rail
    ("check budget of the campaign", MINE, False),
    ("release my payout", None, False),                        # other channels: as before
    ("what is my USDC balance and where?", None, False),
])
async def test_reserved_payment_questions_reach_the_assistant(service, monkeypatch, wallet, flag, text, in_app, agentic):
    class Reached(Exception):
        pass

    async def run(*a, **k):
        return {"text": "agentic"}

    async def other(*a, **k):
        raise Reached

    monkeypatch.setattr(service, "claude_engine", SimpleNamespace(run=run))
    monkeypatch.setattr(service, "gemini", SimpleNamespace(generate_reply=other))
    wallet(in_app)
    try:
        reply = (await service.execute(text, "u"))["reply_text"]
    except Reached:
        reply = "arc"
    assert (reply == "agentic") is agentic


def test_prompt_keeps_the_money_rules():
    for rule in ("Never say money moved", "never add the two balances", "You never sign, send or approve",
                 "only when the user's own message asks"):
        assert rule in stellar_chat_tools.PROMPT
    assert "nothing was done" in stellar_chat_tools.FALLBACK


@pytest.mark.asyncio
async def test_open_endpoint_never_gets_a_wallet(monkeypatch):
    """`/v1/messages/inbound` takes the id from the body, so the reserved payment tools must not exist there."""
    import importlib
    app = importlib.import_module("server.app")
    seen = []

    async def process(**kw):
        seen.append((app_stellar_wallet.get(), kw["user_id"]))

    monkeypatch.setattr(app, "_process_inbound", process)
    monkeypatch.setattr(app.usage_quota, "subject_for_ip", lambda ip: None)
    monkeypatch.setattr(app.usage_quota, "client_ip", lambda request: "ip")
    await app.inbound_message(SimpleNamespace(platform="web", user_id="privy_victim", text="hi"), None, None)
    assert seen == [(None, app.GUEST_USER_ID)]
