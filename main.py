"""GeniMap — FastAPI server + Aiogram 3.x bot (Long Polling).

Ishga tushirish:
    1) .env fayliga BOT_TOKEN va WEBAPP_URL yozing (namuna: .env.example)
    2) python main.py

Endpointlar:
    GET  /               — Mini App frontend (templates/index.html)
    POST /auth           — Telegram initData'ni HMAC-SHA256 bilan tekshirish
    POST /update_location— joriy foydalanuvchi lokatsiyasini yangilash
    GET  /get_users      — ko'rinish (visibility) qoidasi bo'yicha foydalanuvchilar
    GET  /search_users   — xaritada ko'rinadigan odamlarni ism/username bo'yicha qidirish
    POST /ping_user      — boshqa foydalanuvchiga chaqiruv yuborish
    POST /add_friend     — do'stlik so'rovini yuborish
    GET  /get_requests   — kelgan (pending) do'stlik so'rovlari
    POST /accept_friend  — kelgan so'rovni qabul qilish
    POST /decline_friend — kelgan so'rovni rad etish
    POST /update_settings— maxfiylik (visibility) sozlamasini saqlash
    GET  /get_friends    — qabul qilingan do'stlar ro'yxati
    GET  /visibility_exceptions            — individual istisnolar ro'yxatlari
    GET  /search_visibility_users          — istisno uchun odam qidirish
    POST /visibility_exceptions            — istisnoni qo'shish/almashtirish
    DELETE /visibility_exceptions/{tg_id}  — istisnoni o'chirish
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.parse
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from io import BytesIO
from mimetypes import guess_type
from pathlib import Path
from typing import Annotated, Any, Literal, Optional

from aiogram.exceptions import TelegramAPIError
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from bot import (
    BOT_TOKEN,
    SHARE_TEXT,
    WEBAPP_URL,
    bot,
    build_circle_invite_link,
    build_invite_link,
    build_share_url,
    dp,
    send_circle_invite,
    send_friend_request,
    send_ping_message,
)
from database import (
    CIRCLE_KIND_FRIENDS,
    CIRCLE_MAX_CUSTOM,
    CIRCLE_MAX_MEMBERS,
    CIRCLE_MEMBER_ACCEPTED,
    CIRCLE_MEMBER_PENDING,
    CIRCLE_NAME_MAX,
    EXCEPTION_ALWAYS_SHARE,
    EXCEPTION_NEVER_SHARE,
    FRIENDSHIP_ACCEPTED,
    FRIENDSHIP_PENDING,
    PIONEER_REFERRAL_THRESHOLD,
    PIONEER_VIBE_HOURS,
    Ad,
    Circle,
    Friendship,
    User,
    SessionLocal,
    VISIBILITY_NONE,
    accept_friend_request,
    active_vibe_text,
    apply_referral,
    as_utc,
    create_circle,
    create_friend_request,
    create_meeting_friend_request,
    decline_friend_request,
    delete_circle,
    ensure_default_circles,
    filter_users_for_circle,
    find_user_by_username,
    get_active_ads,
    get_ad_by_id,
    get_circle,
    get_circle_member_counts,
    get_circle_member_users,
    get_circle_share_flags,
    get_db,
    get_friend_ids,
    get_friends,
    get_incoming_requests,
    get_pending_circle_invitations,
    get_seen_ad_ids,
    get_user_by_telegram_id,
    get_visibility_exception_modes,
    get_visibility_exception_users,
    get_visibility_relations,
    get_visible_users,
    haversine_m,
    increment_ping_count,
    init_db,
    invite_to_circle,
    is_pioneer,
    mark_ad_view,
    parse_referral_param,
    remove_circle_member,
    remove_visibility_exception,
    respond_to_circle_invitation,
    set_user_vibe,
    set_user_visibility,
    set_visibility_exception,
    top_vibe_since,
    touch_user_activity,
    update_circle,
    update_user_location,
    upsert_user,
    utcnow,
)

from meet_bridge import (
    MEETING_KEY, PAIR_KEY, MeetingBridgeInput, MeetingBridgeView, call_genimeet,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("genimap.main")

BASE_DIR = Path(__file__).resolve().parent
INDEX_FILE = BASE_DIR / "templates" / "index.html"

# Sessiya tokeni va initData amal qilish muddatlari.
SESSION_TTL_SECONDS = int(os.getenv("GENIMAP_SESSION_TTL", str(60 * 60 * 24 * 7)))
INIT_DATA_MAX_AGE_SECONDS = int(os.getenv("GENIMAP_INITDATA_MAX_AGE", str(60 * 60 * 24)))

# Xarita tile qatlami. CARTO kaliti faqat environment'dan o'qiladi (kodda
# saqlanmaydi) va frontendga `/map_config` orqali tayyor tile URL sifatida
# uzatiladi. Kalit bo'lmasa — to'g'ridan-to'g'ri OpenStreetMap.
CARTO_API_KEY = os.getenv("CARTO_API_KEY", "").strip()
OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
OSM_ATTRIBUTION = (
    '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" '
    'rel="noopener">OpenStreetMap</a> hissadorlari'
)
CARTO_ATTRIBUTION = (
    '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" '
    'rel="noopener">OpenStreetMap</a> &copy; <a href="https://carto.com/attributions" '
    'target="_blank" rel="noopener">CARTO</a>'
)


def carto_tile_url(style: str) -> str:
    """CARTO raster tile shabloni; kalit berilgan bo'lsa `?key=` qo'shiladi."""
    url = (
        "https://{s}.basemaps.cartocdn.com/rastertiles/"
        f"{style}/{{z}}/{{x}}/{{y}}{{r}}.png"
    )
    if CARTO_API_KEY:
        url += "?" + urllib.parse.urlencode({"key": CARTO_API_KEY})
    return url

# Sessiya tokenlari bot tokenidan hosil qilingan maxfiy kalit bilan imzolanadi.
_SESSION_SECRET = hmac.new(
    b"GeniMap session signing key v1",
    BOT_TOKEN.encode("utf-8"),
    hashlib.sha256,
).digest()


class AuthError(Exception):
    """initData yoki sessiya tokeni yaroqsiz bo'lganda ko'tariladi."""


def _telegram_secret_key(bot_token: str) -> bytes:
    """Telegram hujjatlaridagi algoritm: HMAC_SHA256("WebAppData", bot_token)."""
    return hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()


def validate_init_data(
    init_data: str,
    bot_token: str,
    *,
    max_age_seconds: int = INIT_DATA_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Telegram `initData` satrini HMAC-SHA256 orqali tekshiradi.

    Muvaffaqiyatli bo'lsa, `user` kaliti ichida foydalanuvchi ma'lumotlari bo'lgan
    lug'at qaytaradi. Aks holda `AuthError` ko'taradi.
    """
    if not init_data or not isinstance(init_data, str):
        raise AuthError("initData bo'sh")

    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
    except ValueError as exc:
        raise AuthError("initData formati noto'g'ri") from exc

    data = dict(pairs)
    received_hash = data.pop("hash", None)
    if not received_hash:
        raise AuthError("initData ichida hash topilmadi")

    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    calculated_hash = hmac.new(
        _telegram_secret_key(bot_token),
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash.lower()):
        raise AuthError("initData imzosi noto'g'ri")

    try:
        auth_date = int(data.get("auth_date", "0"))
    except (TypeError, ValueError) as exc:
        raise AuthError("auth_date formati noto'g'ri") from exc

    if auth_date <= 0:
        raise AuthError("auth_date topilmadi")

    now = int(time.time())
    if auth_date - now > 300:
        raise AuthError("auth_date kelajakda — soatni tekshiring")
    if max_age_seconds > 0 and now - auth_date > max_age_seconds:
        raise AuthError("initData eskirgan, Mini App'ni qaytadan oching")

    raw_user = data.get("user")
    if not raw_user:
        raise AuthError("initData ichida user ma'lumoti yo'q")

    try:
        user_payload = json.loads(raw_user)
    except json.JSONDecodeError as exc:
        raise AuthError("user ma'lumoti JSON emas") from exc

    if not isinstance(user_payload, dict) or not isinstance(user_payload.get("id"), int):
        raise AuthError("user ma'lumoti to'liq emas")

    validated: dict[str, Any] = dict(data)
    validated["user"] = user_payload
    return validated


def create_session_token(telegram_id: int) -> tuple[str, int]:
    """Imzolangan sessiya tokenini va uning amal qilish muddatini qaytaradi."""
    expires_at = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"{int(telegram_id)}:{expires_at}"
    signature = hmac.new(
        _SESSION_SECRET,
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    raw = base64.urlsafe_b64encode(f"{payload}:{signature}".encode("utf-8")).decode("ascii")
    return raw.rstrip("="), expires_at


def parse_session_token(token: str) -> int:
    """Sessiya tokenini tekshiradi va telegram_id'ni qaytaradi."""
    if not token:
        raise AuthError("Token bo'sh")

    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        telegram_id_part, expires_part, signature = raw.split(":")
        telegram_id = int(telegram_id_part)
        expires_at = int(expires_part)
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise AuthError("Token formati noto'g'ri") from exc

    expected = hmac.new(
        _SESSION_SECRET,
        f"{telegram_id}:{expires_at}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, signature):
        raise AuthError("Token imzosi noto'g'ri")
    if expires_at < int(time.time()):
        raise AuthError("Sessiya muddati tugagan, Mini App'ni qaytadan oching")

    return telegram_id


def iso_utc(value: Optional[datetime]) -> Optional[str]:
    """Datetime'ni ISO-8601 UTC satriga aylantiradi (masalan 2026-11-15T10:00:00Z)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


NEARBY_DISTANCE_METRES = 500.0
SEARCH_RESULT_LIMIT = 20
EXCEPTION_SEARCH_LIMIT = 10


def _search_pattern(text: str) -> str:
    """Qidiruv matnini `ILIKE` uchun xavfsiz naqshga aylantiradi.

    Foydalanuvchi kiritgan `%`, `_` va `\\` belgilari joker belgi sifatida
    ishlamaydi — ular oddiy matn sifatida qidiriladi.
    """
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _friend_status_map(
    db: Session, viewer_id: int, target_ids: list[int]
) -> dict[int, str]:
    """Joriy foydalanuvchi va nishonlar orasidagi do'stlik holatlarini qaytaradi."""
    if not target_ids:
        return {}

    rows = db.scalars(
        select(Friendship).where(
            or_(
                and_(
                    Friendship.user_id_1 == int(viewer_id),
                    Friendship.user_id_2.in_(target_ids),
                ),
                and_(
                    Friendship.user_id_2 == int(viewer_id),
                    Friendship.user_id_1.in_(target_ids),
                ),
            )
        )
    ).all()

    statuses: dict[int, str] = {}
    for row in rows:
        other_id = row.user_id_2 if row.user_id_1 == int(viewer_id) else row.user_id_1
        if row.status == FRIENDSHIP_ACCEPTED:
            statuses[other_id] = "accepted"
        elif row.user_id_1 == int(viewer_id):
            statuses.setdefault(other_id, "pending_sent")
        elif row.status == FRIENDSHIP_PENDING:
            statuses.setdefault(other_id, "pending_received")
    return statuses


def serialize_user(
    user: User,
    *,
    is_friend: Optional[bool] = None,
    viewer: Optional[User] = None,
) -> dict[str, Any]:
    """User modelini frontend uchun JSON lug'atga aylantiradi.

    `is_friend` berilsa, javobga shu maydon ham qo'shiladi. `viewer` berilsa
    va foydalanuvchi do'st bo'lsa — `is_nearby`/`distance_m` hisoblanadi.
    Muddati o'tgan vibe hech qachon qaytarilmaydi.
    """
    vibe_text = active_vibe_text(user)
    payload: dict[str, Any] = {
        "telegram_id": user.telegram_id,
        "full_name": user.full_name,
        "username": user.username,
        "lat": user.lat,
        "lng": user.lng,
        "last_updated": iso_utc(user.last_updated),
        "is_ghost": bool(user.is_ghost),
        "avatar_url": user.avatar_url,
        "visibility": user.visibility,
        "vibe_text": vibe_text,
        "vibe_expires_at": iso_utc(user.vibe_expires_at) if vibe_text else None,
        "referral_count": int(user.referral_count or 0),
        "is_pioneer": is_pioneer(user),
        "is_nearby": False,
        "distance_m": None,
    }
    if is_friend is not None:
        payload["is_friend"] = bool(is_friend)

    if (
        viewer is not None
        and is_friend
        and viewer.lat is not None
        and viewer.lng is not None
        and user.lat is not None
        and user.lng is not None
        and viewer.telegram_id != user.telegram_id
    ):
        distance = haversine_m(viewer.lat, viewer.lng, user.lat, user.lng)
        payload["distance_m"] = int(round(distance))
        payload["is_nearby"] = distance <= NEARBY_DISTANCE_METRES

    return payload


def serialize_ad(ad: Ad, seen_ids: set[int]) -> dict[str, Any]:
    """Reklamani frontend uchun JSON lug'atga aylantiradi."""
    image_path = None
    if ad.image_file_id:
        image_path = "/ad_image/" + urllib.parse.quote(ad.image_file_id, safe="")
    return {
        "id": ad.id,
        "title": ad.title,
        "description": ad.description,
        "image_file_id": ad.image_file_id,
        "image_url": ad.image_url,
        "image_path": image_path,
        "cta_text": ad.cta_text,
        "cta_url": ad.cta_url,
        "is_seen": ad.id in seen_ids,
        "created_at": iso_utc(ad.created_at),
    }


def _exception_lists(db: Session, owner_id: int) -> dict[str, Any]:
    """Foydalanuvchining ikkala istisno ro'yxatini frontend formatida qaytaradi."""
    never = get_visibility_exception_users(db, owner_id, EXCEPTION_NEVER_SHARE)
    always = get_visibility_exception_users(db, owner_id, EXCEPTION_ALWAYS_SHARE)
    return {
        "never_share": [serialize_profile(item) for item in never],
        "always_share": [serialize_profile(item) for item in always],
        "counts": {
            "never_share": len(never),
            "always_share": len(always),
        },
    }


def serialize_profile(user: User) -> dict[str, Any]:
    """Faqat ochiq profil maydonlarini qaytaradi (koordinatalarsiz).

    Hali do'st bo'lmagan so'rovchining joylashuvi oshkor bo'lmasligi uchun
    kelgan so'rovlar va qabul javobida shu serializer ishlatiladi.
    """
    return {
        "telegram_id": user.telegram_id,
        "full_name": user.full_name,
        "username": user.username,
        "avatar_url": user.avatar_url,
    }


def current_user(
    authorization: Annotated[Optional[str], Header()] = None,
    db: Session = Depends(get_db),
) -> User:
    """`Authorization: Bearer <token>` sarlavhasi orqali joriy foydalanuvchini topadi."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Avtorizatsiya talab qilinadi")

    token = authorization.split(" ", 1)[1].strip()
    try:
        telegram_id = parse_session_token(token)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    user = get_user_by_telegram_id(db, telegram_id)
    if user is None:
        raise HTTPException(status_code=401, detail="Foydalanuvchi bazada topilmadi, qaytadan /auth qiling")

    return user


class AuthRequest(BaseModel):
    """POST /auth tanasi: initData va ixtiyoriy `start_param` (masalan `inv_123`)."""

    init_data: str = Field(min_length=1, max_length=8192)
    start_param: Optional[str] = Field(default=None, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def accept_camel_case(cls, data: Any) -> Any:
        """`initData`/`startParam` kelsa, ularni snake_case maydonlariga ko'chiradi."""
        if not isinstance(data, dict):
            return data

        normalized = data
        if "init_data" not in normalized and "initData" in normalized:
            normalized = {**normalized, "init_data": normalized["initData"]}
        if "start_param" not in normalized and "startParam" in normalized:
            normalized = {**normalized, "start_param": normalized["startParam"]}
        return normalized


class LocationUpdate(BaseModel):
    """POST /update_location tanasi.

    `circle_id` ixtiyoriy: qaysi doira rejimida yuborilayotganini bildiradi.
    Shu doirada ulashish o'chirilgan bo'lsa, server joylashuvni saqlamaydi.
    """

    model_config = ConfigDict(allow_inf_nan=False)

    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    circle_id: Optional[int] = Field(default=None, ge=1, le=2_147_483_647)


class PingRequest(BaseModel):
    """POST /ping_user tanasi."""

    target_telegram_id: int = Field(gt=0, le=9_007_199_254_740_991)


class AddFriendRequest(BaseModel):
    """POST /add_friend tanasi (target_tg_id yoki target_telegram_id)."""

    target_tg_id: int = Field(gt=0, le=9_007_199_254_740_991)

    @model_validator(mode="before")
    @classmethod
    def accept_long_form(cls, data: Any) -> Any:
        """`target_telegram_id` yuborilsa, uni `target_tg_id` ga ko'chiradi."""
        if (
            isinstance(data, dict)
            and "target_tg_id" not in data
            and "target_telegram_id" in data
        ):
            return {**data, "target_tg_id": data["target_telegram_id"]}
        return data


class FriendRequestReply(BaseModel):
    """POST /accept_friend va /decline_friend tanasi.

    So'rovni yuborgan foydalanuvchining Telegram ID'si. Qulaylik uchun
    `sender_telegram_id`, `from_tg_id`, `from_telegram_id` ham qabul qilinadi.
    """

    sender_tg_id: int = Field(gt=0, le=9_007_199_254_740_991)

    @model_validator(mode="before")
    @classmethod
    def accept_long_form(cls, data: Any) -> Any:
        """Uzun nomli maydonlarni `sender_tg_id` ga ko'chiradi."""
        if isinstance(data, dict) and "sender_tg_id" not in data:
            for key in ("sender_telegram_id", "from_tg_id", "from_telegram_id"):
                if key in data:
                    return {**data, "sender_tg_id": data[key]}
        return data


class SettingsUpdate(BaseModel):
    """POST /update_settings tanasi: 'all' | 'friends' | 'none'."""

    visibility: Literal["all", "friends", "none"]


class VisibilityExceptionRequest(BaseModel):
    """POST /visibility_exceptions tanasi (target_tg_id yoki target_telegram_id)."""

    target_tg_id: int = Field(gt=0, le=9_007_199_254_740_991)
    mode: Literal["never_share", "always_share"]

    @model_validator(mode="before")
    @classmethod
    def accept_long_form(cls, data: Any) -> Any:
        """`target_telegram_id` yuborilsa, uni `target_tg_id` ga ko'chiradi."""
        if (
            isinstance(data, dict)
            and "target_tg_id" not in data
            and "target_telegram_id" in data
        ):
            return {**data, "target_tg_id": data["target_telegram_id"]}
        return data


class VibeUpdate(BaseModel):
    """POST /update_vibe tanasi: matn va ISO-8601 tugash vaqti.

    `text` bo'sh yuborilsa — vibe tozalanadi.
    """

    text: str = Field(default="", max_length=120)
    expires_at: Optional[datetime] = None

    @model_validator(mode="after")
    def validate_expiry(self) -> "VibeUpdate":
        """Matn bo'lsa tugash vaqti kelajakda va 7 kundan oshmagan bo'lsin."""
        if not self.text.strip():
            return self
        if self.expires_at is None:
            raise ValueError("expires_at majburiy — vibe qancha vaqtga qo'yilishini belgilang")

        expires = as_utc(self.expires_at)
        now = utcnow()
        if expires is None or expires <= now:
            raise ValueError("expires_at kelajakdagi vaqt bo'lishi kerak")
        if expires > now + timedelta(days=7):
            raise ValueError("expires_at 7 kundan uzoq bo'lishi mumkin emas")
        self.expires_at = expires
        return self


class CircleCreate(BaseModel):
    """POST /circles tanasi: custom doira nomi va emojisi."""

    name: str = Field(min_length=1, max_length=CIRCLE_NAME_MAX)
    emoji: Optional[str] = Field(default=None, max_length=8)


class CircleUpdate(BaseModel):
    """PATCH /circles/{id} tanasi: nom, emoji va ulashish holati."""

    name: Optional[str] = Field(default=None, max_length=CIRCLE_NAME_MAX)
    emoji: Optional[str] = Field(default=None, max_length=8)
    is_sharing_enabled: Optional[bool] = None


class CircleInvite(BaseModel):
    """POST /circles/{id}/invite tanasi: Telegram ID yoki @username."""

    target_tg_id: Optional[int] = Field(
        default=None, gt=0, le=9_007_199_254_740_991
    )
    username: Optional[str] = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def require_target(self) -> "CircleInvite":
        """Kamida bitta nishon (ID yoki username) bo'lishini ta'minlaydi."""
        if self.target_tg_id is None and not (self.username or "").strip():
            raise ValueError("target_tg_id yoki username yuborilishi kerak")
        return self


class CircleRespond(BaseModel):
    """POST /circles/{id}/respond tanasi."""

    action: Literal["accept", "decline"]


def serialize_circle(
    circle: Circle, *, member_count: int = 0, pending_count: int = 0
) -> dict[str, Any]:
    """Doirani frontend uchun JSON lug'atga aylantiradi."""
    return {
        "id": circle.id,
        "name": circle.name,
        "emoji": circle.emoji,
        "kind": circle.kind,
        "is_default": bool(circle.is_default),
        "is_public_mode": bool(circle.is_public_mode),
        "is_sharing_enabled": bool(circle.is_sharing_enabled),
        "member_count": int(member_count),
        "pending_count": int(pending_count),
        "created_at": iso_utc(circle.created_at),
    }


def _circles_state(db: Session, user: User) -> dict[str, Any]:
    """Foydalanuvchining barcha doiralari va kelgan takliflari holati."""
    circles = ensure_default_circles(db, user.telegram_id)
    circle_ids = [circle.id for circle in circles]
    accepted = get_circle_member_counts(db, circle_ids)
    pending = get_circle_member_counts(db, circle_ids, CIRCLE_MEMBER_PENDING)
    invitations = get_pending_circle_invitations(db, user.telegram_id)
    invite_counts = get_circle_member_counts(
        db, [circle.id for _, circle, _ in invitations]
    )
    public_circle = next((item for item in circles if item.is_public_mode), None)
    return {
        "status": "ok",
        "server_time": iso_utc(utcnow()),
        "circles": [
            serialize_circle(
                circle,
                member_count=accepted.get(circle.id, 0),
                pending_count=pending.get(circle.id, 0),
            )
            for circle in circles
        ],
        "pending_invites": [
            {
                "circle": serialize_circle(
                    circle, member_count=invite_counts.get(circle.id, 0)
                ),
                "owner": serialize_profile(owner),
                "invited_at": iso_utc(member.created_at),
            }
            for member, circle, owner in invitations
        ],
        "limits": {
            "custom_circles": CIRCLE_MAX_CUSTOM,
            "members_per_circle": CIRCLE_MAX_MEMBERS,
        },
        "public_sharing": bool(public_circle.is_sharing_enabled) if public_circle else False,
    }


def _owned_circle_or_404(db: Session, user: User, circle_id: int) -> Circle:
    """Faqat o'z doirasini qaytaradi; boshqaning doirasi 404 bo'ladi."""
    circle = get_circle(db, circle_id)
    if circle is None or circle.owner_id != user.telegram_id:
        raise HTTPException(status_code=404, detail="Doira topilmadi")
    return circle


async def _run_bot_polling() -> None:
    """Aiogram Long Polling'ni fon vazifasi sifatida yurgizadi."""
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except asyncio.CancelledError:
        logger.info("Bot polling to'xtatildi")
        raise
    except Exception:
        logger.exception("Bot polling kutilmagan xato bilan to'xtadi")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Bazani tayyorlaydi va botni FastAPI bilan birga ishga tushiradi."""
    init_db()
    polling_task = asyncio.create_task(_run_bot_polling(), name="genimap-bot-polling")
    app.state.polling_task = polling_task
    logger.info("GeniMap ishga tushdi — WebApp: %s", WEBAPP_URL)
    try:
        yield
    finally:
        polling_task.cancel()
        with suppress(asyncio.CancelledError):
            await polling_task
        with suppress(Exception):
            await bot.session.close()


app = FastAPI(
    title="GeniMap",
    description="Telegram Mini App orqali ishlaydigan ijtimoiy lokatsiya xizmati (MVP).",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def validation_error_response(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """422 javobi har qanday kiritilgan qiymatda ham JSON bo'lib qolishini ta'minlaydi.

    Standart xato javobi so'rov qiymatini qaytaradi; `lat: Infinity` yoki `NaN`
    kabi JSON bo'lmagan sonlar serializatsiyada yiqilib, 500 berardi.
    """
    if request.url.path == "/meet_bridge":
        return JSONResponse(status_code=422, content={"detail": "Uchrashuv so‘rovi yaroqsiz."},
                            headers={"Cache-Control": "no-store"})
    errors = jsonable_encoder(exc.errors())
    try:
        json.dumps(errors, allow_nan=False)
    except (TypeError, ValueError):
        errors = [
            {
                "loc": list(error.get("loc", ())),
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()
        ]

    logger.info("Validatsiya xatosi: %s %s", request.method, request.url.path)
    return JSONResponse(status_code=422, content={"detail": errors})


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    """Mini App frontendini qaytaradi."""
    if not INDEX_FILE.is_file():
        raise HTTPException(status_code=500, detail="templates/index.html topilmadi")
    return FileResponse(
        INDEX_FILE,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/meeting-bridge.js", include_in_schema=False)
def meeting_bridge_asset() -> FileResponse:
    return FileResponse(INDEX_FILE.with_name("meeting-bridge.js"), media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


@app.post("/meet_bridge", include_in_schema=False)
def meeting_bridge(payload: MeetingBridgeInput, db: Session = Depends(get_db)) -> JSONResponse:
    """An isolated launch validates Telegram identity without touching GPS or normal auth."""
    pattern = PAIR_KEY if payload.action == "pair" else MEETING_KEY
    if not pattern.fullmatch(payload.token):
        raise HTTPException(422, "Uchrashuv havolasi yaroqsiz.")
    try:
        validated = validate_init_data(payload.init_data, BOT_TOKEN,
                                       max_age_seconds=600 if payload.action == "pair" else 3600)
    except AuthError:
        raise HTTPException(401, "Telegram tasdig‘i eskirgan yoki yaroqsiz. Havolani qayta oching.") from None
    if not hmac.compare_digest(str(validated.get("start_param", "")).encode(), payload.token.encode()):
        raise HTTPException(403, "Ushbu havolani GeniMeet’dan Telegram ichida qayta oching.")
    telegram_id = validated["user"]["id"]
    if type(telegram_id) is not int or not 0 < telegram_id < 2**52:
        raise HTTPException(401, "Telegram hisobi yaroqsiz.")
    if get_user_by_telegram_id(db, telegram_id) is None:
        raise HTTPException(409, "Avval odatdagi GeniMap’ni bir marta oching, keyin bu havolani qayta oching.")
    db.rollback()  # Don't hold a DB transaction during the HTTPS call.
    action = "friend_target" if payload.action == "friend" else payload.action
    if action == "arrive":
        if payload.version is None:
            raise HTTPException(422, "GeniMeet’dagi joriy kartani qayta oching.")
        result = call_genimeet(action, telegram_id, payload.token[4:], payload.version)
    else:
        result = call_genimeet(action, telegram_id, payload.token[4:])
    reply: dict[str, Any]
    if payload.action == "pair":
        code = result.get("code")
        if not isinstance(code, str) or len(code) != 8 or not code.isascii() or not code.isdecimal():
            raise HTTPException(503, "Ulanish kodini olib bo‘lmadi. GeniMeet’da yangi havola yarating.")
        reply = {"code": code}
    elif payload.action == "friend":
        target = result.get("telegram_id")
        if type(target) is not int or not 0 < target < 2**52 or target == telegram_id:
            raise HTTPException(403, "Bu uchrashuvdan do‘stlik so‘rovi yuborib bo‘lmaydi.")
        with SessionLocal() as friend_db:
            outcome = create_meeting_friend_request(friend_db, telegram_id, target)
        if outcome == "unavailable":
            raise HTTPException(403, "Bu foydalanuvchiga do‘stlik so‘rovi yuborib bo‘lmaydi.")
        reply = {"status": outcome}
    else:
        try:
            view = MeetingBridgeView.model_validate(result)
            if view.map_available and (view.lat is None or view.lng is None):
                raise ValueError("Meeting pin missing")
            reply = view.model_dump()
            if not view.map_available:
                reply.update(lat=None, lng=None)
        except (ValidationError, ValueError):
            raise HTTPException(503, "GeniMeet uchrashuv holatini yubora olmadi.") from None
    return JSONResponse(reply, headers={"Cache-Control": "no-store"})


@app.get("/map_config", include_in_schema=False)
def map_config() -> JSONResponse:
    """Mini App xaritasiga tile konfiguratsiyasini beradi.

    Kalit environment'da bo'lmasa yoki keyinroq bekor qilinsa, frontend
    OSM standart tile'lariga o'tadi.
    """
    if CARTO_API_KEY:
        payload = {
            "provider": "carto",
            "tile_url": carto_tile_url("dark_all"),
            "fallback_tile_url": carto_tile_url("voyager"),
            "fallback_filter": "invert",
            "retina": True,
            "max_zoom": 20,
            "attribution": CARTO_ATTRIBUTION,
        }
    else:
        payload = {
            "provider": "osm",
            "tile_url": OSM_TILE_URL,
            "fallback_tile_url": "",
            "fallback_filter": "",
            "retina": False,
            "max_zoom": 19,
            "attribution": OSM_ATTRIBUTION,
        }
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@app.post("/auth")
def auth(payload: AuthRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Telegram initData'ni tekshiradi, foydalanuvchini bazaga yozadi va token beradi."""
    try:
        validated = validate_init_data(payload.init_data, BOT_TOKEN)
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    tg_user = validated["user"]
    telegram_id = int(tg_user["id"])

    first_name = str(tg_user.get("first_name") or "").strip()
    last_name = str(tg_user.get("last_name") or "").strip()
    full_name = " ".join(part for part in (first_name, last_name) if part) or "GeniMap foydalanuvchisi"

    username_raw = tg_user.get("username")
    username = str(username_raw).strip() if username_raw else None
    if username:
        username = username.lstrip("@")[:64]

    avatar_raw = tg_user.get("photo_url")
    avatar_url = str(avatar_raw)[:512] if avatar_raw else None

    user = upsert_user(
        db,
        telegram_id=telegram_id,
        full_name=full_name[:255],
        username=username,
        avatar_url=avatar_url,
    )

    touch_user_activity(db, user)
    # Doira rejimlari darhol ishlashi uchun sukut doiralarni tayyorlaymiz.
    ensure_default_circles(db, user.telegram_id)

    # Mini App `inv_<id>` start_param bilan ochilgan bo'lsa, referalni qo'llaymiz.
    referrer = apply_referral(db, user, parse_referral_param(payload.start_param))
    if referrer is not None:
        logger.info(
            "Referal qo'llanildi: %s ← %s (jami %s ta)",
            referrer.telegram_id,
            user.telegram_id,
            referrer.referral_count,
        )

    token, expires_at = create_session_token(telegram_id)
    logger.info("Avtorizatsiya: %s (@%s)", telegram_id, username or "username yo'q")

    return {
        "status": "ok",
        "token": token,
        "token_type": "Bearer",
        "expires_at": iso_utc(datetime.fromtimestamp(expires_at, tz=timezone.utc)),
        "user": serialize_user(user),
        "webapp_url": WEBAPP_URL,
    }


@app.post("/update_location")
def update_location(
    payload: LocationUpdate,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Joriy foydalanuvchining lat/lng/last_updated qiymatlarini yangilaydi.

    `circle_id` yuborilgan bo'lsa, shu doiradagi ulashish holati tekshiriladi:
    o'chirilgan bo'lsa joylashuv saqlanmaydi (doira darajasidagi maxfiylik).
    """
    if payload.circle_id is not None:
        circle = get_circle(db, payload.circle_id)
        if circle is None or circle.owner_id != user.telegram_id:
            raise HTTPException(status_code=404, detail="Doira topilmadi")
        if not circle.is_sharing_enabled:
            return {
                "status": "ignored",
                "reason": "circle_sharing_off",
                "circle_id": circle.id,
                "message": "Bu doirada ulashish o'chirilgan — joylashuv yuborilmadi",
            }

    updated = update_user_location(db, user, payload.lat, payload.lng)
    if not updated:
        return {
            "status": "ignored",
            "reason": "ghost_mode",
            "message": "Sharpa rejimi yoqilgan — lokatsiya saqlanmadi",
        }

    touch_user_activity(db, user)
    return {
        "status": "ok",
        "lat": user.lat,
        "lng": user.lng,
        "last_updated": iso_utc(user.last_updated),
    }


@app.get("/get_users")
def get_users(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
    circle_id: Optional[int] = None,
) -> dict[str, Any]:
    """Simmetriya qoidasi bo'yicha ko'rinadigan foydalanuvchilarni qaytaradi.

    Joriy foydalanuvchi `visibility='none'` bo'lsa — bo'sh ro'yxat qaytadi.
    Har bir nishon faqat ikki tomon ham ruxsat berganda ro'yxatga tushadi.
    `circle_id` berilsa, natija aktiv doira/rejimga mos filtrlanadi.
    """
    circle: Optional[Circle] = None
    if circle_id is not None:
        circle = get_circle(db, int(circle_id))
        if circle is None or circle.owner_id != user.telegram_id:
            raise HTTPException(status_code=404, detail="Doira topilmadi")

    friend_ids = get_friend_ids(db, user.telegram_id)
    visible_users = get_visible_users(db, user)
    if circle is not None:
        visible_users = filter_users_for_circle(db, user, visible_users, circle)
    relations = get_visibility_relations(db, user.telegram_id)
    users: list[dict[str, Any]] = []
    for item in visible_users:
        payload = serialize_user(
            item,
            is_friend=item.telegram_id in friend_ids,
            viewer=user,
        )
        # Frontend shu belgi orqali "Hech kimga" rejimidagi odamga ham
        # (faqat always_share ruxsat bergan bo'lsa) joy nomini ko'rsatadi.
        payload["always_share"] = relations.is_always(item.telegram_id)
        users.append(payload)
    return {
        "status": "ok",
        "server_time": iso_utc(utcnow()),
        "visibility": user.visibility,
        "circle": (
            serialize_circle(
                circle,
                member_count=get_circle_member_counts(db, [circle.id]).get(
                    circle.id, 0
                ),
            )
            if circle is not None
            else None
        ),
        "count": len(users),
        "users": users,
    }


@app.get("/search_users")
def search_users(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
    q: str = "",
) -> dict[str, Any]:
    """Xaritada ko'rinadigan odamlarni ism yoki @username bo'yicha qidiradi.

    Faqat simmetriya qoidasi bo'yicha ko'rinadigan (ya'ni `get_visible_users`
    qaytargan) va joriy foydalanuvchining o'zidan boshqa odamlar qaytadi.
    `visibility='none'` bo'lsa — doim bo'sh ro'yxat. Qidiruv `ILIKE` bilan
    `full_name` va `username` ustunlarida bajariladi.
    """
    query = (q or "").strip().lstrip("@").strip()

    def empty(message: str) -> dict[str, Any]:
        return {
            "status": "ok",
            "query": query,
            "server_time": iso_utc(utcnow()),
            "visibility": user.visibility,
            "count": 0,
            "users": [],
            "message": message,
        }

    if not query:
        return empty("Ism yoki @username yozing — xaritadagi odamlarni topamiz.")

    visible_ids = [
        item.telegram_id
        for item in get_visible_users(db, user)
        if item.telegram_id != user.telegram_id
    ]
    if not visible_ids:
        if user.visibility == VISIBILITY_NONE:
            return empty(
                "«Hech kimga» rejimidasiz — qidiruv uchun maxfiylikni «Hammaga» "
                "yoki «Faqat do'stlarga» qilib o'zgartiring. «Har doim ulashish» "
                "ro'yxatidagi odamlar bundan mustasno."
            )
        return empty("Hozircha xaritada qidirish mumkin bo'lgan odam yo'q.")

    pattern = _search_pattern(query)
    targets = db.scalars(
        select(User)
        .where(
            User.telegram_id.in_(visible_ids),
            User.telegram_id != user.telegram_id,
            or_(
                User.full_name.ilike(pattern, escape="\\"),
                User.username.ilike(pattern, escape="\\"),
            ),
        )
        .order_by(User.full_name.asc())
        .limit(SEARCH_RESULT_LIMIT)
    ).all()

    friend_ids = get_friend_ids(db, user.telegram_id)
    statuses = _friend_status_map(
        db, user.telegram_id, [target.telegram_id for target in targets]
    )

    relations = get_visibility_relations(db, user.telegram_id)
    users: list[dict[str, Any]] = []
    for target in targets:
        is_friend = target.telegram_id in friend_ids
        payload = serialize_user(target, is_friend=is_friend, viewer=user)
        payload["friend_status"] = statuses.get(
            target.telegram_id, "accepted" if is_friend else "none"
        )
        payload["always_share"] = relations.is_always(target.telegram_id)
        users.append(payload)

    return {
        "status": "ok",
        "query": query,
        "server_time": iso_utc(utcnow()),
        "visibility": user.visibility,
        "count": len(users),
        "users": users,
        "message": "" if users else f"«{query}» bo'yicha hech kim topilmadi.",
    }


@app.post("/ping_user")
async def ping_user(
    payload: PingRequest,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Tanlangan foydalanuvchiga bot orqali "Qayerdasan?" chaqiruvini yuboradi."""
    if payload.target_telegram_id == user.telegram_id:
        raise HTTPException(status_code=400, detail="O'zingizga chaqiruv yubora olmaysiz")

    target = get_user_by_telegram_id(db, payload.target_telegram_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Foydalanuvchi topilmadi")

    delivered = await send_ping_message(
        target_tg_id=target.telegram_id,
        sender_name=user.full_name,
        web_app_url=WEBAPP_URL,
    )

    if not delivered:
        return {
            "status": "undelivered",
            "delivered": False,
            "message": "Xabar yetkazilmadi — foydalanuvchi botni bloklagan bo'lishi mumkin",
        }

    increment_ping_count(db, target)
    return {"status": "ok", "delivered": True, "message": "Chaqiruv yuborildi"}


@app.post("/add_friend")
async def add_friend(
    payload: AddFriendRequest,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Do'stlik so'rovini bazaga yozadi va bot orqali nishonga yuboradi."""
    if payload.target_tg_id == user.telegram_id:
        raise HTTPException(status_code=400, detail="O'zingizga do'stlik so'rovi yubora olmaysiz")

    target = get_user_by_telegram_id(db, payload.target_tg_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Foydalanuvchi topilmadi")

    friendship = create_friend_request(db, user.telegram_id, target.telegram_id)

    if friendship.status == FRIENDSHIP_ACCEPTED:
        return {
            "status": "accepted",
            "request_status": FRIENDSHIP_ACCEPTED,
            "already_friends": True,
            "delivered": False,
            "message": "Siz allaqachon do'stlarsiz",
        }

    delivered = await send_friend_request(
        target_tg_id=target.telegram_id,
        sender_name=user.full_name,
        sender_tg_id=user.telegram_id,
    )

    if not delivered:
        return {
            "status": "undelivered",
            "request_status": friendship.status,
            "already_friends": False,
            "delivered": False,
            "message": "So'rov bazaga yozildi, lekin xabar yetkazilmadi — foydalanuvchi botni bloklagan bo'lishi mumkin",
        }

    return {
        "status": "ok",
        "request_status": friendship.status,
        "already_friends": False,
        "delivered": True,
        "message": "Do'stlik so'rovi yuborildi",
    }


@app.get("/get_requests")
def read_requests(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Joriy foydalanuvchiga kelgan, hali qabul qilinmagan so'rovlarni qaytaradi."""
    senders = get_incoming_requests(db, user.telegram_id)
    payload = [serialize_profile(sender) for sender in senders]
    return {
        "status": "ok",
        "server_time": iso_utc(utcnow()),
        "count": len(payload),
        "requests": payload,
    }


@app.post("/accept_friend")
def accept_friend(
    payload: FriendRequestReply,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Kelgan do'stlik so'rovini qabul qiladi (botdagi tugma bilan bir xil natija)."""
    if payload.sender_tg_id == user.telegram_id:
        raise HTTPException(status_code=400, detail="O'zingizning so'rovingizni qabul qila olmaysiz")

    if not accept_friend_request(db, payload.sender_tg_id, user.telegram_id):
        raise HTTPException(
            status_code=404,
            detail="So'rov topilmadi — u allaqachon qabul qilingan yoki bekor qilingan",
        )

    sender = get_user_by_telegram_id(db, payload.sender_tg_id)
    logger.info("Do'stlik qabul qilindi (API): %s ← %s", user.telegram_id, payload.sender_tg_id)
    return {
        "status": "ok",
        "friend": serialize_profile(sender) if sender else None,
        "message": "Endi siz do'stsiz — xaritada bir-biringizni ko'rasiz",
    }


@app.post("/decline_friend")
def decline_friend(
    payload: FriendRequestReply,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Kelgan do'stlik so'rovini rad etadi va yozuvni o'chiradi."""
    if not decline_friend_request(db, payload.sender_tg_id, user.telegram_id):
        raise HTTPException(
            status_code=404,
            detail="So'rov topilmadi — u allaqachon qabul qilingan yoki bekor qilingan",
        )

    return {"status": "ok", "message": "So'rov rad etildi"}


@app.post("/update_settings")
def update_settings(
    payload: SettingsUpdate,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Foydalanuvchining `visibility` qiymatini yangilaydi."""
    updated = set_user_visibility(db, user, payload.visibility)
    logger.info("Maxfiylik yangilandi: %s → %s", updated.telegram_id, updated.visibility)
    return {
        "status": "ok",
        "visibility": updated.visibility,
        "user": serialize_user(updated),
    }


@app.get("/visibility_exceptions")
def read_visibility_exceptions(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Foydalanuvchining «Hech qachon» va «Har doim» ro'yxatlarini qaytaradi."""
    return {"status": "ok", **_exception_lists(db, user.telegram_id)}


@app.get("/search_visibility_users")
def search_visibility_users(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
    q: str = "",
) -> dict[str, Any]:
    """Istisno ro'yxatiga qo'shish uchun odamlarni ism yoki @username bo'yicha qidiradi.

    Qidiruv visibility rejimidan mustaqil ishlaydi — foydalanuvchi o'zi
    tanlagan har qanday odamni ro'yxatga qo'sha oladi.
    """
    query = (q or "").strip().lstrip("@").strip()
    if not query:
        return {
            "status": "ok",
            "query": query,
            "count": 0,
            "users": [],
            "message": "Ism yoki @username yozing.",
        }

    pattern = _search_pattern(query)
    targets = db.scalars(
        select(User)
        .where(
            User.telegram_id != user.telegram_id,
            or_(
                User.full_name.ilike(pattern, escape="\\"),
                User.username.ilike(pattern, escape="\\"),
            ),
        )
        .order_by(User.full_name.asc())
        .limit(EXCEPTION_SEARCH_LIMIT)
    ).all()

    modes = get_visibility_exception_modes(db, user.telegram_id)
    users: list[dict[str, Any]] = []
    for target in targets:
        item = serialize_profile(target)
        item["exception_mode"] = modes.get(target.telegram_id)
        users.append(item)

    return {
        "status": "ok",
        "query": query,
        "count": len(users),
        "users": users,
        "message": "" if users else f"«{query}» bo'yicha hech kim topilmadi.",
    }


@app.post("/visibility_exceptions")
def upsert_visibility_exception(
    payload: VisibilityExceptionRequest,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Odamni «Hech qachon» yoki «Har doim ulashish» ro'yxatiga qo'shadi.

    Bitta odam faqat bitta ro'yxatda bo'ladi: yangi rejim eskisini almashtiradi.
    """
    if payload.target_tg_id == user.telegram_id:
        raise HTTPException(
            status_code=400, detail="O'zingizni istisnolar ro'yxatiga qo'sha olmaysiz"
        )

    target = get_user_by_telegram_id(db, payload.target_tg_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Foydalanuvchi topilmadi")

    try:
        set_visibility_exception(db, user.telegram_id, target.telegram_id, payload.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info(
        "Istisno yangilandi: %s → %s (%s)",
        user.telegram_id,
        target.telegram_id,
        payload.mode,
    )
    message = (
        "Endi bu odam sizni ko'rmaydi, siz ham uni ko'rmaysiz"
        if payload.mode == EXCEPTION_NEVER_SHARE
        else "Asosiy rejimdan qat'i nazar bu odam sizni ko'radi"
    )
    return {
        "status": "ok",
        "mode": payload.mode,
        "target": serialize_profile(target),
        "message": message,
        **_exception_lists(db, user.telegram_id),
    }


@app.delete("/visibility_exceptions/{target_tg_id}")
def delete_visibility_exception(
    target_tg_id: Annotated[int, PathParam(gt=0, le=9_007_199_254_740_991)],
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Odamni istisnolar ro'yxatidan o'chiradi (ikkala ro'yxatdan ham)."""
    if target_tg_id == user.telegram_id:
        raise HTTPException(status_code=400, detail="Bu amal o'zingizga nisbatan mumkin emas")

    if not remove_visibility_exception(db, user.telegram_id, target_tg_id):
        raise HTTPException(status_code=404, detail="Bu odam istisnolar ro'yxatida yo'q")

    logger.info("Istisno o'chirildi: %s → %s", user.telegram_id, target_tg_id)
    return {
        "status": "ok",
        "target_telegram_id": int(target_tg_id),
        "message": "Ro'yxatdan o'chirildi",
        **_exception_lists(db, user.telegram_id),
    }


# ---------------------------------------------------------------------------
# Doiralar (Circles) — rejimlar, takliflar va a'zolik
# ---------------------------------------------------------------------------


@app.get("/circles")
def read_circles(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Foydalanuvchining doiralari, kelgan takliflari va limitlar."""
    return _circles_state(db, user)


@app.get("/circles/pending")
def read_circle_invitations(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Faqat foydalanuvchiga kelgan kutilayotgan doira takliflari."""
    state = _circles_state(db, user)
    return {
        "status": "ok",
        "server_time": state["server_time"],
        "count": len(state["pending_invites"]),
        "pending_invites": state["pending_invites"],
    }


@app.post("/circles")
def create_new_circle(
    payload: CircleCreate,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Yangi custom doira yaratadi (nomi + emoji)."""
    try:
        circle = create_circle(
            db, user.telegram_id, name=payload.name, emoji=payload.emoji
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info("Doira yaratildi: %s → #%s %s", user.telegram_id, circle.id, circle.name)
    return {
        "status": "ok",
        "circle": serialize_circle(circle),
        "message": f"«{circle.name}» doirasi yaratildi",
        **_circles_state(db, user),
    }


@app.get("/circles/{circle_id}")
def read_circle(
    circle_id: Annotated[int, PathParam(ge=1, le=2_147_483_647)],
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Doira tafsiloti: a'zolar va kutilayotgan takliflar (faqat egasiga)."""
    circle = _owned_circle_or_404(db, user, circle_id)
    members = get_circle_member_users(db, circle.id, CIRCLE_MEMBER_ACCEPTED)
    pending_users = get_circle_member_users(db, circle.id, CIRCLE_MEMBER_PENDING)
    return {
        "status": "ok",
        "circle": serialize_circle(
            circle,
            member_count=len(members),
            pending_count=len(pending_users),
        ),
        "members": [serialize_profile(item) for item in members],
        "pending": [serialize_profile(item) for item in pending_users],
        "is_owner": True,
    }


@app.patch("/circles/{circle_id}")
def patch_circle(
    circle_id: Annotated[int, PathParam(ge=1, le=2_147_483_647)],
    payload: CircleUpdate,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Doira nomini, emojisini yoki ulashish holatini yangilaydi."""
    circle = _owned_circle_or_404(db, user, circle_id)
    try:
        updated = update_circle(
            db,
            circle,
            name=payload.name,
            emoji=payload.emoji,
            is_sharing_enabled=payload.is_sharing_enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if payload.is_sharing_enabled is None:
        message = "Doira yangilandi"
    elif updated.is_public_mode:
        message = (
            "Ommaviy rejimda ulashish yoqildi — endi sizni barcha ko'radi"
            if updated.is_sharing_enabled
            else "Ommaviy rejimda ulashish o'chirildi"
        )
    elif updated.is_sharing_enabled:
        message = f"«{updated.name}» doirasida joylashuv ulashish yoqildi"
    else:
        message = f"«{updated.name}» doirasida joylashuv ulashish o'chirildi"

    logger.info(
        "Doira yangilandi: %s → #%s (sharing=%s)",
        user.telegram_id,
        updated.id,
        updated.is_sharing_enabled,
    )
    return {
        "status": "ok",
        "circle": serialize_circle(updated),
        "message": message,
        **_circles_state(db, user),
    }


@app.delete("/circles/{circle_id}")
def remove_custom_circle(
    circle_id: Annotated[int, PathParam(ge=1, le=2_147_483_647)],
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Faqat o'zi yaratgan custom doirani o'chiradi."""
    circle = _owned_circle_or_404(db, user, circle_id)
    deleted_id = int(circle.id)
    try:
        delete_circle(db, circle)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info("Doira o'chirildi: %s → #%s", user.telegram_id, deleted_id)
    return {
        "status": "ok",
        "deleted_circle_id": deleted_id,
        "message": "Doira o'chirildi",
        **_circles_state(db, user),
    }


@app.post("/circles/{circle_id}/invite")
async def invite_circle_member(
    circle_id: Annotated[int, PathParam(ge=1, le=2_147_483_647)],
    payload: CircleInvite,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Doiraga taklif yuboradi va bot orqali tasdiqlash tugmalarini yetkazadi."""
    circle = _owned_circle_or_404(db, user, circle_id)

    target: Optional[User] = None
    if payload.target_tg_id is not None:
        target = get_user_by_telegram_id(db, payload.target_tg_id)
    else:
        target = find_user_by_username(db, payload.username or "")

    if target is None:
        raise HTTPException(
            status_code=404,
            detail="Foydalanuvchi topilmadi — u avval Mini App'ni ochgan bo'lishi kerak",
        )
    if target.telegram_id == user.telegram_id:
        raise HTTPException(status_code=400, detail="O'zingizni doiraga taklif qilib bo'lmaydi")

    try:
        member, invite_status = invite_to_circle(
            db, circle, user.telegram_id, target.telegram_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    messages = {
        "created": "Taklif yuborildi",
        "resent": "Taklif qayta yuborildi",
        "reactivated": "Taklif qayta yuborildi",
        "already_member": "Bu odam allaqachon doirada",
    }
    message = messages.get(invite_status, "Taklif yuborildi")
    delivered = False
    if invite_status != "already_member":
        delivered = await send_circle_invite(
            target_tg_id=target.telegram_id,
            circle_name=circle.name,
            circle_emoji=circle.emoji,
            owner_name=user.full_name,
            circle_id=circle.id,
            owner_id=user.telegram_id,
        )
        if not delivered:
            message += " — bot xabari yetkazilmadi, Mini App ichida ko'rsatiladi"

    logger.info(
        "Doira taklifi: %s → %s (#%s, %s)",
        user.telegram_id,
        target.telegram_id,
        circle.id,
        invite_status,
    )
    return {
        "status": "ok",
        "invite_status": invite_status,
        "delivered": delivered,
        "target": serialize_profile(target),
        "member_status": member.status,
        "message": message,
        **_circles_state(db, user),
    }


@app.post("/circles/{circle_id}/respond")
def respond_circle_invitation_endpoint(
    circle_id: Annotated[int, PathParam(ge=1, le=2_147_483_647)],
    payload: CircleRespond,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Kelgan doira taklifini qabul qiladi yoki rad etadi."""
    circle = get_circle(db, circle_id)
    if circle is None:
        raise HTTPException(status_code=404, detail="Doira topilmadi")

    member = respond_to_circle_invitation(
        db, circle.id, user.telegram_id, payload.action == "accept"
    )
    if member is None:
        raise HTTPException(
            status_code=404,
            detail="Taklif topilmadi — u allaqachon ko'rib chiqilgan",
        )

    accepted = member.status == CIRCLE_MEMBER_ACCEPTED
    logger.info(
        "Doira taklifiga javob: %s (#%s) → %s",
        user.telegram_id,
        circle.id,
        member.status,
    )
    return {
        "status": "ok",
        "member_status": member.status,
        "circle": serialize_circle(circle),
        "message": (
            f"«{circle.name}» doirasiga qo'shildingiz"
            if accepted
            else "Taklif rad etildi"
        ),
        **_circles_state(db, user),
    }


@app.delete("/circles/{circle_id}/members/{target_tg_id}")
def delete_circle_member(
    circle_id: Annotated[int, PathParam(ge=1, le=2_147_483_647)],
    target_tg_id: Annotated[int, PathParam(gt=0, le=9_007_199_254_740_991)],
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """A'zoni olib tashlash yoki o'z ixtiyori bilan doiradan chiqish."""
    circle = get_circle(db, circle_id)
    if circle is None:
        raise HTTPException(status_code=404, detail="Doira topilmadi")

    target_id = int(target_tg_id)
    if circle.owner_id != user.telegram_id and target_id != user.telegram_id:
        raise HTTPException(status_code=403, detail="Bu amal uchun ruxsat yo'q")
    if target_id == int(circle.owner_id):
        raise HTTPException(status_code=400, detail="Doira egasini o'chirib bo'lmaydi")

    if not remove_circle_member(db, circle.id, target_id):
        raise HTTPException(status_code=404, detail="A'zo topilmadi")

    message = (
        "Doiradan chiqdingiz"
        if target_id == user.telegram_id
        else "A'zo doiradan olib tashlandi"
    )
    logger.info("Doira a'zosi o'chirildi: #%s ← %s", circle.id, target_id)
    return {"status": "ok", "message": message, **_circles_state(db, user)}


@app.get("/circles/{circle_id}/invite_link")
async def circle_invite_link(
    circle_id: Annotated[int, PathParam(ge=1, le=2_147_483_647)],
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Doira uchun bot orqali ishlaydigan taklif havolasi."""
    circle = _owned_circle_or_404(db, user, circle_id)
    link = await build_circle_invite_link(circle.id)
    share_text = f"{circle.emoji} «{circle.name}» — GeniMap'da birga ko'ring"
    return {
        "status": "ok",
        "invite_link": link,
        "share_text": share_text,
        "share_url": build_share_url(link) if link else "",
        "message": "" if link else "Havola tayyorlanmoqda — birozdan keyin urinib ko'ring",
    }


@app.get("/get_friends")
def read_friends(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Joriy foydalanuvchining qabul qilingan do'stlari ro'yxatini qaytaradi.

    `never_share` istisnosidagi do'st ro'yxatda qoladi, lekin uning
    koordinatalari va masofasi oshkor qilinmaydi.
    """
    friends = get_friends(db, user.telegram_id)
    relations = get_visibility_relations(db, user.telegram_id)
    share_flags = get_circle_share_flags(
        db, user.telegram_id, [friend.telegram_id for friend in friends]
    )
    payload: list[dict[str, Any]] = []
    for friend in friends:
        item = serialize_user(friend, is_friend=True, viewer=user)
        item["always_share"] = relations.is_always(friend.telegram_id)
        if relations.is_blocked(friend.telegram_id) or share_flags.get(
            friend.telegram_id, True
        ) is False:
            item.update(
                {
                    "lat": None,
                    "lng": None,
                    "last_updated": None,
                    "is_nearby": False,
                    "distance_m": None,
                }
            )
        payload.append(item)
    return {
        "status": "ok",
        "server_time": iso_utc(utcnow()),
        "count": len(payload),
        "friends": payload,
    }


@app.post("/update_vibe")
def update_vibe(
    payload: VibeUpdate,
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Joriy foydalanuvchining vibe (status) matnini o'rnatadi yoki tozalaydi."""
    text = payload.text.strip()
    if not text:
        set_user_vibe(db, user, "", None)
        logger.info("Vibe tozalandi: %s", user.telegram_id)
        return {
            "status": "cleared",
            "vibe_text": None,
            "vibe_expires_at": None,
            "message": "Vibe o'chirildi",
        }

    # ⚡ Pioneer uchun uzoq muddat bonus, qolganlar uchun 24 soat.
    max_hours = PIONEER_VIBE_HOURS if is_pioneer(user) else 24
    if payload.expires_at is not None and payload.expires_at > utcnow() + timedelta(hours=max_hours):
        detail = f"Vibe muddati {max_hours} soatdan oshmasin"
        if not is_pioneer(user):
            detail += (
                f" — {PIONEER_REFERRAL_THRESHOLD} ta do'st taklif qilib "
                "⚡ Pioneer bo'lsangiz, 48 soatlik variant ochiladi"
            )
        raise HTTPException(status_code=400, detail=detail)

    set_user_vibe(db, user, text, payload.expires_at)
    logger.info("Vibe yangilandi: %s → %s", user.telegram_id, text[:40])
    return {
        "status": "ok",
        "vibe_text": active_vibe_text(user),
        "vibe_expires_at": iso_utc(user.vibe_expires_at),
        "message": "Vibe yoqildi",
    }


@app.get("/ads")
def read_ads(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Faol reklamalarni joriy foydalanuvchi uchun `is_seen` bilan qaytaradi."""
    seen_ids = get_seen_ad_ids(db, user.telegram_id)
    ads = [serialize_ad(ad, seen_ids) for ad in get_active_ads(db)]
    return {
        "status": "ok",
        "server_time": iso_utc(utcnow()),
        "count": len(ads),
        "unseen_count": len([ad for ad in ads if not ad["is_seen"]]),
        "ads": ads,
    }


@app.post("/ads/{ad_id}/view")
def view_ad(
    ad_id: Annotated[int, PathParam(gt=0, le=9_007_199_254_740_991)],
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Reklama ochilganda ko'rish yozuvini qo'shadi (takrorlansa dublikat yo'q)."""
    ad = get_ad_by_id(db, ad_id)
    if ad is None:
        raise HTTPException(status_code=404, detail="Reklama topilmadi")

    created = mark_ad_view(db, user.telegram_id, ad.id)
    return {"status": "ok", "ad_id": ad.id, "is_seen": True, "created": created}


@app.get("/ad_image/{file_id}")
async def ad_image(file_id: str) -> StreamingResponse:
    """Telegram `file_id` bo'yicha rasmni bot API orqali stream qilib qaytaradi."""
    try:
        telegram_file = await bot.get_file(file_id)
        buffer = await bot.download_file(telegram_file.file_path)
    except TelegramAPIError as exc:
        logger.warning("Reklama rasmi olinmadi (%s): %s", file_id, exc)
        raise HTTPException(status_code=404, detail="Rasm topilmadi") from exc

    if buffer is None:
        raise HTTPException(status_code=404, detail="Rasm topilmadi")

    buffer.seek(0)
    media_type = guess_type(telegram_file.file_path or "")[0] or "image/jpeg"
    return StreamingResponse(
        buffer,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/referral_info")
async def referral_info(
    user: Annotated[User, Depends(current_user)],
) -> dict[str, Any]:
    """Joriy foydalanuvchining referal havolasi, soni va bonus holati.

    Mini App `invite_link`/`share_url` orqali Telegram'da ulashadi.
    """
    count = int(user.referral_count or 0)
    pioneer = is_pioneer(user)
    invite_link = await build_invite_link(user.telegram_id)
    friends_needed = max(PIONEER_REFERRAL_THRESHOLD - count, 0)

    return {
        "status": "ok",
        "telegram_id": user.telegram_id,
        "referral_count": count,
        "pioneer_threshold": PIONEER_REFERRAL_THRESHOLD,
        "friends_needed": friends_needed,
        "is_pioneer": pioneer,
        "bonus_vibe_hours": PIONEER_VIBE_HOURS if pioneer else 24,
        "pioneer_vibe_hours": PIONEER_VIBE_HOURS,
        "invite_link": invite_link,
        "share_url": build_share_url(invite_link) if invite_link else "",
        "share_text": SHARE_TEXT,
        "message": (
            f"⚡ Pioneer maqomi faol — {PIONEER_VIBE_HOURS} soatlik Vibe ochiq!"
            if pioneer
            else f"Yana {friends_needed} ta do'st — ⚡ Pioneer va "
            f"{PIONEER_VIBE_HOURS} soatlik Vibe."
        ),
    }


@app.get("/weekly_recap")
def weekly_recap(
    user: Annotated[User, Depends(current_user)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Haftalik xulosa: do'stlar, pinglar, faol kunlar va eng faol vibe."""
    week_start = utcnow() - timedelta(days=7)
    top = top_vibe_since(db, user.telegram_id, week_start)
    friend_ids = get_friend_ids(db, user.telegram_id)
    vibe_text = active_vibe_text(user)
    now = utcnow()

    return {
        "status": "ok",
        "generated_at": iso_utc(now),
        "period_start": iso_utc(week_start),
        "friends_count": len(friend_ids),
        "pings_received": int(user.ping_count or 0),
        "active_days": int(user.active_days or 0),
        "top_vibe": top[0] if top else None,
        "top_vibe_uses": top[1] if top else 0,
        "current_vibe": vibe_text,
        "current_vibe_expires_at": iso_utc(user.vibe_expires_at) if vibe_text else None,
        "message": "Haftalik xulosangiz tayyor",
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        log_level="info",
    )
