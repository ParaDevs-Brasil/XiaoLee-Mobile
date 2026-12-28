"""
Limite diário por usuário das ações de IA fora do chat (`usage_quota.require_ai_action`).

Trava: passou do limite = 429 e o provedor pago NÃO é chamado; o limite é de cada usuário e de cada ação;
resposta em cache não gasta cota; pedido recusado por outra regra também não.
"""
from __future__ import annotations

import dataclasses
import json
from datetime import datetime

import pytest
from sqlalchemy import select

from database.models import MediaAsset, MediaTranscript, SyntheticCreator, UsageCounter, User
from server import format_advisor, usage_quota
from server import synthetic_creator_routes as creator_routes
from tests.test_media_routes import (  # noqa: F401  (`db` é fixture)
    BODY, LONG_SEGS, _formats, _login, _object_exists, _pick, client, clipper, db, media_routes)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    s = dataclasses.replace(
        media_routes.settings, ai_daily_scripts=2, ai_daily_format_ideas=2, ai_daily_transcriptions=2,
        ai_daily_clip_runs=2, llm_global_daily_messages=0, anthropic_api_key="x")
    for module in (media_routes, creator_routes, usage_quota):
        monkeypatch.setattr(module, "settings", s)
    format_advisor._cache.clear()
    return s


async def _media(db, h, status="pending"):
    aid = client.post("/v1/media", json=BODY, headers=h).json()["asset"]["id"]
    (await db.get(MediaAsset, aid)).status = status
    await db.commit()
    return aid


async def test_script_limit_is_per_user_and_stops_before_the_model(db, monkeypatch):
    calls = []

    async def _write(topic, duration, name):
        calls.append(topic)
        return "oi"
    monkeypatch.setattr(creator_routes.sc, "write_script", _write)
    heads = {}
    for name in ("ana", "bob"):
        h = heads[name] = await _login(db, name)
        client.get("/v1/media", headers=h)  # cria o usuário
        uid = (await db.execute(select(User.id).where(User.twitter_user_id == f"privy_{name}"))).scalar_one()
        c = SyntheticCreator(user_id=uid, name=name, voice_id="v", ref_image_key=name, ref_content_type="image/png",
                             status="ready", rights_confirmed_at=datetime.utcnow())
        db.add(c)
        await db.commit()
        heads[name + "_c"] = c.id

    def ask(name):
        return client.post("/v1/creators/script", headers=heads[name], json={
            "creator_id": heads[name + "_c"], "topic": "cafe gelado", "duration_s": creator_routes.sc.DURATIONS_S[0]})
    codes = [ask("ana").status_code for _ in range(3)]
    assert codes == [200, 200, 429] and len(calls) == 2
    assert ask("bob").status_code == 200


async def test_transcription_limit_does_not_start_the_job(db, monkeypatch):
    h, started = await _login(db, "ana"), []

    async def _job(asset_id):
        started.append(asset_id)
    monkeypatch.setattr(media_routes, "transcribe_asset", _job)
    _object_exists(monkeypatch, None)
    blocked = await _media(db, h)
    assert client.post(f"/v1/media/{blocked}/complete", headers=h).status_code == 409  # não subiu: não gasta
    _object_exists(monkeypatch, 1000)
    ids = [await _media(db, h) for _ in range(3)]
    assert [client.post(f"/v1/media/{i}/complete", headers=h).status_code for i in ids] == [200, 200, 429]
    assert started == ids[:2]


async def test_clip_runs_limit_keeps_the_existing_clips(db, monkeypatch):
    h = await _login(db, "ana")
    aid = await _media(db, h, "transcribed")
    db.add(MediaTranscript(media_id=aid, segments_json=json.dumps(LONG_SEGS), language="pt", model="m"))
    await db.commit()
    calls, pick = [], _pick((0, 30))

    async def _counted(*a, **k):
        calls.append(1)
        return await pick(*a, **k)

    async def _render(asset_id, *a, **k):
        for c in await media_routes._clips_of(db, asset_id):
            c.status = "ready"
        await db.commit()
    monkeypatch.setattr(clipper, "pick_highlights", _counted)
    monkeypatch.setattr(media_routes, "render_clips", _render)
    url = f"/v1/media/{aid}/clips?regenerate=true"
    assert [client.post(url, headers=h).status_code for _ in range(3)] == [200, 200, 429]
    assert len(calls) == 2 and len(await media_routes._clips_of(db, aid)) == 1


async def test_format_ideas_only_spend_on_real_model_calls(db, monkeypatch):
    h, calls = await _login(db, "ana"), []

    async def _tool(*a, **k):
        calls.append(1)
        return {"suggestions": _formats()}
    monkeypatch.setattr(clipper, "_call_tool", _tool)
    url = "/v1/media/format-suggestions"
    assert [client.get(url, headers=h).status_code for _ in range(5)] == [200] * 5  # 1 chamada + 4 do cache
    assert len(calls) == 1
    codes = []
    for bio in ("b1", "b2"):
        assert client.patch("/user/me/profile", json={"full_name": "Ana", "bio": bio}, headers=h).status_code == 200
        codes.append(client.get(url, headers=h).status_code)
    assert codes == [200, 429] and len(calls) == 2
    used = (await db.execute(select(UsageCounter.count).where(UsageCounter.key.like("ai:format-ideas:%")))).scalar_one()
    assert used == 3  # a recusada também conta, mas não chega ao modelo


async def test_global_breaker_covers_ai_actions(db, monkeypatch, limits):
    monkeypatch.setattr(usage_quota, "settings", dataclasses.replace(limits, llm_global_daily_messages=1))
    with pytest.raises(usage_quota.HTTPException) as e:
        for uid in (1, 2):
            await usage_quota.require_ai_action(db, uid, "script", 5)
    assert e.value.status_code == 429 and "capacity" in e.value.detail
