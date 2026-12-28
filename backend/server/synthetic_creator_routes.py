"""
synthetic_creator_routes.py — personas sintéticas e seus vídeos falados (server/synthetic_creators.py).

    GET  /v1/creators/catalog            → vozes, faixas de qualidade, preços, durações, endereço de pagamento
    POST /v1/creators                    → cria a persona e devolve URL pré-assinada para a foto de referência
    POST /v1/creators/{id}/complete      → confere a foto no bucket; persona fica `ready`
    GET  /v1/creators                    → personas do usuário
    DELETE /v1/creators/{id}
    POST /v1/creators/script             → Xiaolee escreve o roteiro a partir de um tema
    POST /v1/creators/{id}/videos        → paga (EIP-3009 assinado no app) e dispara a geração
    POST /v1/creators/motion             → URL pré-assinada para o vídeo de movimento do mimic
    POST /v1/creators/{id}/previews      → Swap: quadro de prévia (personagem no lugar da pessoa do vídeo), grátis e limitado
    GET  /v1/creators/previews/{id}      → estado da prévia e URL do quadro
    GET  /v1/creators/videos[/{id}]      → vídeos com status e URL quando prontos

Pagamento: o app assina `transferWithAuthorization` do preço exato para CREATORS_PAY_TO; a rota confere
destino e valor, grava o vídeo (`paying`, nonce único) e só depois faz o relay. Só então gasta na fal.
O dono vem SEMPRE do Bearer emitido pelo backend (strict), nunca de URL/corpo.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
import time
import uuid
from datetime import datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import database as _dbmod
from database.database import get_db_session
from database.models import ArcTransfer, CreatorPreview, CreatorVideo, SyntheticCreator
from database.repository import to_utc_iso
from server import media_storage, synthetic_creators as sc, usage_quota
from server.campaigns_routes import _resolve_user
from server.settings import settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/creators", tags=["creators"])

IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp")
MAX_IMAGE_BYTES = 15 * 1024 * 1024
_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _skip_payment() -> bool:
    """Interruptor só de desenvolvimento (CREATORS_DEV_SKIP_PAYMENT): trava em XIAOLEE_ENV=dev para um valor esquecido
    no Railway não deixar ninguém gerar vídeo (e gastar a fal) sem pagar."""
    if not settings.creators_dev_skip_payment:
        return False
    if settings.environment != "dev":
        logger.error("CREATORS_DEV_SKIP_PAYMENT is set but XIAOLEE_ENV=%s: payment is NOT skipped", settings.environment)
        return False
    return True
_NONCE_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


class CreatorCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    voice_id: str
    content_type: str
    size_bytes: int = Field(gt=0)
    # Termo aceito no app: a imagem é do creator, ou é paródia/fan content, e não será usada para enganar ou assediar.
    rights_confirmed: bool = False


class CreatorUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=60)
    voice_id: Optional[str] = None


class CreatorOut(BaseModel):
    id: int
    name: str
    voice_id: str
    status: str
    image_url: Optional[str] = None
    created_at: Optional[str] = None


class CreatorUpload(BaseModel):
    creator: CreatorOut
    upload_url: str
    upload_headers: dict[str, str]


class ScriptIn(BaseModel):
    topic: str = Field(min_length=3, max_length=500)
    duration_s: int
    creator_id: int


class Payment(BaseModel):
    from_address: str
    to_address: str
    value: int
    valid_after: int
    valid_before: int
    nonce: str
    signature: str


class MotionCreate(BaseModel):
    content_type: str
    size_bytes: int = Field(gt=0)


class MotionUpload(BaseModel):
    motion_key: str
    upload_url: str
    upload_headers: dict[str, str]


MAX_EXTRA_CHARACTERS = 3  # + o 1º = até 4 pessoas por vídeo (o Wan aceita até 10 imagens)


class PreviewCreate(BaseModel):
    motion_key: str
    # Mais pessoas no vídeo: os outros personagens, na ordem das pessoas (da esquerda para a direita).
    extra_creator_ids: list[int] = Field(default_factory=list, max_length=MAX_EXTRA_CHARACTERS)
    motion_start_s: float = Field(default=0, ge=0, le=36000)
    motion_rights_confirmed: bool = False
    # O que o usuário escreveu (quem troca com quem); só orienta o quadro de prévia.
    note: str = Field(default="", max_length=500)


class PreviewOut(BaseModel):
    id: int
    status: str            # working | ready | failed
    frame_url: Optional[str] = None
    error: Optional[str] = None


class VideoCreate(BaseModel):
    quality: str
    duration_s: int
    # speech: o roteiro falado (obrigatório). mimic: descrição opcional da cena.
    script: str = Field(default="", max_length=2000)
    payment: Payment
    # mimic: vídeo de movimento (de POST /motion) e o termo de que o usuário tem o direito de usá-lo.
    motion_key: Optional[str] = None
    motion_rights_confirmed: bool = False
    # mimic: sem som, som do vídeo de referência ou narração (`script`) com a voz da persona.
    audio: Literal["none", "original", "voice"] = "none"
    # swap: a prévia aprovada; o vídeo sai do quadro dela e não da foto do personagem.
    preview_id: Optional[int] = None
    # mimic/swap: o trecho usado começa neste segundo do vídeo de referência.
    motion_start_s: float = Field(default=0, ge=0, le=36000)
    # mimic/swap com mais de uma pessoa: os outros personagens, na ordem das pessoas do vídeo (o do caminho é o 1º).
    extra_creator_ids: list[int] = Field(default_factory=list, max_length=MAX_EXTRA_CHARACTERS)


class VideoOut(BaseModel):
    id: int
    creator_id: int
    quality: str
    duration_s: int
    script: str
    price_usdc: float
    status: str
    error: Optional[str] = None
    refund_due: bool = False
    payment_tx: Optional[str] = None
    video_url: Optional[str] = None
    extra_creator_ids: list[int] = Field(default_factory=list)
    # Quadro do vídeo pronto para a lista (URL temporária); `None` até existir.
    thumbnail_url: Optional[str] = None
    audio: str = "none"
    created_at: Optional[str] = None


def _require_enabled() -> None:
    if not sc.enabled():
        raise HTTPException(503, "AI Creators aren't available right now.")


def _creator_out(c: SyntheticCreator) -> CreatorOut:
    url = None
    if c.status == "ready":
        try:
            url = media_storage.presign_get(c.ref_image_key)
        except media_storage.StorageNotConfigured:
            pass
    return CreatorOut(id=c.id, name=c.name, voice_id=c.voice_id, status=c.status, image_url=url,
                      created_at=to_utc_iso(c.created_at))


def _ids(text: Optional[str]) -> list[int]:
    return json.loads(text) if text else []


async def _extras(db: AsyncSession, user_id: int, primary_id: int, ids: list[int]) -> list[SyntheticCreator]:
    """Os outros personagens do vídeo: sem repetir, do usuário e prontos. Mantém a ordem pedida."""
    if len(set(ids)) != len(ids) or primary_id in ids:
        raise HTTPException(422, "Pick each character only once.")
    out = [await _owned_creator(db, user_id, i) for i in ids]
    if any(c.status != "ready" for c in out):
        raise HTTPException(409, "One of the characters isn't ready yet.")
    return out


def _refs(creators: list[SyntheticCreator]) -> list[tuple[str, str]]:
    return [(c.ref_image_key, c.ref_content_type) for c in creators]


def _thumb_url(key: Optional[str]) -> Optional[str]:
    if not key:
        return None
    try:
        return media_storage.presign_get(key)
    except media_storage.StorageNotConfigured:
        return None


async def _make_thumb(v: CreatorVideo) -> Optional[str]:
    """Quadro a ~1 s do vídeo pronto (o 1º costuma ser preto). Enfeite: falha vira `None`, nunca derruba o vídeo."""
    from server.media_routes import _store_thumbnail
    return await _store_thumbnail(media_storage.presign_get(v.video_key),
                                  f"creators/{v.user_id}/thumbs/{v.id}-{uuid.uuid4().hex[:8]}.jpg", 1.0, 480)


async def backfill_thumbs(video_ids: list[int]) -> None:
    """Vídeos prontos de antes das miniaturas existirem. Aparecem na próxima abertura da lista."""
    async with _dbmod.SessionLocal() as db:
        for vid in video_ids:
            v = await db.get(CreatorVideo, vid)
            if v and v.video_key and not v.thumb_key:
                v.thumb_key = await _make_thumb(v)
                await db.commit()


def _video_out(v: CreatorVideo) -> VideoOut:
    url = None
    if v.status == "done" and v.video_key:
        try:
            url = media_storage.presign_get(v.video_key)
        except media_storage.StorageNotConfigured:
            pass
    return VideoOut(id=v.id, creator_id=v.creator_id, quality=v.quality, duration_s=v.duration_s, script=v.script,
                    price_usdc=float(v.price_usdc), status=v.status, error=v.error, refund_due=v.refund_due,
                    payment_tx=v.payment_tx, video_url=url, extra_creator_ids=_ids(v.extra_creator_ids), thumbnail_url=_thumb_url(v.thumb_key), audio=v.audio,
                    created_at=to_utc_iso(v.created_at))


async def _owned_creator(db: AsyncSession, user_id: int, creator_id: int) -> SyntheticCreator:
    c = (await db.execute(select(SyntheticCreator).where(
        SyntheticCreator.id == creator_id, SyntheticCreator.user_id == user_id))).scalars().first()
    if not c:
        raise HTTPException(404, "Character not found.")
    return c


@router.get("/catalog")
async def catalog():
    return {
        "enabled": sc.enabled(),
        "voices": sc.voices_catalog(),
        "qualities": sc.pricing(),
        "durations_s": list(sc.DURATIONS_S),
        "words_per_s": sc.WORDS_PER_S,
        "pay_to": settings.creators_pay_to or None,
    }


@router.get("/voices/{voice_id}/sample")
async def voice_sample(voice_id: str):
    """Amostra de uma das nossas vozes (sem login: a frase é fixa e o resultado é guardado em memória)."""
    if voice_id not in sc.VOICE_IDS:
        raise HTTPException(404, "Voice not found.")
    try:
        audio = await sc.voice_sample(voice_id)
    except Exception as exc:
        logger.warning("voice sample failed: %s", type(exc).__name__)
        raise HTTPException(503, "The sample isn't available right now. Try again.")
    return Response(content=audio, media_type="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})


@router.post("", response_model=CreatorUpload)
async def create_creator(body: CreatorCreate, authorization: Optional[str] = Header(default=None),
                         db: AsyncSession = Depends(get_db_session)):
    _require_enabled()
    if body.voice_id not in sc.VOICE_IDS:
        raise HTTPException(422, "Pick a voice from the list.")
    if body.content_type not in IMAGE_TYPES:
        raise HTTPException(422, "Use a JPEG, PNG or WebP image.")
    if body.size_bytes > MAX_IMAGE_BYTES:
        raise HTTPException(413, "That image is too large. The limit is 15 MB.")
    if not body.rights_confirmed:
        raise HTTPException(422, "Confirm you have the right to use this image.")
    user = await _resolve_user(db, authorization, strict=True)
    key = f"creators/{user.id}/{uuid.uuid4().hex}/ref{sc._ext(body.content_type)}"
    try:
        url = media_storage.presign_put(key, body.content_type, body.size_bytes)
    except media_storage.StorageNotConfigured as exc:
        raise HTTPException(503, "Uploads are unavailable right now. Try again later.")
    c = SyntheticCreator(user_id=user.id, name=body.name.strip(), voice_id=body.voice_id, ref_image_key=key,
                         ref_content_type=body.content_type, status="pending", rights_confirmed_at=datetime.utcnow())
    db.add(c)
    await db.commit()
    return CreatorUpload(creator=_creator_out(c), upload_url=url, upload_headers={"Content-Type": body.content_type})


@router.post("/{creator_id}/complete", response_model=CreatorOut)
async def complete_creator(creator_id: int, authorization: Optional[str] = Header(default=None),
                           db: AsyncSession = Depends(get_db_session)):
    user = await _resolve_user(db, authorization, strict=True)
    c = await _owned_creator(db, user.id, creator_id)
    try:
        size = await media_storage.object_size(c.ref_image_key)
    except media_storage.StorageNotConfigured as exc:
        raise HTTPException(503, "Uploads are unavailable right now. Try again later.")
    if size is None:
        raise HTTPException(409, "The photo didn't finish uploading. Try again.")
    if size > MAX_IMAGE_BYTES:  # o tamanho não é assinado no URL: o limite vale pelo que realmente subiu
        await media_storage.delete_object(c.ref_image_key)
        raise HTTPException(413, "That image is too large. The limit is 15 MB.")
    c.status = "ready"
    await db.commit()
    return _creator_out(c)


@router.get("", response_model=list[CreatorOut])
async def list_creators(authorization: Optional[str] = Header(default=None),
                        db: AsyncSession = Depends(get_db_session)):
    user = await _resolve_user(db, authorization, strict=True)
    rows = (await db.execute(select(SyntheticCreator).where(
        SyntheticCreator.user_id == user.id, SyntheticCreator.status == "ready",
    ).order_by(SyntheticCreator.id.desc()))).scalars().all()
    return [_creator_out(c) for c in rows]


@router.patch("/{creator_id}", response_model=CreatorOut)
async def update_creator(creator_id: int, body: CreatorUpdate, authorization: Optional[str] = Header(default=None),
                         db: AsyncSession = Depends(get_db_session)):
    user = await _resolve_user(db, authorization, strict=True)
    c = await _owned_creator(db, user.id, creator_id)
    if c.status != "ready":
        raise HTTPException(404, "Character not found.")
    if body.voice_id is not None and body.voice_id not in sc.VOICE_IDS:
        raise HTTPException(422, "Pick a voice from the list.")
    if body.name is not None:
        if not body.name.strip():
            raise HTTPException(422, "Give the character a name.")
        c.name = body.name.strip()
    if body.voice_id is not None:
        c.voice_id = body.voice_id
    await db.commit()
    return _creator_out(c)


@router.delete("/{creator_id}", status_code=204)
async def delete_creator(creator_id: int, authorization: Optional[str] = Header(default=None),
                         db: AsyncSession = Depends(get_db_session)):
    user = await _resolve_user(db, authorization, strict=True)
    c = await _owned_creator(db, user.id, creator_id)
    # Persona some da lista; vídeos e foto ficam (vídeos pagos continuam acessíveis).
    c.status = "deleted"
    await db.commit()


@router.post("/motion", response_model=MotionUpload)
async def create_motion_upload(body: MotionCreate, authorization: Optional[str] = Header(default=None),
                               db: AsyncSession = Depends(get_db_session)):
    _require_enabled()
    if body.content_type not in sc.MOTION_TYPES:
        raise HTTPException(422, "Use an MP4, MOV or WebM video.")
    if body.size_bytes > sc.MAX_MOTION_BYTES:
        raise HTTPException(413, "That video is too large. The limit is 100 MB.")
    user = await _resolve_user(db, authorization, strict=True)
    key = f"creators/{user.id}/motion/{uuid.uuid4().hex}"
    try:
        url = media_storage.presign_put(key, body.content_type, body.size_bytes)
    except media_storage.StorageNotConfigured as exc:
        raise HTTPException(503, "Uploads are unavailable right now. Try again later.")
    return MotionUpload(motion_key=key, upload_url=url, upload_headers={"Content-Type": body.content_type})


@router.post("/script")
async def script(body: ScriptIn, authorization: Optional[str] = Header(default=None),
                 db: AsyncSession = Depends(get_db_session)):
    if body.duration_s not in sc.DURATIONS_S:
        raise HTTPException(422, f"duration_s must be one of {list(sc.DURATIONS_S)}")
    user = await _resolve_user(db, authorization, strict=True)
    c = await _owned_creator(db, user.id, body.creator_id)
    if not settings.anthropic_api_key:
        raise HTTPException(503, "Xiaolee can't write scripts right now. Write it yourself.")
    await usage_quota.require_ai_action(db, user.id, "script", settings.ai_daily_scripts)
    try:
        text = await sc.write_script(body.topic, body.duration_s, c.name)
    except Exception as exc:
        logger.warning("creator script failed: %s", type(exc).__name__)
        raise HTTPException(503, "Xiaolee couldn't write the script right now. Try again, or write it yourself.")
    return {"script": text, "max_words": sc.max_words(body.duration_s)}


# Quanto da janela da assinatura precisa sobrar no pedido: a geração (Pro+/Swap) leva minutos e a cobrança vem depois.
_MIN_AUTH_WINDOW_S = 900
# Vídeos já em geração (ainda não cobrados) que um usuário pode ter ao mesmo tempo: limita o que arriscamos se ele
# esvaziar a carteira no meio da geração.
_MAX_UNPAID_VIDEOS = 2
_IN_FLIGHT = ("queued", "voice", "video", "charging")


async def _require_funds(db: AsyncSession, user_id: int, p, price: float) -> None:
    """A carteira cobre este vídeo mais os que ainda geram (não cobrados), e a assinatura dura até a cobrança."""
    now = int(time.time())
    if p.valid_after > now or p.valid_before < now + _MIN_AUTH_WINDOW_S:
        raise HTTPException(422, "The payment approval is too short. Try again.")
    rows = (await db.execute(select(CreatorVideo.price_usdc).where(
        CreatorVideo.user_id == user_id, CreatorVideo.status.in_(_IN_FLIGHT),
        CreatorVideo.payment_valid_before > now))).scalars().all()
    if len(rows) >= _MAX_UNPAID_VIDEOS:
        raise HTTPException(429, "You already have videos being made. Wait for them to finish.")
    from server.routes.arc_routes import read_arc_usdc_balance
    try:
        balance = await read_arc_usdc_balance(p.from_address)
    except Exception as exc:
        logger.warning("creator video balance check failed: %s", type(exc).__name__)
        raise HTTPException(503, "We couldn't check your balance right now. Try again.")
    need = price + sum(float(x) for x in rows)
    if balance + 1e-9 < need:
        raise HTTPException(402, f"Not enough USDC: this video costs {price:g} and your wallet has {balance:.2f}.")


async def _settle_payment(db: AsyncSession, v: CreatorVideo) -> bool:
    """Cobra o vídeo pronto enviando a autorização que o usuário assinou. True = pago (ou dev). Nunca levanta:
    quem chama decide o que fazer com um vídeo que ficou sem pagamento."""
    if v.payment_tx:  # dev local, ou já cobrado
        return True
    now = int(time.time())
    if not v.payment_signature or (v.payment_valid_before or 0) <= now:
        logger.warning("creator video %s: payment approval expired before charging", v.id)
        return False
    from server.routes.arc_routes import _arc_native
    try:
        result = await _arc_native().relay_transfer_authorization(
            from_address=v.payment_from, to_address=v.payment_to, value=int(v.payment_value),
            valid_after=int(v.payment_valid_after), valid_before=int(v.payment_valid_before),
            nonce=v.payment_nonce, signature=v.payment_signature)
    except Exception as exc:
        # "nonce gasto" = pago por fora ou autorização cancelada; sem como distinguir aqui, então não liberamos.
        logger.warning("creator video %s: charge failed: %s", v.id, exc)
        return False
    v.payment_tx, v.payment_signature = result.tx_hash, None
    db.add(ArcTransfer(from_address=v.payment_from, to_address=v.payment_to, amount_usdc=float(v.price_usdc),
                       tx_hash=result.tx_hash))
    return True


@router.post("/{creator_id}/videos", response_model=VideoOut)
async def create_video(creator_id: int, body: VideoCreate, background: BackgroundTasks,
                       authorization: Optional[str] = Header(default=None),
                       db: AsyncSession = Depends(get_db_session)):
    _require_enabled()
    if body.quality not in sc.QUALITIES:
        raise HTTPException(422, "unknown quality")
    if body.duration_s not in sc.DURATIONS_S:
        raise HTTPException(422, f"duration_s must be one of {list(sc.DURATIONS_S)}")
    swap = sc.kind(body.quality) == "swap"
    mimic = sc.kind(body.quality) in ("mimic", "swap")      # ambos partem de um vídeo de referência
    # Fala (speech, ou mimic com voz): o roteiro cabe nas palavras da duração paga. Mimic sem voz: `script` é só
    # a descrição da cena, um texto curto.
    narrated = not mimic or body.audio == "voice"
    script_text = sc.clip_words(body.script.strip(), body.duration_s) if narrated else body.script.strip()[:300]
    if not script_text and narrated:
        raise HTTPException(422, "Write what your character says first.")

    user = await _resolve_user(db, authorization, strict=True)
    c = await _owned_creator(db, user.id, creator_id)
    if c.status != "ready":
        raise HTTPException(409, "This character isn't ready yet.")
    if body.extra_creator_ids and not mimic:
        raise HTTPException(422, "More than one character is only for Mimic and Replace.")
    extras = await _extras(db, user.id, c.id, body.extra_creator_ids)
    preview = None
    if mimic:
        await _check_motion(user.id, body)
        if swap and body.preview_id is None:
            raise HTTPException(422, "Make a preview first, then create the video.")
        if not swap and body.preview_id is not None:
            raise HTTPException(422, "Previews are only for Replace.")
        if body.preview_id is not None:
            preview = (await db.execute(select(CreatorPreview).where(
                CreatorPreview.id == body.preview_id, CreatorPreview.user_id == user.id))).scalars().first()
            if not preview or preview.creator_id != c.id or preview.motion_key != body.motion_key \
                    or _ids(preview.extra_creator_ids) != [e.id for e in extras] \
                    or abs(preview.motion_start_s - body.motion_start_s) > 0.05:
                raise HTTPException(422, "That preview doesn't match this video. Make a new preview.")
            if preview.status != "ready" or not preview.frame_key:
                raise HTTPException(409, "The preview isn't ready yet.")

    p = body.payment
    price = sc.price_usdc(body.quality, body.duration_s)
    if not (_EVM_ADDR_RE.match(p.from_address) and _EVM_ADDR_RE.match(p.to_address) and _NONCE_RE.match(p.nonce)):
        raise HTTPException(422, "malformed payment")
    if p.to_address.lower() != settings.creators_pay_to.lower():
        raise HTTPException(422, "payment must go to the creators pay-to address")
    if p.value != round(price * 1_000_000):
        raise HTTPException(422, f"payment value must be exactly {price} USDC")

    since = datetime.utcnow() - timedelta(days=1)
    today = (await db.execute(select(func.count()).select_from(CreatorVideo).where(
        CreatorVideo.user_id == user.id, CreatorVideo.created_at >= since,
        CreatorVideo.status != "failed"))).scalar_one()
    if today >= settings.creators_daily_videos_per_user:
        raise HTTPException(429, "You've reached today's video limit. Try again tomorrow.")

    skip = _skip_payment()
    if not skip:
        await _require_funds(db, user.id, p, price)

    # Intent log antes de gerar: nonce único barra o mesmo pagamento duas vezes. A cobrança só acontece depois que
    # o vídeo está pronto (`_settle_payment`); falhar antes disso não cobra nada.
    v = CreatorVideo(user_id=user.id, creator_id=c.id, quality=body.quality, model=sc.QUALITIES[body.quality]["model"],
                     duration_s=body.duration_s, script=script_text, price_usdc=price,
                     payment_from=p.from_address.lower(), payment_nonce=p.nonce.lower(), status="queued",
                     payment_signature=None if skip else p.signature, payment_to=p.to_address.lower(),
                     payment_value=p.value, payment_valid_after=p.valid_after, payment_valid_before=p.valid_before,
                     # Dev local: valor, destino e nonce já foram conferidos acima; não há cobrança on-chain.
                     payment_tx=f"dev-skip-{p.nonce.lower()[:18]}" if skip else None,
                     motion_key=body.motion_key if mimic else None,
                     motion_start_s=body.motion_start_s if mimic else 0.0, audio=body.audio if mimic else "none",
                     preview_id=preview.id if preview else None,
                     extra_creator_ids=json.dumps([e.id for e in extras]) if extras else None,
                     motion_rights_at=datetime.utcnow() if mimic else None)
    db.add(v)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "That payment was already used. Try again.")
    background.add_task(run_video, v.id)
    return _video_out(v)


async def _check_motion_key(user_id: int, key: str | None, rights: bool) -> str:
    """Termo, dono e existência do vídeo de movimento. Devolve a URL de leitura (para medir duração)."""
    if not rights:
        raise HTTPException(422, "Confirm you have the right to use this video.")
    key = key or ""
    if not key.startswith(f"creators/{user_id}/motion/") or ".." in key:
        raise HTTPException(422, "We couldn't find that video. Choose it again.")
    try:
        size = await media_storage.object_size(key)
        if size is None:
            raise HTTPException(409, "The video didn't finish uploading. Try again.")
        if size > sc.MAX_MOTION_BYTES:  # o tamanho não é assinado no URL: o limite vale pelo que realmente subiu
            await media_storage.delete_object(key)
            raise HTTPException(413, f"That video is too large. The limit is {sc.MAX_MOTION_BYTES // 1024**2} MB.")
        return media_storage.presign_get(key)
    except media_storage.StorageNotConfigured:
        raise HTTPException(503, "Uploads are unavailable right now. Try again later.")


async def _check_motion(user_id: int, body: VideoCreate) -> None:
    """Tudo que dá para conferir do vídeo de movimento ANTES de cobrar: termo, dono, existência e duração."""
    url = await _check_motion_key(user_id, body.motion_key, body.motion_rights_confirmed)
    try:
        length = await sc.probe_duration(url)
    except ValueError:
        raise HTTPException(422, "We couldn't read that video. Try another file.")
    if length - body.motion_start_s < body.duration_s - 0.5:
        raise HTTPException(422, f"Your video is {length:.0f}s long and the part you picked starts at {body.motion_start_s:.0f}s, shorter than the {body.duration_s}s you chose. Move the selection or pick a shorter length.")


def _preview_out(p: CreatorPreview) -> PreviewOut:
    url = None
    if p.status == "ready" and p.frame_key:
        try:
            url = media_storage.presign_get(p.frame_key)
        except media_storage.StorageNotConfigured:
            pass
    return PreviewOut(id=p.id, status=p.status, frame_url=url, error=p.error)


@router.post("/{creator_id}/previews", response_model=PreviewOut)
async def create_preview(creator_id: int, body: PreviewCreate, background: BackgroundTasks,
                         authorization: Optional[str] = Header(default=None),
                         db: AsyncSession = Depends(get_db_session)):
    _require_enabled()
    user = await _resolve_user(db, authorization, strict=True)
    c = await _owned_creator(db, user.id, creator_id)
    if c.status != "ready":
        raise HTTPException(409, "This character isn't ready yet.")
    url = await _check_motion_key(user.id, body.motion_key, body.motion_rights_confirmed)
    if body.motion_start_s > 0:
        try:
            length = await sc.probe_duration(url)
        except ValueError:
            raise HTTPException(422, "We couldn't read that video. Try another file.")
        if body.motion_start_s > length - 0.5:
            raise HTTPException(422, "The part you picked starts after the end of the video. Move the selection.")

    since =datetime.utcnow() - timedelta(days=1)
    today = (await db.execute(select(func.count()).select_from(CreatorPreview).where(
        CreatorPreview.user_id == user.id, CreatorPreview.created_at >= since))).scalar_one()
    if today >= settings.creators_daily_previews_per_user:
        raise HTTPException(429, "You've reached today's preview limit. Try again tomorrow.")

    extras = await _extras(db, user.id, c.id, body.extra_creator_ids)
    p = CreatorPreview(user_id=user.id, creator_id=c.id, motion_key=body.motion_key,
                      motion_start_s=body.motion_start_s, status="working",
                      extra_creator_ids=json.dumps([e.id for e in extras]) if extras else None)
    db.add(p)
    await db.commit()
    background.add_task(run_preview, p.id, body.note)
    return _preview_out(p)


@router.get("/previews/{preview_id}", response_model=PreviewOut)
async def get_preview(preview_id: int, authorization: Optional[str] = Header(default=None),
                      db: AsyncSession = Depends(get_db_session)):
    user = await _resolve_user(db, authorization, strict=True)
    p = (await db.execute(select(CreatorPreview).where(
        CreatorPreview.id == preview_id, CreatorPreview.user_id == user.id))).scalars().first()
    if not p:
        raise HTTPException(404, "Preview not found.")
    return _preview_out(p)


@router.get("/videos", response_model=list[VideoOut])
async def list_videos(background: BackgroundTasks, creator_id: Optional[int] = None, authorization: Optional[str] = Header(default=None),
                      db: AsyncSession = Depends(get_db_session)):
    user = await _resolve_user(db, authorization, strict=True)
    q = select(CreatorVideo).where(CreatorVideo.user_id == user.id)
    if creator_id is not None:
        q = q.where(CreatorVideo.creator_id == creator_id)
    rows = (await db.execute(q.order_by(CreatorVideo.id.desc()).limit(50))).scalars().all()
    missing = [v.id for v in rows if v.status == "done" and v.video_key and not v.thumb_key]
    if missing:
        background.add_task(backfill_thumbs, missing)
    return [_video_out(v) for v in rows]


@router.get("/videos/{video_id}", response_model=VideoOut)
async def get_video(video_id: int, authorization: Optional[str] = Header(default=None),
                    db: AsyncSession = Depends(get_db_session)):
    user = await _resolve_user(db, authorization, strict=True)
    v = (await db.execute(select(CreatorVideo).where(
        CreatorVideo.id == video_id, CreatorVideo.user_id == user.id))).scalars().first()
    if not v:
        raise HTTPException(404, "Video not found.")
    return _video_out(v)


def _failure_message(quality: str) -> str:
    if sc.kind(quality) == "swap":
        return ("We couldn't make this video. It works best when the person you replace is clearly in view. "
                "You weren't charged.")
    if sc.kind(quality) == "mimic":
        return ("We couldn't make this video. It works best with one person in full view in the video, and a clear "
                "full-body character photo. You weren't charged.")
    return "We couldn't make this video. You weren't charged."


async def run_video(video_id: int) -> None:
    # ponytail: tarefa em processo (workers=1 no Railway); restart no meio deixa o vídeo parado em voice/video,
    # sem cobrança (a assinatura vence sozinha). Fila Redis quando houver >1 worker.
    async with _dbmod.SessionLocal() as db:
        v = await db.get(CreatorVideo, video_id)
        c = await db.get(SyntheticCreator, v.creator_id)
        extra_refs = _refs([await db.get(SyntheticCreator, i) for i in _ids(v.extra_creator_ids)])

        async def on_step(name: str) -> None:
            v.status = name
            await db.commit()

        key = f"creators/{v.user_id}/videos/{v.id}-{uuid.uuid4().hex[:8]}.mp4"
        try:
            if sc.kind(v.quality) in ("mimic", "swap"):
                if sc.kind(v.quality) == "swap":
                    preview = await db.get(CreatorPreview, v.preview_id)
                    await sc.render_swap(quality=v.quality, instructions="" if v.audio == "voice" else v.script,
                                         duration_s=v.duration_s, ref_image_key=c.ref_image_key,
                                         ref_content_type=c.ref_content_type, frame_key=preview.frame_key,
                                         motion_key=v.motion_key, start_s=v.motion_start_s, video_key=key,
                                         audio=v.audio, voice_id=c.voice_id, script=v.script, extra_refs=extra_refs, on_step=on_step)
                else:
                    await sc.render_mimic(quality=v.quality, prompt="" if v.audio == "voice" else v.script,
                                          duration_s=v.duration_s, ref_image_key=c.ref_image_key,
                                          ref_content_type=c.ref_content_type, motion_key=v.motion_key, start_s=v.motion_start_s,
                                          video_key=key, audio=v.audio, voice_id=c.voice_id, script=v.script,
                                          extra_refs=extra_refs, on_step=on_step)
            else:
                await sc.render(quality=v.quality, voice_id=c.voice_id, script=v.script, duration_s=v.duration_s,
                                ref_image_key=c.ref_image_key, ref_content_type=c.ref_content_type, video_key=key,
                                on_step=on_step)
        except Exception as exc:
            logger.warning("creator video %s failed: %s: %s", v.id, type(exc).__name__, exc)
            # Nada foi cobrado: a cobrança só vem depois do vídeo pronto.
            v.status, v.error, v.payment_signature = "failed", _failure_message(v.quality), None
            await db.commit()
            return
        v.status, v.video_key = "charging", key
        await db.commit()
        if await _settle_payment(db, v):
            v.status = "done"
        else:
            v.status, v.error, v.video_key, v.payment_signature = (
                "failed", "We made your video but couldn't charge your wallet, so it wasn't delivered. "
                "You weren't charged. Check your USDC balance and try again.", None, None)
        await db.commit()
        v.thumb_key = await _make_thumb(v)
        await db.commit()


async def run_preview(preview_id: int, note: str = "") -> None:
    async with _dbmod.SessionLocal() as db:
        p = await db.get(CreatorPreview, preview_id)
        c = await db.get(SyntheticCreator, p.creator_id)
        extra_refs = _refs([await db.get(SyntheticCreator, i) for i in _ids(p.extra_creator_ids)])
        try:
            png = await sc.compose_frame(motion_key=p.motion_key, start_s=p.motion_start_s, ref_image_key=c.ref_image_key,
                                         ref_content_type=c.ref_content_type, extra_refs=extra_refs, note=note)
            key = f"creators/{p.user_id}/previews/{p.id}-{uuid.uuid4().hex[:8]}.png"
            with tempfile.NamedTemporaryFile(suffix=".png") as f:
                f.write(png)
                f.flush()
                await media_storage.upload_file(f.name, key, "image/png")
        except Exception as exc:
            logger.warning("creator preview %s failed: %s: %s", p.id, type(exc).__name__, exc)
            p.status, p.error = "failed", "We couldn't make the preview. Try another video or character."
            await db.commit()
            return
        p.status, p.frame_key = "ready", key
        await db.commit()
