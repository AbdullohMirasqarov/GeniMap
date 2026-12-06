"""GeniMap — Aiogram 3.x bot mantig'i.

Bot FastAPI bilan bir xil event loop'da, Long Polling rejimida ishlaydi.
Kerakli muhit o'zgaruvchilari loyiha papkasidagi `.env` faylidan o'qiladi:
    BOT_TOKEN  — @BotFather bergan token
    WEBAPP_URL — Mini App'ning HTTPS manzili (masalan https://genimap.example.uz)
    ADMIN_IDS  — vergul bilan ajratilgan admin Telegram ID'lari (ixtiyoriy)
"""

from __future__ import annotations

import asyncio
import logging
import os
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from aiogram import Bot, Dispatcher, F, Router, html
from dotenv import load_dotenv
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)

from database import (
    PIONEER_REFERRAL_THRESHOLD,
    PIONEER_VIBE_HOURS,
    accept_friend_request,
    apply_referral,
    are_friends,
    create_ad,
    delete_ad,
    ensure_default_circles,
    get_all_users,
    get_circle,
    get_user_by_telegram_id,
    invite_to_circle,
    is_pioneer,
    list_ads_with_stats,
    parse_referral_param,
    respond_to_circle_invitation,
    session_scope,
    toggle_ad_active,
    upsert_user,
)

logger = logging.getLogger("genimap.bot")

# Maxfiy qiymatlar `.env` faylidan o'qiladi. Allaqachon o'rnatilgan muhit
# o'zgaruvchilari ustuvor qoladi (override=False).
load_dotenv(Path(__file__).resolve().parent / ".env", override=False)


def _require_env(name: str) -> str:
    """Majburiy muhit o'zgaruvchisini o'qiydi, bo'lmasa tushunarli xato beradi."""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(
            f"{name} muhit o'zgaruvchisi o'rnatilmagan. "
            f"Uni loyiha papkasidagi .env fayliga yozing (namuna: .env.example)."
        )
    return value


BOT_TOKEN = _require_env("BOT_TOKEN")
WEBAPP_URL = _require_env("WEBAPP_URL").rstrip("/")

def _parse_admin_ids() -> set[int]:
    """`.env`dan admin Telegram ID'larini yig'adi.

    Asosiy manba — vergul bilan ajratilgan `ADMIN_IDS`. Orqaga moslik uchun
    `ADMIN_IDS` bo'sh bo'lsa, eski bitta qiymatli `ADMIN_ID` ham o'qiladi.
    Noto'g'ri (raqam bo'lmagan) bo'laklar jimgina tashlab yuboriladi.
    """

    def parse(raw: str) -> set[int]:
        ids: set[int] = set()
        for chunk in raw.replace(";", ",").split(","):
            value = chunk.strip().lstrip("+")
            if value.isdigit():
                ids.add(int(value))
        return ids

    admin_ids = parse(os.getenv("ADMIN_IDS", ""))
    if admin_ids:
        return admin_ids
    # Orqaga moslik: eski `ADMIN_ID=123456789` formati.
    return parse(os.getenv("ADMIN_ID", ""))


# Admin panel faqat shu ro'yxatdagi Telegram ID egalariga ochiladi. Bo'sh bo'lsa —
# panel hech kimga ko'rinmaydi (`/admin` jimgina e'tiborsiz qoladi).
ADMIN_IDS: set[int] = _parse_admin_ids()

if not WEBAPP_URL.startswith("https://"):
    raise RuntimeError(
        "WEBAPP_URL https:// bilan boshlanishi shart — Telegram Mini App faqat HTTPS manzillarni qabul qiladi."
    )

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)

dp = Dispatcher()
router = Router(name="genimap")
dp.include_router(router)


def _webapp_keyboard() -> InlineKeyboardMarkup:
    """Xaritani ochuvchi inline tugma."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Xaritani ochish 🗺",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                )
            ]
        ]
    )


def _start_keyboard() -> InlineKeyboardMarkup:
    """Asosiy klaviatura: xarita va «Do'stlarni taklif qilish» tugmasi."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Xaritani ochish 🗺",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                )
            ],
            [
                InlineKeyboardButton(
                    text="🎁 Do'stlarni taklif qilish",
                    callback_data="invite",
                )
            ],
        ]
    )


# Taklif qilish matni Mini App'dagi ulashish bilan bir xil bo'lishi kerak.
SHARE_TEXT = (
    "📍 Qayerdasan, nima kayfiyat? Men GeniMap'daman! Xaritada bir-birimizni "
    "ko'rib, jonli kayfiyat (Vibe) ulashamiz. Kirishing bilan avtomatik do'st "
    "bo'lamiz 👇"
)

_bot_username_cache: Optional[str] = None


async def get_bot_username() -> str:
    """Bot username'ini qaytaradi (env yoki Telegram API, natija keshlanadi)."""
    global _bot_username_cache
    if _bot_username_cache:
        return _bot_username_cache

    env_username = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
    if env_username:
        _bot_username_cache = env_username
        return _bot_username_cache

    try:
        me = await bot.get_me()
    except TelegramAPIError as exc:
        logger.warning("Bot username'ini olib bo'lmadi: %s", exc)
        return ""

    _bot_username_cache = (me.username or "").strip()
    return _bot_username_cache


async def build_invite_link(telegram_id: int) -> str:
    """Foydalanuvchining shaxsiy referal havolasini yig'adi."""
    username = await get_bot_username()
    if not username:
        return ""
    return f"https://t.me/{username}?start=inv_{int(telegram_id)}"


def build_share_url(invite_link: str) -> str:
    """Telegram'ning kontaktlarga ulashish oynasini ochuvchi havola."""
    return (
        "https://t.me/share/url?url="
        + urllib.parse.quote(invite_link, safe="")
        + "&text="
        + urllib.parse.quote(SHARE_TEXT, safe="")
    )


# Doira taklif havolasi: `https://t.me/<bot>?start=circle_<id>`.
CIRCLE_START_PREFIX = "circle_"


def parse_circle_param(start_param: Optional[str]) -> Optional[int]:
    """`circle_<id>` start parametridan doira ID'sini ajratadi."""
    raw = (start_param or "").strip()
    if not raw.startswith(CIRCLE_START_PREFIX):
        return None
    try:
        circle_id = int(raw[len(CIRCLE_START_PREFIX) :])
    except (TypeError, ValueError):
        return None
    if not 0 < circle_id <= 2_147_483_647:
        return None
    return circle_id


async def build_circle_invite_link(circle_id: int) -> str:
    """Doira uchun bot orqali ishlaydigan taklif havolasi."""
    username = await get_bot_username()
    if not username:
        return ""
    return f"https://t.me/{username}?start={CIRCLE_START_PREFIX}{int(circle_id)}"


def _circle_invite_text(circle_name: str, circle_emoji: str, owner_name: str) -> str:
    """Doira taklifi xabari matni (egasi va doira nomi bilan)."""
    emoji = circle_emoji or "👥"
    return (
        f"{emoji} <b>{html.quote(owner_name)}</b> sizni "
        f"«{html.quote(circle_name)}» doirasiga taklif qildi!\n\n"
        "Tasdiqlasangiz, xaritada shu doirada bir-biringizni ko'rasiz."
    )


def _circle_invite_keyboard(circle_id: int, owner_id: int) -> InlineKeyboardMarkup:
    """Taklifni tasdiqlash yoki rad etish tugmalari."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Tasdiqlash",
                    callback_data=f"circle_accept_{int(circle_id)}_{int(owner_id)}",
                ),
                InlineKeyboardButton(
                    text="❌ Rad etish",
                    callback_data=f"circle_decline_{int(circle_id)}_{int(owner_id)}",
                ),
            ]
        ]
    )


async def send_circle_invite(
    *,
    target_tg_id: int,
    circle_name: str,
    circle_emoji: str,
    owner_name: str,
    circle_id: int,
    owner_id: int,
) -> bool:
    """Doira taklifini inline tugmalar bilan yuboradi.

    Qaytaradi: `True` — xabar yetkazildi, `False` — yetkazilmadi.
    """
    try:
        await bot.send_message(
            chat_id=int(target_tg_id),
            text=_circle_invite_text(circle_name, circle_emoji, owner_name),
            reply_markup=_circle_invite_keyboard(circle_id, owner_id),
            disable_web_page_preview=True,
        )
        return True
    except TelegramAPIError as exc:
        logger.warning(
            "Doira taklifi yuborilmadi (chat_id=%s): %s", target_tg_id, exc
        )
        return False


async def build_invite_view(telegram_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Taklif ekrani matni va klaviaturasini yig'adi."""
    link = await build_invite_link(telegram_id)
    with session_scope() as session:
        user = get_user_by_telegram_id(session, int(telegram_id))
        count = int(user.referral_count or 0) if user else 0
        pioneer = is_pioneer(user) if user else False

    filled = min(count, PIONEER_REFERRAL_THRESHOLD)
    progress = "▰" * filled + "▱" * (PIONEER_REFERRAL_THRESHOLD - filled)
    lines = [
        "🎁 <b>Do'stlarni taklif qilish</b>",
        "",
        "Shaxsiy havolangiz:",
        f"<code>{html.quote(link) if link else 'Havola tayyorlanmoqda…'}</code>",
        "",
        f"👥 Taklif qilingan do'stlar: <b>{count} ta</b>",
        f"{progress}  {filled} / {PIONEER_REFERRAL_THRESHOLD}",
    ]
    if pioneer:
        lines += [
            "",
            "⚡ <b>Pioneer</b> maqomi faol — xaritada nishon va "
            f"{PIONEER_VIBE_HOURS} soatlik Vibe ochiq!",
        ]
    else:
        left = max(PIONEER_REFERRAL_THRESHOLD - count, 0)
        lines += [
            "",
            f"Yana <b>{left} ta</b> do'st taklif qilsangiz ⚡ <b>Pioneer</b> bo'lasiz: "
            f"profil nishoni va {PIONEER_VIBE_HOURS} soatlik Vibe ochiladi.",
        ]

    buttons: list[list[InlineKeyboardButton]] = []
    if link:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="📤 Do'stga yuborish",
                    url=build_share_url(link),
                )
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton(
                text="Xaritani ochish 🗺",
                web_app=WebAppInfo(url=WEBAPP_URL),
            )
        ]
    )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def notify_referrer(referrer_tg_id: int, invited_name: str) -> None:
    """Taklif qiluvchiga «do'stingiz qo'shildi» xabarini yuboradi."""
    with session_scope() as session:
        referrer = get_user_by_telegram_id(session, int(referrer_tg_id))
        count = int(referrer.referral_count or 0) if referrer else 0

    text = (
        f"🎉 Do'stingiz <b>{html.quote(invited_name)}</b> sizning havolangiz orqali "
        "GeniMap'ga qo'shildi!\n\n"
        f"👥 Takliflar soni: <b>{count} ta</b>"
    )
    if count >= PIONEER_REFERRAL_THRESHOLD:
        text += (
            "\n\n⚡ Siz endi <b>Pioneer</b>siz — xaritada nishon va "
            f"{PIONEER_VIBE_HOURS} soatlik Vibe ochildi!"
        )
    else:
        left = PIONEER_REFERRAL_THRESHOLD - count
        text += (
            f"\n\nYana <b>{left} ta</b> taklif — ⚡ Pioneer maqomi va "
            f"{PIONEER_VIBE_HOURS} soatlik Vibe."
        )

    try:
        await bot.send_message(
            chat_id=int(referrer_tg_id),
            text=text,
            reply_markup=_start_keyboard(),
            disable_web_page_preview=True,
        )
    except TelegramAPIError as exc:
        logger.warning("Referal xabari yuborilmadi (chat_id=%s): %s", referrer_tg_id, exc)


async def _send_circle_start_prompt(message: Message, tg_user: Any, circle_id: int) -> None:
    """Doira taklif havolasi orqali kelganda tasdiqlash tugmalarini yuboradi."""
    owner_id = 0
    owner_name = "Do'stingiz"
    circle_name = ""
    circle_emoji = "👥"
    invite_status = ""
    error = ""

    with session_scope() as session:
        ensure_default_circles(session, int(tg_user.id))
        circle = get_circle(session, int(circle_id))
        if circle is None:
            error = "Havola eskirgan — doira topilmadi."
        elif int(circle.owner_id) == int(tg_user.id):
            error = "Bu sizning shaxsiy doirangiz — taklif kerak emas."
        else:
            owner = get_user_by_telegram_id(session, int(circle.owner_id))
            owner_id = int(circle.owner_id)
            owner_name = owner.full_name if owner and owner.full_name else owner_name
            circle_name = circle.name
            circle_emoji = circle.emoji or "👥"
            try:
                _, invite_status = invite_to_circle(
                    session, circle, owner_id, int(tg_user.id)
                )
            except ValueError as exc:
                error = str(exc)

    if error:
        await message.answer(f"⚠️ {html.quote(error)}", reply_markup=_webapp_keyboard())
        return

    if invite_status == "already_member":
        await message.answer(
            f"✅ Siz allaqachon «{html.quote(circle_name)}» doiradasiz.",
            reply_markup=_webapp_keyboard(),
        )
        return

    await message.answer(
        _circle_invite_text(circle_name, circle_emoji, owner_name),
        reply_markup=_circle_invite_keyboard(circle_id, owner_id),
        disable_web_page_preview=True,
    )


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """/start — xush kelibsiz xabari va Mini App tugmasi.

    `/start inv_<referrer_id>` orqali kelganda referal saqlanadi va taklif
    qiluvchiga bot orqali xabar yuboriladi.
    """
    if message.from_user is None:
        return

    tg_user = message.from_user
    start_param = ""
    if message.text:
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1:
            start_param = parts[1].strip()

    # `circle_<id>` havolasi — doiraga taklif oqimi referaldan ustuvor.
    circle_id = parse_circle_param(start_param)
    if circle_id is not None:
        await _send_circle_start_prompt(message, tg_user, circle_id)
        return

    referrer_tg_id: Optional[int] = None
    with session_scope() as session:
        user = upsert_user(
            session,
            telegram_id=int(tg_user.id),
            full_name=(tg_user.full_name or "GeniMap foydalanuvchisi")[:255],
            username=((tg_user.username or "").strip().lstrip("@")[:64] or None),
        )
        referrer = apply_referral(session, user, parse_referral_param(start_param))
        if referrer is not None:
            referrer_tg_id = int(referrer.telegram_id)

    if referrer_tg_id is not None:
        await notify_referrer(referrer_tg_id, tg_user.full_name or "Do'stingiz")

    name = html.quote(tg_user.full_name)
    text = (
        f"👋 Salom, <b>{name}</b>! GeniMap'ga xush kelibsiz 🗺\n\n"
        "Bu yerda siz do'stlaringiz qayerdaligini real vaqtda ko'rishingiz mumkin. "
        "Xaritani oching va o'z joylashuvingizni ulashing!\n\n"
        "🎁 Do'stlaringizni taklif qiling — 3 ta do'st uchun ⚡ Pioneer maqomi va "
        f"{PIONEER_VIBE_HOURS} soatlik Vibe ochiladi."
    )

    await message.answer(
        text,
        reply_markup=_start_keyboard(),
        disable_web_page_preview=True,
    )


@router.message(Command("invite"))
async def cmd_invite(message: Message) -> None:
    """/invite — shaxsiy referal havolasi va ulashish tugmasi."""
    if message.from_user is None:
        return

    text, keyboard = await build_invite_view(message.from_user.id)
    await message.answer(
        text,
        reply_markup=keyboard,
        disable_web_page_preview=True,
    )


@router.callback_query(F.data == "invite")
async def invite_button(callback: CallbackQuery) -> None:
    """«🎁 Do'stlarni taklif qilish» inline tugmasi."""
    if callback.from_user is None:
        await callback.answer()
        return

    text, keyboard = await build_invite_view(callback.from_user.id)
    await callback.answer()
    if isinstance(callback.message, Message):
        try:
            await callback.message.answer(
                text,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        except TelegramAPIError as exc:
            logger.info("Taklif xabarini yuborib bo'lmadi: %s", exc)


async def send_ping_message(target_tg_id: int, sender_name: str, web_app_url: str) -> bool:
    """Foydalanuvchiga "ping" (chaqiruv) xabarini yuboradi.

    Qaytaradi: `True` — xabar yetkazildi, `False` — yetkazilmadi
    (foydalanuvchi botni bloklagan, chat topilmadi va h.k.).
    """
    safe_sender = html.quote(sender_name)
    text = (
        f"👀 Do'stingiz <b>{safe_sender}</b> sizni xaritada qidiryapti!\n\n"
        "📍 Qayerdasiz? Xaritaga kirib joylashuvingizni yangilang."
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Xaritani ochish 🗺",
                    web_app=WebAppInfo(url=web_app_url),
                )
            ]
        ]
    )

    try:
        await bot.send_message(
            chat_id=target_tg_id,
            text=text,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return True
    except TelegramAPIError as exc:
        logger.warning("Ping yuborilmadi (chat_id=%s): %s", target_tg_id, exc)
        return False


async def send_friend_request(
    target_tg_id: int, sender_name: str, sender_tg_id: int
) -> bool:
    """Foydalanuvchiga do'stlik taklifini inline tugma bilan yuboradi.

    Qaytaradi: `True` — xabar yetkazildi, `False` — yetkazilmadi
    (foydalanuvchi botni bloklagan, chat topilmadi va h.k.).
    """
    safe_sender = html.quote(sender_name)
    text = (
        f"🔔 <b>{safe_sender}</b> siz bilan GeniMap'da do'stlashmoqchi!\n\n"
        "Do'stlashsangiz, xaritada bir-biringizni aniq ko'ra olasiz."
    )
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Qabul qilish",
                    callback_data=f"accept_friend_{int(sender_tg_id)}",
                )
            ]
        ]
    )

    try:
        await bot.send_message(
            chat_id=target_tg_id,
            text=text,
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return True
    except TelegramAPIError as exc:
        logger.warning(
            "Do'stlik so'rovi yuborilmadi (chat_id=%s): %s", target_tg_id, exc
        )
        return False


@router.callback_query(F.data.startswith("accept_friend_"))
async def handle_accept_friend(callback: CallbackQuery) -> None:
    """`accept_friend_<sender_tg_id>` callback'ini qayta ishlaydi."""
    if callback.from_user is None or not callback.data:
        await callback.answer(
            "So'rovni qayta ishlab bo'lmadi. Iltimos, qaytadan urinib ko'ring.",
            show_alert=True,
        )
        return

    raw_sender_id = callback.data[len("accept_friend_") :]
    try:
        sender_tg_id = int(raw_sender_id)
    except (TypeError, ValueError):
        await callback.answer("So'rov ma'lumoti buzuq. Qaytadan urinib ko'ring.", show_alert=True)
        return

    recipient_tg_id = int(callback.from_user.id)
    if sender_tg_id == recipient_tg_id:
        await callback.answer("O'zingizni do'stga qo'shib bo'lmaydi 😅", show_alert=True)
        return

    with session_scope() as session:
        already_friends = are_friends(session, sender_tg_id, recipient_tg_id)
        accepted = already_friends or accept_friend_request(
            session, sender_tg_id, recipient_tg_id
        )
        sender = get_user_by_telegram_id(session, sender_tg_id)
        sender_name = sender.full_name if sender and sender.full_name else "Do'stingiz"

    if not accepted:
        await callback.answer(
            "So'rov topilmadi — u allaqachon qabul qilingan yoki bekor qilingan.",
            show_alert=True,
        )
        return

    safe_name = html.quote(sender_name)
    if isinstance(callback.message, Message):
        if already_friends:
            done_text = (
                f"😊 Siz allaqachon <b>{safe_name}</b> bilan do'stsiz.\n\n"
                "Xaritadan uni topib ko'ring 👇"
            )
        else:
            done_text = (
                f"🎉 Zo'r! Siz endi <b>{safe_name}</b> bilan do'stsiz. "
                "Xaritaga kirib uni toping!"
            )
        try:
            await callback.message.edit_text(
                done_text,
                reply_markup=_webapp_keyboard(),
            )
        except TelegramAPIError as exc:
            logger.info("Do'stlik xabarini tahrirlab bo'lmadi: %s", exc)

    await callback.answer()


def _parse_circle_callback(data: str, prefix: str) -> Optional[tuple[int, int]]:
    """`circle_accept_<circle_id>_<owner_id>` callback ma'lumotini ajratadi."""
    raw = (data or "")[len(prefix) :]
    parts = raw.split("_")
    if len(parts) != 2:
        return None
    try:
        circle_id = int(parts[0])
        owner_id = int(parts[1])
    except (TypeError, ValueError):
        return None
    if not (0 < circle_id <= 2_147_483_647):
        return None
    if not (0 < owner_id <= 9_007_199_254_740_991):
        return None
    return circle_id, owner_id


async def _handle_circle_response(
    callback: CallbackQuery, prefix: str, accept: bool
) -> None:
    """Doira taklifiga bot tugmasi orqali javob berish."""
    if callback.from_user is None or not callback.data:
        await callback.answer("Taklifni qayta ishlab bo'lmadi.", show_alert=True)
        return

    parsed = _parse_circle_callback(callback.data, prefix)
    if parsed is None:
        await callback.answer("Taklif ma'lumoti buzuq.", show_alert=True)
        return

    circle_id, owner_id = parsed
    user_id = int(callback.from_user.id)
    circle_name = ""
    owner_name = "Do'stingiz"
    responded = False

    with session_scope() as session:
        circle = get_circle(session, circle_id)
        if circle is not None and int(circle.owner_id) == owner_id:
            member = respond_to_circle_invitation(session, circle_id, user_id, accept)
            responded = member is not None
            circle_name = circle.name
            owner = get_user_by_telegram_id(session, owner_id)
            if owner is not None and owner.full_name:
                owner_name = owner.full_name

    if not responded:
        await callback.answer(
            "Taklif topilmadi — u allaqachon ko'rib chiqilgan.", show_alert=True
        )
        return

    safe_circle = html.quote(circle_name)
    safe_owner = html.quote(owner_name)
    if accept:
        text = (
            f"🎉 Siz <b>{safe_circle}</b> doirasiga qo'shildingiz!\n\n"
            f"Endi xaritada <b>{safe_owner}</b> va doira a'zolarini ko'rasiz."
        )
    else:
        text = f"❌ <b>{safe_circle}</b> doirasiga taklif rad etildi."

    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=_webapp_keyboard())
        except TelegramAPIError as exc:
            logger.info("Doira taklif xabarini tahrirlab bo'lmadi: %s", exc)

    await callback.answer("Doiraga qo'shildingiz" if accept else "Rad etildi")


@router.callback_query(F.data.startswith("circle_accept_"))
async def handle_circle_accept(callback: CallbackQuery) -> None:
    """Doira taklifini qabul qilish tugmasi."""
    await _handle_circle_response(callback, "circle_accept_", True)


@router.callback_query(F.data.startswith("circle_decline_"))
async def handle_circle_decline(callback: CallbackQuery) -> None:
    """Doira taklifini rad etish tugmasi."""
    await _handle_circle_response(callback, "circle_decline_", False)


# ---------------------------------------------------------------------------
# Xavfsiz admin panel — faqat ADMIN_IDS ro'yxatidagi adminlar uchun
# ---------------------------------------------------------------------------


class AddAdStates(StatesGroup):
    """Yangi reklama qo'shish FSM bosqichlari."""

    photo = State()
    title = State()
    description = State()
    cta = State()


def _is_admin(user_id: int) -> bool:
    """`.env`dagi ADMIN_IDS ro'yxatidagi har bir Telegram ID admin bo'la oladi."""
    try:
        return int(user_id) in ADMIN_IDS
    except (TypeError, ValueError):
        return False


def _admin_menu_keyboard() -> InlineKeyboardMarkup:
    """Admin panelning asosiy inline menyusi."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕ Reklama qo'shish", callback_data="admin:add"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📋 Aktiv reklamalar va statistika",
                    callback_data="admin:list",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📢 Hammaga xabar yuborish",
                    callback_data="admin:broadcast",
                )
            ],
        ]
    )


def _admin_menu_text() -> str:
    """Admin panel sarlavhasi."""
    return (
        "🛠 <b>GeniMap admin panel</b>\n\n"
        "Bu yerdan mini-app'dagi story-bannerlarni boshqarasiz.\n"
        "Har bir o'zgarish foydalanuvchilarga darhol ko'rinadi.\n\n"
        "📢 «Hammaga xabar yuborish» — bazadagi barcha foydalanuvchilarga\n"
        "bitta xabarni nusxa ko'rinishida tarqatadi."
    )


def _ads_overview() -> tuple[str, InlineKeyboardMarkup]:
    """Reklamalar ro'yxati, ko'rishlar soni va boshqaruv tugmalarini yig'adi."""
    with session_scope() as session:
        rows = list_ads_with_stats(session)
        items = [
            (
                ad.id,
                ad.title,
                bool(ad.is_active),
                views,
                ad.created_by,
                ad.created_by_name,
            )
            for ad, views in rows
        ]

    if not items:
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="➕ Reklama qo'shish", callback_data="admin:add"
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="⬅️ Admin menyu", callback_data="admin:menu"
                    )
                ],
            ]
        )
        return (
            "📋 <b>Reklamalar</b>\n\n"
            "Hozircha reklama yo'q. «➕ Reklama qo'shish» bilan birinchisini qo'shing.",
            keyboard,
        )

    lines = ["📋 <b>Reklamalar va statistika</b>", ""]
    buttons: list[list[InlineKeyboardButton]] = []
    for ad_id, title, active, views, created_by, created_by_name in items:
        status = "🟢 faol" if active else "🔴 o'chirilgan"
        lines.append(f"<b>#{ad_id}</b> {html.quote(title)} — {status}")
        lines.append(f"   👁 {views} ko'rish")

        creator = html.quote(created_by_name) if created_by_name else ""
        if created_by:
            creator = (
                f"{creator} · ID <code>{int(created_by)}</code>"
                if creator
                else f"ID <code>{int(created_by)}</code>"
            )
        creator = creator or "noma'lum (eski reklama)"
        lines.append(f"   👤 Qo'shdi: {creator}")
        toggle_text = ("⏸ O'chirib qo'yish" if active else "▶️ Yoqish") + f" #{ad_id}"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=toggle_text, callback_data=f"admin:toggle:{ad_id}"
                ),
                InlineKeyboardButton(
                    text=f"🗑 O'chirish #{ad_id}", callback_data=f"admin:delete:{ad_id}"
                ),
            ]
        )

    buttons.append(
        [InlineKeyboardButton(text="➕ Yangi reklama", callback_data="admin:add")]
    )
    buttons.append(
        [InlineKeyboardButton(text="⬅️ Admin menyu", callback_data="admin:menu")]
    )
    lines.append("")
    lines.append("Statistika: har bir reklamani nechta odam ko'rgani.")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    """/admin — faqat ADMIN_IDS ro'yxatidagi adminlar uchun panel."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return

    await state.clear()
    await message.answer(_admin_menu_text(), reply_markup=_admin_menu_keyboard())


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    """/cancel — joriy admin amalini bekor qiladi."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return

    current = await state.get_state()
    await state.clear()
    text = "Bekor qilindi." if current else "Bekor qiladigan amal yo'q."
    await message.answer(text, reply_markup=_admin_menu_keyboard())


@router.callback_query(F.data == "admin:menu")
async def admin_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Admin menyuga qaytish."""
    if callback.from_user is None or not _is_admin(callback.from_user.id):
        await callback.answer()
        return

    await state.clear()
    await callback.answer()
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(
                _admin_menu_text(), reply_markup=_admin_menu_keyboard()
            )
        except TelegramAPIError as exc:
            logger.info("Admin menyuni tahrirlab bo'lmadi: %s", exc)


@router.callback_query(F.data == "admin:add")
async def admin_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Yangi reklama qo'shish oqimini boshlaydi."""
    if callback.from_user is None or not _is_admin(callback.from_user.id):
        await callback.answer()
        return

    await state.set_state(AddAdStates.photo)
    await state.update_data(image_file_id=None)
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.answer(
            "1/4 — Reklama rasmini yuboring 📸\n\n"
            "Kvadrat yoki vertikal rasm eng chiroyli ko'rinadi.\n"
            "Bekor qilish: /cancel"
        )


@router.message(AddAdStates.photo, F.photo)
async def admin_add_photo(message: Message, state: FSMContext) -> None:
    """1/4 — rasm qabul qilinadi va `file_id` saqlanadi."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return
    if not message.photo:
        return

    file_id = message.photo[-1].file_id
    await state.update_data(image_file_id=file_id)
    await state.set_state(AddAdStates.title)
    await message.answer(
        "2/4 — Sarlavhani yozing ✍️\n\n"
        "Masalan: <i>Yangi kofe do'koni ochildi</i>"
    )


@router.message(AddAdStates.photo)
async def admin_add_photo_retry(message: Message) -> None:
    """Rasm o'rniga boshqa narsa yuborilsa — qayta so'raladi."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return
    await message.answer("Iltimos, reklama uchun rasm (photo) yuboring 📸")


@router.message(AddAdStates.title, F.text)
async def admin_add_title(message: Message, state: FSMContext) -> None:
    """2/4 — sarlavha."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return

    title = (message.text or "").strip()
    if len(title) < 3:
        await message.answer("Sarlavha juda qisqa — kamida 3 belgi yozing.")
        return
    if len(title) > 120:
        await message.answer("Sarlavha juda uzun — 120 belgidan oshmasin.")
        return

    await state.update_data(title=title)
    await state.set_state(AddAdStates.description)
    await message.answer(
        "3/4 — Tavsifni yozing 📝\n\n"
        "Qisqa va qiziqarli bo'lsin (maksimum 500 belgi)."
    )


@router.message(AddAdStates.description, F.text)
async def admin_add_description(message: Message, state: FSMContext) -> None:
    """3/4 — tavsif."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return

    description = (message.text or "").strip()
    if not description:
        await message.answer("Tavsif bo'sh bo'lmasin — qisqacha yozing.")
        return
    if len(description) > 500:
        await message.answer("Tavsif juda uzun — 500 belgidan oshmasin.")
        return

    await state.update_data(description=description)
    await state.set_state(AddAdStates.cta)
    await message.answer(
        "4/4 — Tugma matni va havolani yuboring 🔗\n\n"
        "Format: <code>Tugma matni | https://example.com</code>\n"
        "Masalan: <code>Batafsil | https://t.me/genimap</code>"
    )


@router.message(AddAdStates.cta, F.text)
async def admin_add_cta(message: Message, state: FSMContext) -> None:
    """4/4 — CTA tugmasi; reklama bazaga saqlanadi."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return

    raw = (message.text or "").strip()
    if "|" in raw:
        cta_text, cta_url = (part.strip() for part in raw.split("|", 1))
    else:
        cta_text, cta_url = "Batafsil", raw

    if not cta_url.lower().startswith(("http://", "https://")):
        await message.answer(
            "Havola http:// yoki https:// bilan boshlanishi kerak.\n"
            "Format: <code>Tugma matni | https://example.com</code>"
        )
        return

    data = await state.get_data()
    image_file_id = data.get("image_file_id")
    title = data.get("title")
    description = data.get("description")
    if not image_file_id or not title or not description:
        await state.clear()
        await message.answer(
            "Ma'lumotlar to'liq emas — qaytadan boshlang.",
            reply_markup=_admin_menu_keyboard(),
        )
        return

    admin = message.from_user
    with session_scope() as session:
        ad = create_ad(
            session,
            title=title,
            description=description,
            image_file_id=image_file_id,
            cta_text=cta_text or "Batafsil",
            cta_url=cta_url,
            is_active=True,
            created_by=admin.id,
            created_by_name=admin.full_name,
        )
        ad_id = ad.id

    await state.clear()
    logger.info(
        "Admin %s (ID %s) yangi reklama qo'shdi: #%s (%s)",
        admin.full_name,
        admin.id,
        ad_id,
        title,
    )
    await message.answer(
        f"✅ Reklama <b>#{ad_id}</b> qo'shildi va faollashtirildi!\n\n"
        "Mini-app ochilganda foydalanuvchilarga story sifatida ko'rinadi.",
        reply_markup=_admin_menu_keyboard(),
    )


@router.callback_query(F.data == "admin:list")
async def admin_list(callback: CallbackQuery) -> None:
    """Reklamalar ro'yxati va statistikasi."""
    if callback.from_user is None or not _is_admin(callback.from_user.id):
        await callback.answer()
        return

    text, keyboard = _ads_overview()
    await callback.answer()
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except TelegramAPIError as exc:
            logger.info("Statistikani tahrirlab bo'lmadi: %s", exc)


@router.callback_query(F.data.startswith("admin:toggle:"))
async def admin_toggle_ad(callback: CallbackQuery) -> None:
    """Reklamani vaqtincha o'chirish yoki qayta yoqish."""
    if callback.from_user is None or not _is_admin(callback.from_user.id):
        await callback.answer()
        return
    if not callback.data:
        await callback.answer()
        return

    try:
        ad_id = int(callback.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await callback.answer("Reklama ID noto'g'ri", show_alert=True)
        return

    with session_scope() as session:
        ad = toggle_ad_active(session, ad_id)
        if ad is None:
            state_text = None
        else:
            state_text = "yoqildi 🟢" if ad.is_active else "o'chirib qo'yildi 🔴"

    if state_text is None:
        await callback.answer("Reklama topilmadi", show_alert=True)
        return

    text, keyboard = _ads_overview()
    await callback.answer(f"Reklama #{ad_id} {state_text}")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except TelegramAPIError as exc:
            logger.info("Ro'yxatni tahrirlab bo'lmadi: %s", exc)


@router.callback_query(F.data.startswith("admin:delete:"))
async def admin_delete_ad(callback: CallbackQuery) -> None:
    """Reklamani butunlay o'chiradi."""
    if callback.from_user is None or not _is_admin(callback.from_user.id):
        await callback.answer()
        return
    if not callback.data:
        await callback.answer()
        return

    try:
        ad_id = int(callback.data.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        await callback.answer("Reklama ID noto'g'ri", show_alert=True)
        return

    with session_scope() as session:
        deleted = delete_ad(session, ad_id)

    if not deleted:
        await callback.answer("Reklama topilmadi", show_alert=True)
        return

    text, keyboard = _ads_overview()
    await callback.answer(f"Reklama #{ad_id} o'chirildi 🗑")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except TelegramAPIError as exc:
            logger.info("Ro'yxatni tahrirlab bo'lmadi: %s", exc)


# ---------------------------------------------------------------------------
# Ommaviy xabar (broadcast) — faqat adminlar uchun
# ---------------------------------------------------------------------------


class BroadcastStates(StatesGroup):
    """Ommaviy xabar yuborish FSM bosqichlari."""

    content = State()
    confirm = State()


# `copy_message` bilan nusxalanishi mumkin bo'lgan xabar turlari. So'rovnoma
# (poll) va xizmat xabarlari bu ro'yxatda yo'q — ular uchun tushunarli rad javobi.
_BROADCAST_COPYABLE_ATTRS = (
    "text",
    "photo",
    "video",
    "animation",
    "audio",
    "document",
    "sticker",
    "voice",
    "video_note",
    "contact",
    "location",
    "venue",
    "dice",
)


def _broadcast_cancel_keyboard() -> InlineKeyboardMarkup:
    """Faqat bekor qilish tugmasi — xabar kutish bosqichi uchun."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ Bekor qilish", callback_data="admin:broadcast:cancel"
                )
            ]
        ]
    )


def _broadcast_confirm_keyboard(total: int) -> InlineKeyboardMarkup:
    """Tasdiqlash menyusi; tugmada bazadagi foydalanuvchilar soni ko'rsatiladi."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Tasdiqlash va yuborish ({total} ta)",
                    callback_data="admin:broadcast:send",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Bekor qilish", callback_data="admin:broadcast:cancel"
                )
            ],
        ]
    )


def _count_users() -> int:
    """Bazadagi foydalanuvchilar soni."""
    with session_scope() as session:
        return len(get_all_users(session))


def _is_copyable(message: Message) -> bool:
    """Xabar `copy_message` orqali nusxalanishi mumkinligini tekshiradi."""
    return any(getattr(message, attr, None) for attr in _BROADCAST_COPYABLE_ATTRS)


@router.callback_query(F.data == "admin:broadcast")
async def admin_broadcast_start(callback: CallbackQuery, state: FSMContext) -> None:
    """«📢 Hammaga xabar yuborish» — xabar kutish bosqichini boshlaydi."""
    if callback.from_user is None or not _is_admin(callback.from_user.id):
        await callback.answer()
        return

    await state.clear()
    await state.set_state(BroadcastStates.content)
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.answer(
            "📢 <b>Hammaga xabar yuborish</b>\n\n"
            "Foydalanuvchilarga tarqatiladigan xabarni yuboring:\n"
            "• matn, rasm, video, GIF, stiker, voice yoki video-note;\n"
            "• rasm/videoga caption qo'shsangiz ham bo'ladi.\n\n"
            "Albom (bir nechta fayl) o'rniga bitta xabar yuboring.\n"
            "Bekor qilish: /cancel yoki quyidagi tugma.",
            reply_markup=_broadcast_cancel_keyboard(),
        )


@router.message(BroadcastStates.content)
async def admin_broadcast_content(message: Message, state: FSMContext) -> None:
    """Admin yuborgan xabarni saqlaydi va tasdiqlash menyusini ko'rsatadi."""
    if message.from_user is None or not _is_admin(message.from_user.id):
        return

    # Albom bir necha alohida xabar sifatida keladi — ularni birlashtirib
    # bo'lmaydi, shuning uchun bir marta tushunarli ogohlantirish beramiz.
    if message.media_group_id:
        data = await state.get_data()
        group = str(message.media_group_id)
        if data.get("album_group") != group:
            await state.update_data(album_group=group)
            await message.answer(
                "⚠️ Albom (media group) qo'llab-quvvatlanmaydi.\n"
                "Iltimos, bitta rasm/video/fayl yoki alohida matn yuboring.",
                reply_markup=_broadcast_cancel_keyboard(),
            )
        return

    if not _is_copyable(message):
        await message.answer(
            "⚠️ Bu turdagi xabarni tarqatib bo'lmaydi.\n"
            "Matn, rasm, video, GIF, stiker, voice yoki video-note yuboring.",
            reply_markup=_broadcast_cancel_keyboard(),
        )
        return

    total = _count_users()
    if total == 0:
        await state.clear()
        await message.answer(
            "Bazada foydalanuvchi yo'q — yuborish uchun hech kim topilmadi.",
            reply_markup=_admin_menu_keyboard(),
        )
        return

    await state.update_data(
        from_chat_id=message.chat.id,
        message_id=message.message_id,
        album_group=None,
    )
    await state.set_state(BroadcastStates.confirm)

    await message.answer(
        f"Xabar tayyor. Jami <b>{total}</b> ta foydalanuvchiga yuboriladi.\n"
        "Quyidagi nusxani tekshirib, tasdiqlang:"
    )
    # Nusxa tasdiqlash tugmalari bilan birga yuboriladi (matn, media, stiker...).
    try:
        await bot.copy_message(
            chat_id=message.chat.id,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
            reply_markup=_broadcast_confirm_keyboard(total),
        )
    except TelegramAPIError as exc:
        # Masalan, himoyalangan kontentni nusxalab bo'lmaydi.
        logger.info("Xabar nusxasini ko'rsatib bo'lmadi: %s", exc)
        await state.clear()
        await message.answer(
            "⚠️ Bu xabarni nusxalab bo'lmadi, shuning uchun tarqatilmaydi.\n"
            "Boshqa xabar bilan qayta urinib ko'ring.",
            reply_markup=_admin_menu_keyboard(),
        )


@router.callback_query(F.data == "admin:broadcast:cancel")
async def admin_broadcast_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """Ommaviy xabar yuborishni bekor qiladi."""
    if callback.from_user is None or not _is_admin(callback.from_user.id):
        await callback.answer()
        return

    await state.clear()
    await callback.answer("Bekor qilindi")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError as exc:
            logger.info("Tasdiqlash tugmalarini olib tashlab bo'lmadi: %s", exc)
        await callback.message.answer(
            "❌ Ommaviy xabar bekor qilindi.", reply_markup=_admin_menu_keyboard()
        )


async def _broadcast_to_all(from_chat_id: int, message_id: int) -> tuple[int, int, int, int]:
    """Xabarni bazadagi barcha foydalanuvchilarga nusxalaydi.

    Qaytaradi: (jami, yuborildi, bloklagan, xatolik).
    """
    with session_scope() as session:
        telegram_ids = [int(user.telegram_id) for user in get_all_users(session)]

    total = len(telegram_ids)
    sent = 0
    blocked = 0
    failed = 0

    for index, tg_id in enumerate(telegram_ids):
        if index:
            # Telegram flood-limitiga tushmaslik uchun kichik pauza.
            await asyncio.sleep(0.05)

        attempts = 0
        while True:
            attempts += 1
            try:
                await bot.copy_message(
                    chat_id=tg_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                )
                sent += 1
                break
            except TelegramRetryAfter as exc:
                if attempts >= 3:
                    failed += 1
                    logger.warning(
                        "Rate limitdan chiqmadi (ID %s): %s", tg_id, exc
                    )
                    break
                wait_seconds = float(exc.retry_after or 1) + 1
                logger.warning(
                    "Telegram rate limit: %.0f soniya kutiladi (ID %s)",
                    wait_seconds,
                    tg_id,
                )
                await asyncio.sleep(wait_seconds)
            except TelegramForbiddenError as exc:
                # Botni bloklagan, o'chirilgan yoki botga yozmagan foydalanuvchi.
                blocked += 1
                logger.info("Xabar yuborilmadi (bloklangan, ID %s): %s", tg_id, exc)
                break
            except TelegramBadRequest as exc:
                # Chat topilmadi / xabar nusxalanmadi.
                failed += 1
                logger.info("Xabar yuborilmadi (bad request, ID %s): %s", tg_id, exc)
                break
            except TelegramAPIError as exc:
                failed += 1
                logger.warning("Xabar yuborishda xatolik (ID %s): %s", tg_id, exc)
                break

    return total, sent, blocked, failed


@router.callback_query(F.data == "admin:broadcast:send")
async def admin_broadcast_send(callback: CallbackQuery, state: FSMContext) -> None:
    """Tasdiqlangandan so'ng xabar barcha foydalanuvchilarga tarqatiladi."""
    if callback.from_user is None or not _is_admin(callback.from_user.id):
        await callback.answer()
        return

    data = await state.get_data()
    from_chat_id = data.get("from_chat_id")
    message_id = data.get("message_id")

    if not isinstance(from_chat_id, int) or not isinstance(message_id, int):
        await callback.answer("Xabar topilmadi — qaytadan boshlang", show_alert=True)
        await state.clear()
        return

    # Bir marta bosilganda state tozalanadi — takroriy bosish ikkinchi marta
    # tarqatmaydi.
    await state.clear()
    await callback.answer("Yuborish boshlandi")
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError as exc:
            logger.info("Tasdiqlash tugmalarini olib tashlab bo'lmadi: %s", exc)

    admin = callback.from_user
    logger.info(
        "Admin %s (ID %s) ommaviy xabar tarqatishni boshladi",
        admin.full_name,
        admin.id,
    )
    status_message = await bot.send_message(
        chat_id=admin.id, text="⏳ Xabar tarqatilmoqda, iltimos kuting..."
    )

    try:
        total, sent, blocked, failed = await _broadcast_to_all(
            from_chat_id, message_id
        )
    except Exception:  # admin har holda javob olishi kerak
        logger.exception("Ommaviy xabar tarqatishda kutilmagan xatolik")
        await bot.send_message(
            chat_id=admin.id,
            text="⚠️ Tarqatishda kutilmagan xatolik yuz berdi. "
            "Batafsil ma'lumot server loglarida.",
            reply_markup=_admin_menu_keyboard(),
        )
        return

    logger.info(
        "Ommaviy xabar yakunlandi: jami=%s, yuborildi=%s, bloklangan=%s, xatolik=%s",
        total,
        sent,
        blocked,
        failed,
    )
    report = (
        "📊 <b>Ommaviy xabar yakunlandi</b>\n\n"
        f"👥 Jami foydalanuvchi: <b>{total}</b>\n"
        f"✅ Yuborildi: <b>{sent}</b>\n"
        f"🚫 Bloklagan: <b>{blocked}</b>\n"
        f"⚠️ Yetib bormadi (xatolik): <b>{failed}</b>\n\n"
        f"Jami yetib bormagan: <b>{blocked + failed}</b>"
    )
    try:
        await bot.edit_message_text(
            chat_id=admin.id,
            message_id=status_message.message_id,
            text=report,
            reply_markup=_admin_menu_keyboard(),
        )
    except TelegramAPIError as exc:
        logger.info("Hisobotni tahrirlab bo'lmadi: %s", exc)
        await bot.send_message(
            chat_id=admin.id, text=report, reply_markup=_admin_menu_keyboard()
        )
