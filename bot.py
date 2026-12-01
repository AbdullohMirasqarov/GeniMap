"""GeniMap — Aiogram 3.x bot mantig'i.

Bot FastAPI bilan bir xil event loop'da, Long Polling rejimida ishlaydi.
Kerakli muhit o'zgaruvchilari loyiha papkasidagi `.env` faylidan o'qiladi:
    BOT_TOKEN  — @BotFather bergan token
    WEBAPP_URL — Mini App'ning HTTPS manzili (masalan https://genimap.example.uz)
    ADMIN_IDS  — vergul bilan ajratilgan admin Telegram ID'lari (ixtiyoriy)
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router, html
from dotenv import load_dotenv
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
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
    accept_friend_request,
    are_friends,
    create_ad,
    delete_ad,
    get_user_by_telegram_id,
    list_ads_with_stats,
    session_scope,
    toggle_ad_active,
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


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """/start — chiroyli xush kelibsiz xabari va Mini App tugmasi."""
    if message.from_user is None:
        return

    name = html.quote(message.from_user.full_name)
    text = (
        f"👋 Salom, <b>{name}</b>! GeniMap'ga xush kelibsiz 🗺\n\n"
        "Bu yerda siz do'stlaringiz qayerdaligini real vaqtda ko'rishingiz mumkin. "
        "Xaritani oching va o'z joylashuvingizni ulashing!"
    )

    await message.answer(
        text,
        reply_markup=_webapp_keyboard(),
        disable_web_page_preview=True,
    )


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
        ]
    )


def _admin_menu_text() -> str:
    """Admin panel sarlavhasi."""
    return (
        "🛠 <b>GeniMap admin panel</b>\n\n"
        "Bu yerdan mini-app'dagi story-bannerlarni boshqarasiz.\n"
        "Har bir o'zgarish foydalanuvchilarga darhol ko'rinadi."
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
