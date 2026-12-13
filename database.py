"""GeniMap — ma'lumotlar bazasi qatlami (SQLAlchemy 2.x).

Asosiy rejim — Supabase PostgreSQL: `.env` faylidagi `DATABASE_URL` havolasi
orqali ulanadi. Havola bo'sh bo'lsa, lokal SQLite (`sqlite:///genimap.db`)
ishlatiladi. Modul engine'ni sozlaydi, `User` modelini e'lon qiladi va
foydalanuvchilarni o'qish/yozish uchun yordamchi funksiyalarni beradi.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import date, datetime, timezone
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
from typing import Any, Iterator, Optional

from dotenv import load_dotenv
from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    and_,
    create_engine,
    false,
    func,
    inspect,
    or_,
    select,
    text,
    true,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

# Modul alohida import qilinganda ham `.env` o'qilishi uchun.
load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

DEFAULT_SQLITE_URL = "sqlite:///genimap.db"

# Maxfiylik (visibility) qiymatlari.
VISIBILITY_ALL = "all"
VISIBILITY_FRIENDS = "friends"
VISIBILITY_NONE = "none"
VISIBILITY_VALUES = (VISIBILITY_ALL, VISIBILITY_FRIENDS, VISIBILITY_NONE)

# Do'stlik holatlari.
FRIENDSHIP_PENDING = "pending"
FRIENDSHIP_ACCEPTED = "accepted"

# Individual maxfiylik istisnolari (asosiy rejimdan tashqari qo'lda tanlangan odamlar).
EXCEPTION_NEVER_SHARE = "never_share"
EXCEPTION_ALWAYS_SHARE = "always_share"
EXCEPTION_MODES = (EXCEPTION_NEVER_SHARE, EXCEPTION_ALWAYS_SHARE)

# Referal (do'stlarni taklif qilish) sozlamalari.
REFERRAL_PREFIX = "inv_"
PIONEER_REFERRAL_THRESHOLD = 3
PIONEER_VIBE_HOURS = 48

# Doiralar (Circles): har bir foydalanuvchi uchun shaxsiy guruhlar.
CIRCLE_KIND_FAMILY = "family"
CIRCLE_KIND_FRIENDS = "friends"
CIRCLE_KIND_PUBLIC = "public"
CIRCLE_KIND_CUSTOM = "custom"
CIRCLE_KINDS = (
    CIRCLE_KIND_FAMILY,
    CIRCLE_KIND_FRIENDS,
    CIRCLE_KIND_PUBLIC,
    CIRCLE_KIND_CUSTOM,
)

# A'zolik holatlari: taklif yuborilgan, tasdiqlangan yoki rad etilgan.
CIRCLE_MEMBER_PENDING = "pending"
CIRCLE_MEMBER_ACCEPTED = "accepted"
CIRCLE_MEMBER_DECLINED = "declined"
CIRCLE_MEMBER_STATUSES = (
    CIRCLE_MEMBER_PENDING,
    CIRCLE_MEMBER_ACCEPTED,
    CIRCLE_MEMBER_DECLINED,
)

CIRCLE_NAME_MAX = 40
CIRCLE_EMOJI_MAX = 8
CIRCLE_MAX_CUSTOM = 12
CIRCLE_MAX_MEMBERS = 200

# Sukut bo'yicha yaratiladigan doiralar: ikkita oddiy doira + ixtiyoriy
# «Ommaviy» rejimi. Ommaviy rejimda ulashish sukut bo'yicha O'CHIQ —
# begonalar foydalanuvchini faqat o'zi yoqqandan keyin ko'radi.
DEFAULT_CIRCLE_SPECS = (
    ("Oila", "🏠", CIRCLE_KIND_FAMILY),
    ("Do'stlar", "🤝", CIRCLE_KIND_FRIENDS),
    ("Ommaviy", "🌐", CIRCLE_KIND_PUBLIC),
)

_CIRCLE_KIND_ORDER = {
    CIRCLE_KIND_FAMILY: 0,
    CIRCLE_KIND_FRIENDS: 1,
    CIRCLE_KIND_CUSTOM: 2,
    CIRCLE_KIND_PUBLIC: 3,
}

# Telegram ID'lar 52 bitga sig'adi. Bundan katta qiymat BIGINT ustuniga sig'maydi
# va so'rovni 500 xatosi bilan yiqitardi (masalan `start=inv_999999999999999999999`).
TELEGRAM_ID_MAX = 9_007_199_254_740_991


def normalize_database_url(raw_url: str) -> str:
    """Supabase bergan havolani SQLAlchemy uchun tayyorlaydi.

    - `postgres://` sxemasini `postgresql://` ga almashtiradi;
    - PostgreSQL havolasiga `sslmode=require` qo'shadi (Supabase SSL talab qiladi);
    - bo'sh havola uchun lokal SQLite manzilini qaytaradi.
    """
    url = (raw_url or "").strip()
    if not url:
        return DEFAULT_SQLITE_URL

    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]

    if url.startswith("postgresql://") or url.startswith("postgresql+"):
        if "sslmode=" not in url:
            separator = "&" if "?" in url else "?"
            url = f"{url}{separator}sslmode=require"

    return url


# Bitta havola: Supabase → Project Settings → Database → Connection string (URI).
DATABASE_URL = normalize_database_url(
    os.getenv("DATABASE_URL") or os.getenv("GENIMAP_DATABASE_URL") or ""
)

IS_SQLITE = DATABASE_URL.startswith("sqlite")
# Supavisor transaction pooler (6543) prepared statement'larni qo'llab-quvvatlamaydi.
IS_POOLER = ":6543" in DATABASE_URL or "pgbouncer=true" in DATABASE_URL

_connect_args: dict[str, Any] = {}
if IS_SQLITE:
    _connect_args["check_same_thread"] = False
elif IS_POOLER and DATABASE_URL.startswith("postgresql+psycopg://"):
    _connect_args["prepare_threshold"] = None

engine = create_engine(
    DATABASE_URL,
    connect_args=_connect_args,
    pool_pre_ping=True,
    pool_recycle=-1 if IS_SQLITE else 1800,
    future=True,
)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False,
    future=True,
)


class Base(DeclarativeBase):
    """Barcha ORM modellari uchun asosiy sinf."""


class User(Base):
    """GeniMap foydalanuvchisi va uning oxirgi ma'lum lokatsiyasi."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    lat: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    lng: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    is_ghost: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    avatar_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    visibility: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=VISIBILITY_ALL,
        server_default=VISIBILITY_ALL,
    )
    # Moslashuvchan "vibe" (status) — muddati o'tsa API uni qaytarmaydi.
    vibe_text: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    vibe_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Retention statistikasi (fon vazifalarsiz, faqat timestamp orqali).
    ping_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    active_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_active_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # Referal: kim taklif qilgani (`telegram_id`) va taklif qilinganlar soni.
    referred_by: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    referral_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    def __repr__(self) -> str:  # pragma: no cover - faqat debug uchun
        return f"<User telegram_id={self.telegram_id} full_name={self.full_name!r}>"


class Friendship(Base):
    """Ikki foydalanuvchi o'rtasidagi do'stlik aloqasi.

    `user_id_1` — so'rov yuborgan, `user_id_2` — qabul qiluvchi Telegram ID.
    `status`: `pending` (so'rov yuborilgan) yoki `accepted` (do'stlar).
    """

    __tablename__ = "friendships"
    __table_args__ = (
        UniqueConstraint("user_id_1", "user_id_2", name="uq_friendships_pair"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id_1: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    user_id_2: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=FRIENDSHIP_PENDING,
        server_default=FRIENDSHIP_PENDING,
    )

    def __repr__(self) -> str:  # pragma: no cover - faqat debug uchun
        return (
            f"<Friendship {self.user_id_1}->{self.user_id_2} "
            f"status={self.status!r}>"
        )


class VisibilityException(Base):
    """Asosiy visibility rejimiga individual istisno.

    `owner_id` — istisnoni o'rnatgan foydalanuvchi, `target_id` — tanlangan
    odam (ikkalasi ham Telegram ID). `mode`:
    - `never_share` — ikkala tomonga ham lokatsiya ko'rinmaydi;
    - `always_share` — asosiy rejim `none` bo'lsa ham juftlik ko'rinadi.

    Bitta juftlik uchun faqat bitta yozuv bo'ladi (unique constraint), shu
    sababli bir odam bir vaqtda ikkala ro'yxatda bo'la olmaydi: yangi rejim
    eskisini almashtiradi.
    """

    __tablename__ = "visibility_exceptions"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "target_id", name="uq_visibility_exceptions_pair"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    target_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=EXCEPTION_NEVER_SHARE,
        server_default=EXCEPTION_NEVER_SHARE,
    )

    def __repr__(self) -> str:  # pragma: no cover - faqat debug uchun
        return (
            f"<VisibilityException {self.owner_id}->{self.target_id} "
            f"mode={self.mode!r}>"
        )


class Ad(Base):
    """Instagram Story uslubidagi reklama banneri."""

    __tablename__ = "ads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    image_file_id: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    image_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    cta_text: Mapped[str] = mapped_column(
        String(64), nullable=False, default="Batafsil", server_default="Batafsil"
    )
    cta_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    # Reklamani qo'shgan admin (Telegram ID va ism nusxasi). Ism snapshot
    # sifatida saqlanadi — admin mini-app'da ro'yxatdan o'tmagan bo'lsa ham
    # panelda kim qo'shganini ko'rsatish mumkin.
    created_by: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    created_by_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:  # pragma: no cover - faqat debug uchun
        return f"<Ad id={self.id} title={self.title!r} active={self.is_active}>"


class AdView(Base):
    """Foydalanuvchi reklamani birinchi marta ko'rganini yozuvchi jadval."""

    __tablename__ = "ad_views"
    __table_args__ = (
        UniqueConstraint("user_id", "ad_id", name="uq_ad_views_user_ad"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    ad_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ads.id", ondelete="CASCADE"), index=True, nullable=False
    )
    seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:  # pragma: no cover - faqat debug uchun
        return f"<AdView user_id={self.user_id} ad_id={self.ad_id}>"


class VibeLog(Base):
    """Har bir vibe tanlovi — haftalik recap'da eng faol vibe'ni hisoblash uchun."""

    __tablename__ = "vibe_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    vibe_text: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:  # pragma: no cover - faqat debug uchun
        return f"<VibeLog user_id={self.user_id} vibe={self.vibe_text!r}>"


class Circle(Base):
    """Foydalanuvchining shaxsiy doirasi (Oila, Do'stlar, custom, Ommaviy).

    Har bir doira faqat o'z egasiga tegishli: `owner_id` — Telegram ID.
    `kind` doiraning turini bildiradi (filtrlash mantiqi shunga tayanadi):
    - `family` — taklif qabul qilgan a'zolar;
    - `friends` — do'stlar + taklif qabul qilgan a'zolar;
    - `public` — «Ommaviy» rejim (a'zolik yo'q, `is_sharing_enabled` bilan
      boshqariladi va sukut bo'yicha o'chiq);
    - `custom` — foydalanuvchi yaratgan doira.

    `is_sharing_enabled` — shu doirada joylashuvni ulashish yoqilganini
    bildiradi. `is_public_mode` — `public` turi uchun qulay bayroq.
    """

    __tablename__ = "circles"
    __table_args__ = (
        UniqueConstraint("owner_id", "kind", "name", name="uq_circles_owner_kind_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(CIRCLE_NAME_MAX), nullable=False)
    emoji: Mapped[str] = mapped_column(
        String(CIRCLE_EMOJI_MAX), nullable=False, default="", server_default=""
    )
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=CIRCLE_KIND_CUSTOM,
        server_default=CIRCLE_KIND_CUSTOM,
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    is_public_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    is_sharing_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:  # pragma: no cover - faqat debug uchun
        return (
            f"<Circle id={self.id} owner={self.owner_id} name={self.name!r} "
            f"kind={self.kind!r}>"
        )


class CircleMember(Base):
    """Doira a'zoligi: taklif, tasdiqlash va rad etish holati.

    `user_id` — taklif qilingan foydalanuvchi (Telegram ID), `invited_by` —
    taklifni yuborgan foydalanuvchi. A'zo faqat `accepted` bo'lganda xaritada
    shu doirada ko'rinadi.
    """

    __tablename__ = "circle_members"
    __table_args__ = (
        UniqueConstraint("circle_id", "user_id", name="uq_circle_members_pair"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    circle_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("circles.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=CIRCLE_MEMBER_PENDING,
        server_default=CIRCLE_MEMBER_PENDING,
    )
    invited_by: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    responded_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    def __repr__(self) -> str:  # pragma: no cover - faqat debug uchun
        return (
            f"<CircleMember circle={self.circle_id} user={self.user_id} "
            f"status={self.status!r}>"
        )


def _ensure_users_visibility_column() -> None:
    """Eski bazadagi `users` jadvaliga `visibility` ustunini qo'shadi.

    `create_all()` mavjud jadvalga ustun qo'shmaydi, shu sababli avval
    ishga tushirilgan bazada ustun yo'q bo'lsa, ALTER TABLE bajariladi.
    """
    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("users")}
    if "visibility" in columns:
        return

    with engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE users ADD COLUMN visibility VARCHAR(16) "
                "NOT NULL DEFAULT 'all'"
            )
        )


def _ensure_user_feature_columns() -> None:
    """Eski bazadagi `users` jadvaliga vibe/retention ustunlarini qo'shadi.

    `create_all()` mavjud jadvalga ustun qo'shmaydi. To'liq sxema uchun
    Alembic migratsiyasi ham mavjud; bu funksiya migratsiyasiz ishga
    tushirishda ham ilova buzilmasligini ta'minlaydi.
    """
    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("users")}
    timestamp_type = "TIMESTAMP" if IS_SQLITE else "TIMESTAMP WITH TIME ZONE"
    statements = {
        "vibe_text": "ALTER TABLE users ADD COLUMN vibe_text VARCHAR(120)",
        "vibe_expires_at": (
            f"ALTER TABLE users ADD COLUMN vibe_expires_at {timestamp_type}"
        ),
        "ping_count": (
            "ALTER TABLE users ADD COLUMN ping_count INTEGER NOT NULL DEFAULT 0"
        ),
        "active_days": (
            "ALTER TABLE users ADD COLUMN active_days INTEGER NOT NULL DEFAULT 0"
        ),
        "last_active_date": "ALTER TABLE users ADD COLUMN last_active_date DATE",
    }

    missing = [name for name in statements if name not in columns]
    if not missing:
        return

    with engine.begin() as connection:
        for name in missing:
            connection.execute(text(statements[name]))


def _ensure_ad_creator_columns() -> None:
    """Eski bazadagi `ads` jadvaliga reklama muallifi ustunlarini qo'shadi.

    `create_all()` mavjud jadvalga ustun qo'shmaydi. To'liq sxema uchun
    Alembic migratsiyasi ham mavjud; bu funksiya migratsiyasiz ishga
    tushirishda ham admin panel buzilmasligini ta'minlaydi.
    """
    inspector = inspect(engine)
    if "ads" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("ads")}
    statements = {
        "created_by": "ALTER TABLE ads ADD COLUMN created_by BIGINT",
        "created_by_name": "ALTER TABLE ads ADD COLUMN created_by_name VARCHAR(120)",
    }
    missing = [name for name in statements if name not in columns]
    if not missing:
        return

    with engine.begin() as connection:
        for name in missing:
            connection.execute(text(statements[name]))


def _ensure_referral_columns() -> None:
    """Eski bazadagi `users` jadvaliga referal ustunlarini qo'shadi.

    `create_all()` mavjud jadvalga ustun qo'shmaydi. PostgreSQL uchun
    `ADD COLUMN IF NOT EXISTS`, SQLite uchun (u bu sintaksisni bilmaydi)
    avvalgi ustunlar tekshiruvi va oddiy `ADD COLUMN` ishlatiladi.
    """
    inspector = inspect(engine)
    if "users" not in inspector.get_table_names():
        return

    columns = {column["name"] for column in inspector.get_columns("users")}
    statements = {
        "referred_by": "ALTER TABLE users ADD COLUMN referred_by BIGINT",
        "referral_count": (
            "ALTER TABLE users ADD COLUMN referral_count INTEGER NOT NULL DEFAULT 0"
        ),
    }
    missing = [name for name in statements if name not in columns]
    if not missing:
        return

    with engine.begin() as connection:
        for name in missing:
            statement = statements[name]
            if not IS_SQLITE:
                statement = statement.replace("ADD COLUMN", "ADD COLUMN IF NOT EXISTS", 1)
            connection.execute(text(statement))


def init_db() -> None:
    """Jadvallarni (agar mavjud bo'lmasa) yaratadi va sxemani yangilaydi."""
    Base.metadata.create_all(bind=engine)
    _ensure_users_visibility_column()
    _ensure_user_feature_columns()
    _ensure_referral_columns()
    _ensure_ad_creator_columns()


@contextmanager
def session_scope() -> Iterator[Session]:
    """Tranzaksiyali sessiya: xatolik bo'lsa rollback qiladi."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI dependency sifatida ishlatiladigan sessiya generatori."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def utcnow() -> datetime:
    """Vaqt mintaqasi bilan jihozlangan hozirgi UTC vaqti."""
    return datetime.now(timezone.utc)


def get_user_by_telegram_id(session: Session, telegram_id: int) -> Optional[User]:
    """Telegram ID bo'yicha foydalanuvchini qaytaradi (topilmasa None)."""
    return session.scalar(select(User).where(User.telegram_id == telegram_id))


def upsert_user(
    session: Session,
    *,
    telegram_id: int,
    full_name: str,
    username: Optional[str] = None,
    avatar_url: Optional[str] = None,
) -> User:
    """Foydalanuvchini qo'shadi yoki mavjudini Telegram ma'lumotlari bilan yangilaydi."""
    user = get_user_by_telegram_id(session, telegram_id)
    if user is None:
        user = User(
            telegram_id=telegram_id,
            full_name=full_name,
            username=username,
            avatar_url=avatar_url,
            is_ghost=False,
            last_updated=utcnow(),
        )
        session.add(user)
    else:
        user.full_name = full_name or user.full_name
        user.username = username
        if avatar_url:
            user.avatar_url = avatar_url
    session.commit()
    session.refresh(user)
    return user


def update_user_location(session: Session, user: User, lat: float, lng: float) -> bool:
    """Lokatsiyani yangilaydi. Sharpa rejimida bo'lsa hech narsa yozmaydi.

    Qaytaradi: `True` — yangilandi, `False` — sharpa rejimi sababli o'tkazib yuborildi.
    """
    if user.is_ghost:
        return False
    user.lat = float(lat)
    user.lng = float(lng)
    user.last_updated = utcnow()
    session.commit()
    session.refresh(user)
    return True


def get_all_users(session: Session) -> list[User]:
    """Bazadagi barcha foydalanuvchilarni qaytaradi."""
    return list(session.scalars(select(User).order_by(User.id.asc())).all())


def _friendship_pair(first_tg_id: int, second_tg_id: int):
    """Ikki foydalanuvchi orasidagi aloqani ikki yo'nalishda ham topuvchi shart."""
    return or_(
        and_(
            Friendship.user_id_1 == first_tg_id,
            Friendship.user_id_2 == second_tg_id,
        ),
        and_(
            Friendship.user_id_1 == second_tg_id,
            Friendship.user_id_2 == first_tg_id,
        ),
    )


def get_friendship(
    session: Session, first_tg_id: int, second_tg_id: int
) -> Optional[Friendship]:
    """Ikki foydalanuvchi orasidagi do'stlik yozuvini qaytaradi (bo'lmasa None)."""
    return session.scalar(
        select(Friendship)
        .where(_friendship_pair(first_tg_id, second_tg_id))
        .order_by(Friendship.id.asc())
    )


def lock_friend_users(session: Session, first_tg_id: int, second_tg_id: int) -> list[int]:
    """Serialize friend creation across both directions on PostgreSQL."""
    return list(session.scalars(select(User.telegram_id).where(
        User.telegram_id.in_((first_tg_id, second_tg_id))
    ).order_by(User.telegram_id).with_for_update()).all())


def create_meeting_friend_request(
    session: Session, sender_tg_id: int, target_tg_id: int
) -> str:
    """Request only. An opposite pending request must be explicitly accepted in GeniMap."""
    if sender_tg_id == target_tg_id:
        return "unavailable"
    # SQLite does not implement FOR UPDATE. Obtain a write transaction in a
    # fresh session before the first read, so concurrent requests can't cross.
    if session.get_bind().dialect.name == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))
    if len(lock_friend_users(session, sender_tg_id, target_tg_id)) != 2:
        return "unavailable"
    relations = get_visibility_relations(session, sender_tg_id)
    if target_tg_id in relations.my_never or target_tg_id in relations.never_me:
        return "unavailable"
    friendship = get_friendship(session, sender_tg_id, target_tg_id)
    if friendship:
        if friendship.status == FRIENDSHIP_ACCEPTED:
            return "accepted"
        return "incoming" if friendship.user_id_2 == sender_tg_id else "pending"
    session.add(Friendship(user_id_1=sender_tg_id, user_id_2=target_tg_id, status=FRIENDSHIP_PENDING))
    session.commit()
    return "pending"


def create_friend_request(
    session: Session, sender_tg_id: int, target_tg_id: int
) -> Friendship:
    """Do'stlik so'rovini `pending` holatida yozadi (yoki mavjudini yangilaydi).

    - so'rov mavjud bo'lmasa — yangi `pending` yozuv;
    - aloqa allaqachon `accepted` bo'lsa — o'zgartirilmaydi;
    - qarshi tomondan `pending` so'rov bo'lsa — o'zaro qabul hisoblanadi;
    - aks holda eski `pending` yozuv qayta yuborilgan hisoblanadi.
    """
    if session.get_bind().dialect.name == "postgresql":
        lock_friend_users(session, sender_tg_id, target_tg_id)
    friendship = get_friendship(session, sender_tg_id, target_tg_id)

    if friendship is None:
        friendship = Friendship(
            user_id_1=int(sender_tg_id),
            user_id_2=int(target_tg_id),
            status=FRIENDSHIP_PENDING,
        )
        session.add(friendship)
    elif friendship.status == FRIENDSHIP_ACCEPTED:
        return friendship
    elif friendship.user_id_2 == int(sender_tg_id):
        # Nishondagi foydalanuvchi avval so'rov yuborgan — o'zaro do'stlik.
        friendship.status = FRIENDSHIP_ACCEPTED
    else:
        friendship.status = FRIENDSHIP_PENDING

    session.commit()
    session.refresh(friendship)
    return friendship


def accept_friend_request(
    session: Session, sender_tg_id: int, recipient_tg_id: int
) -> bool:
    """`sender_tg_id` → `recipient_tg_id` so'rovini qabul qiladi.

    Qaytaradi: `True` — so'rov topildi va qabul qilindi, `False` — so'rov yo'q.
    """
    friendship = session.scalar(
        select(Friendship).where(
            Friendship.user_id_1 == int(sender_tg_id),
            Friendship.user_id_2 == int(recipient_tg_id),
        )
    )
    if friendship is None:
        return False

    friendship.status = FRIENDSHIP_ACCEPTED
    session.commit()
    return True


def are_friends(session: Session, first_tg_id: int, second_tg_id: int) -> bool:
    """Foydalanuvchilar do'st (status='accepted') ekanini tekshiradi."""
    friendship = get_friendship(session, first_tg_id, second_tg_id)
    return friendship is not None and friendship.status == FRIENDSHIP_ACCEPTED


def get_friend_ids(session: Session, telegram_id: int) -> set[int]:
    """Foydalanuvchining qabul qilingan do'stlari Telegram ID'lari to'plami."""
    rows = session.scalars(
        select(Friendship).where(
            Friendship.status == FRIENDSHIP_ACCEPTED,
            or_(
                Friendship.user_id_1 == int(telegram_id),
                Friendship.user_id_2 == int(telegram_id),
            ),
        )
    ).all()

    friend_ids: set[int] = set()
    for row in rows:
        if row.user_id_1 == int(telegram_id):
            friend_ids.add(row.user_id_2)
        else:
            friend_ids.add(row.user_id_1)
    return friend_ids


def get_friends(session: Session, telegram_id: int) -> list[User]:
    """Qabul qilingan do'stlarni ism bo'yicha tartiblab qaytaradi."""
    friend_ids = get_friend_ids(session, telegram_id)
    if not friend_ids:
        return []

    return list(
        session.scalars(
            select(User)
            .where(User.telegram_id.in_(friend_ids))
            .order_by(User.full_name.asc())
        ).all()
    )


def get_incoming_requests(session: Session, telegram_id: int) -> list[User]:
    """Joriy foydalanuvchiga kelgan, hali qabul qilinmagan so'rovlarni qaytaradi.

    Faqat `pending` holatdagi va `user_id_2` (qabul qiluvchi) joriy
    foydalanuvchi bo'lgan so'rovlar olinadi. Tartib — ism bo'yicha.
    """
    rows = session.scalars(
        select(User)
        .join(Friendship, Friendship.user_id_1 == User.telegram_id)
        .where(
            Friendship.user_id_2 == int(telegram_id),
            Friendship.status == FRIENDSHIP_PENDING,
        )
        .order_by(User.full_name.asc())
    ).all()
    return list(rows)


def decline_friend_request(
    session: Session, sender_tg_id: int, recipient_tg_id: int
) -> bool:
    """`sender_tg_id` → `recipient_tg_id` so'rovini o'chiradi (rad etish).

    Qaytaradi: `True` — so'rov o'chirildi, `False` — `pending` so'rov yo'q.
    """
    friendship = session.scalar(
        select(Friendship).where(
            Friendship.user_id_1 == int(sender_tg_id),
            Friendship.user_id_2 == int(recipient_tg_id),
            Friendship.status == FRIENDSHIP_PENDING,
        )
    )
    if friendship is None:
        return False

    session.delete(friendship)
    session.commit()
    return True


def set_user_visibility(session: Session, user: User, visibility: str) -> User:
    """Foydalanuvchining maxfiylik sozlamasini yangilaydi.

    Noto'g'ri qiymat uchun `ValueError` ko'tariladi.
    """
    if visibility not in VISIBILITY_VALUES:
        raise ValueError(f"visibility qiymati noto'g'ri: {visibility!r}")

    user.visibility = visibility
    session.commit()
    session.refresh(user)
    return user


class VisibilityRelations:
    """Joriy foydalanuvchiga tegishli individual istisnolar to'plami.

    - `my_never` / `my_always` — foydalanuvchi o'zi tanlagan odamlar;
    - `never_me` / `always_me` — foydalanuvchini o'z ro'yxatiga kiritgan odamlar.

    `never_share` har doim ustuvor: agar odam ikkala tomondan ham `never`
    ro'yxatida bo'lsa, juftlik ko'rinmaydi.
    """

    __slots__ = ("my_never", "my_always", "never_me", "always_me")

    def __init__(
        self,
        *,
        my_never: Optional[set[int]] = None,
        my_always: Optional[set[int]] = None,
        never_me: Optional[set[int]] = None,
        always_me: Optional[set[int]] = None,
    ) -> None:
        self.my_never = my_never or set()
        self.my_always = my_always or set()
        self.never_me = never_me or set()
        self.always_me = always_me or set()

    def is_blocked(self, other_id: int) -> bool:
        """Juftlikdan kamida bittasi `never_share` tanlaganini bildiradi."""
        other_id = int(other_id)
        return other_id in self.my_never or other_id in self.never_me

    def is_always(self, other_id: int) -> bool:
        """Juftlikdan kamida bittasi `always_share` tanlaganini bildiradi."""
        other_id = int(other_id)
        return other_id in self.my_always or other_id in self.always_me

    def mode_for(self, other_id: int) -> Optional[str]:
        """Foydalanuvchi o'zi tanlagan rejimni qaytaradi (bo'lmasa None)."""
        other_id = int(other_id)
        if other_id in self.my_never:
            return EXCEPTION_NEVER_SHARE
        if other_id in self.my_always:
            return EXCEPTION_ALWAYS_SHARE
        return None


def get_visibility_relations(
    session: Session, telegram_id: int
) -> VisibilityRelations:
    """Bitta so'rovda foydalanuvchiga tegishli barcha istisnolarni yig'adi."""
    rows = session.scalars(
        select(VisibilityException).where(
            or_(
                VisibilityException.owner_id == int(telegram_id),
                VisibilityException.target_id == int(telegram_id),
            )
        )
    ).all()

    relations = VisibilityRelations()
    for row in rows:
        if row.owner_id == int(telegram_id):
            if row.mode == EXCEPTION_NEVER_SHARE:
                relations.my_never.add(int(row.target_id))
            elif row.mode == EXCEPTION_ALWAYS_SHARE:
                relations.my_always.add(int(row.target_id))
            continue

        if row.mode == EXCEPTION_NEVER_SHARE:
            relations.never_me.add(int(row.owner_id))
        elif row.mode == EXCEPTION_ALWAYS_SHARE:
            relations.always_me.add(int(row.owner_id))

    return relations


def get_visibility_exception_modes(
    session: Session, owner_id: int
) -> dict[int, str]:
    """Foydalanuvchi o'zi tanlagan istisnolarni `target_id → mode` ko'rinishida qaytaradi."""
    rows = session.scalars(
        select(VisibilityException).where(
            VisibilityException.owner_id == int(owner_id)
        )
    ).all()
    return {int(row.target_id): row.mode for row in rows}


def get_visibility_exception_users(
    session: Session, owner_id: int, mode: str
) -> list[User]:
    """Berilgan ro'yxatdagi (`never_share`/`always_share`) odamlarni qaytaradi."""
    if mode not in EXCEPTION_MODES:
        raise ValueError(f"istisno rejimi noto'g'ri: {mode!r}")

    rows = session.scalars(
        select(User)
        .join(VisibilityException, VisibilityException.target_id == User.telegram_id)
        .where(
            VisibilityException.owner_id == int(owner_id),
            VisibilityException.mode == mode,
        )
        .order_by(User.full_name.asc())
    ).all()
    return list(rows)


def set_visibility_exception(
    session: Session, owner_id: int, target_id: int, mode: str
) -> VisibilityException:
    """Istisnoni qo'shadi yoki mavjudini yangi rejimga o'tkazadi.

    Bir juftlik uchun bitta yozuv saqlanadi: odamni `always_share` dan
    `never_share` ga (yoki teskarisiga) ko'chirish eskisini almashtiradi.
    """
    if mode not in EXCEPTION_MODES:
        raise ValueError(f"istisno rejimi noto'g'ri: {mode!r}")

    owner_id = int(owner_id)
    target_id = int(target_id)
    if owner_id == target_id:
        raise ValueError("O'zingizni istisnolar ro'yxatiga qo'sha olmaysiz")

    exception = session.scalar(
        select(VisibilityException).where(
            VisibilityException.owner_id == owner_id,
            VisibilityException.target_id == target_id,
        )
    )
    if exception is None:
        exception = VisibilityException(
            owner_id=owner_id,
            target_id=target_id,
            mode=mode,
        )
        session.add(exception)
    else:
        exception.mode = mode

    try:
        session.commit()
    except Exception:  # parallel so'rovlarda unique constraint
        session.rollback()
        exception = session.scalar(
            select(VisibilityException).where(
                VisibilityException.owner_id == owner_id,
                VisibilityException.target_id == target_id,
            )
        )
        if exception is None:
            raise
        exception.mode = mode
        session.commit()

    session.refresh(exception)
    return exception


def remove_visibility_exception(
    session: Session, owner_id: int, target_id: int
) -> bool:
    """Odamni ikkala ro'yxatdan ham o'chiradi.

    Qaytaradi: `True` — yozuv o'chirildi, `False` — istisno topilmadi.
    """
    exception = session.scalar(
        select(VisibilityException).where(
            VisibilityException.owner_id == int(owner_id),
            VisibilityException.target_id == int(target_id),
        )
    )
    if exception is None:
        return False

    session.delete(exception)
    session.commit()
    return True


def _may_view(
    viewer: User,
    target: User,
    friend_ids: set[int],
    relations: Optional[VisibilityRelations] = None,
) -> bool:
    """Bitta yo'nalishdagi ruxsatni tekshiradi.

    `all` — hammaga ochiq; `friends` — faqat do'stlarga ochiq; `none` — yopiq.
    `relations` berilganda `never_share` yopadi, `always_share` esa asosiy
    rejimdan qat'i nazar ochadi.
    """
    if relations is not None:
        if relations.is_blocked(target.telegram_id):
            return False
        if relations.is_always(target.telegram_id):
            return True

    if target.visibility == VISIBILITY_NONE:
        return False
    if target.visibility == VISIBILITY_ALL:
        return True
    if target.visibility == VISIBILITY_FRIENDS:
        return target.telegram_id in friend_ids
    return False


def as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Naive datetime'ni UTC deb hisoblab, vaqt mintaqasi bilan qaytaradi.

    SQLite `DateTime(timezone=True)` ustunlarini naive datetime sifatida
    qaytaradi, shuning uchun taqqoslashdan oldin normallashtirish kerak.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def active_vibe_text(user: User) -> Optional[str]:
    """Faqat muddati o'tmagan vibe matnini qaytaradi (aks holda None)."""
    if not user.vibe_text or user.vibe_expires_at is None:
        return None
    expires_at = as_utc(user.vibe_expires_at)
    if expires_at is None or expires_at <= utcnow():
        return None
    return user.vibe_text


def set_user_vibe(
    session: Session, user: User, text: str, expires_at: Optional[datetime]
) -> User:
    """Vibe'ni o'rnatadi yoki tozalaydi va tanlovni `vibe_logs`ga yozadi."""
    cleaned = (text or "").strip()
    if not cleaned or expires_at is None:
        user.vibe_text = None
        user.vibe_expires_at = None
    else:
        user.vibe_text = cleaned[:120]
        user.vibe_expires_at = as_utc(expires_at)
        session.add(VibeLog(user_id=user.telegram_id, vibe_text=user.vibe_text))

    session.commit()
    session.refresh(user)
    return user


def touch_user_activity(session: Session, user: User) -> User:
    """Foydalanuvchi bugun faol bo'lganini belgilaydi (kuniga bir marta)."""
    today = utcnow().date()
    if user.last_active_date == today:
        return user

    user.last_active_date = today
    user.active_days = int(user.active_days or 0) + 1
    session.commit()
    session.refresh(user)
    return user


def increment_ping_count(session: Session, user: User) -> User:
    """Qabul qilingan pinglar sonini oshiradi."""
    user.ping_count = int(user.ping_count or 0) + 1
    session.commit()
    session.refresh(user)
    return user


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Ikki koordinata orasidagi masofani metrda hisoblaydi (Haversine)."""
    earth_radius_m = 6_371_000.0
    phi1 = radians(float(lat1))
    phi2 = radians(float(lat2))
    d_phi = phi2 - phi1
    d_lambda = radians(float(lng2) - float(lng1))
    a = sin(d_phi / 2) ** 2 + cos(phi1) * cos(phi2) * sin(d_lambda / 2) ** 2
    return 2 * earth_radius_m * asin(sqrt(min(1.0, a)))


def is_pioneer(user: User) -> bool:
    """Foydalanuvchi ⚡ Pioneer maqomiga ega ekanini tekshiradi."""
    return int(user.referral_count or 0) >= PIONEER_REFERRAL_THRESHOLD


def parse_referral_param(start_param: Optional[str]) -> Optional[int]:
    """`inv_<telegram_id>` satridan taklif qiluvchining ID'sini ajratadi."""
    raw = (start_param or "").strip()
    if not raw.startswith(REFERRAL_PREFIX):
        return None
    try:
        referrer_id = int(raw[len(REFERRAL_PREFIX) :])
    except (TypeError, ValueError):
        return None
    if not 0 < referrer_id <= TELEGRAM_ID_MAX:
        return None
    return referrer_id


def apply_referral(
    session: Session, user: User, referrer_id: Optional[int]
) -> Optional[User]:
    """Referalni bir marta qo'llaydi va taklif qiluvchini qaytaradi.

    Qoidalar:
    - o'zini taklif qilish taqiqlanadi;
    - `referred_by` allaqachon to'ldirilgan bo'lsa, qayta hisoblanmaydi;
    - taklif qiluvchi bazada bo'lishi shart;
    - taklif qiluvchining `referral_count` qiymati bittaga oshadi;
    - ikkalasi darhol ko'rinishi uchun avtomatik `accepted` do'stlik yaratiladi
      (mavjud `pending` so'rov ham qabul qilingan holatga o'tadi).

    Qaytaradi: taklif qiluvchi `User` yoki referal qo'llanmagan bo'lsa `None`.
    """
    if referrer_id is None:
        return None

    referrer_id = int(referrer_id)
    if referrer_id == int(user.telegram_id) or user.referred_by is not None:
        return None

    referrer = get_user_by_telegram_id(session, referrer_id)
    if referrer is None:
        return None

    user.referred_by = referrer_id
    referrer.referral_count = int(referrer.referral_count or 0) + 1

    friendship = get_friendship(session, referrer.telegram_id, user.telegram_id)
    if friendship is None:
        session.add(
            Friendship(
                user_id_1=int(referrer.telegram_id),
                user_id_2=int(user.telegram_id),
                status=FRIENDSHIP_ACCEPTED,
            )
        )
    elif friendship.status != FRIENDSHIP_ACCEPTED:
        friendship.status = FRIENDSHIP_ACCEPTED

    session.commit()
    session.refresh(user)
    session.refresh(referrer)
    return referrer


def get_active_ads(session: Session) -> list[Ad]:
    """Faol reklamalarni yangidan eskiga tartibda qaytaradi."""
    return list(
        session.scalars(
            select(Ad)
            .where(Ad.is_active.is_(True))
            .order_by(Ad.created_at.desc(), Ad.id.desc())
        ).all()
    )


def get_ad_by_id(session: Session, ad_id: int) -> Optional[Ad]:
    """ID bo'yicha reklamani qaytaradi (topilmasa None)."""
    return session.get(Ad, int(ad_id))


def create_ad(
    session: Session,
    *,
    title: str,
    description: str,
    image_file_id: Optional[str] = None,
    image_url: Optional[str] = None,
    cta_text: str = "Batafsil",
    cta_url: Optional[str] = None,
    is_active: bool = True,
    created_by: Optional[int] = None,
    created_by_name: Optional[str] = None,
) -> Ad:
    """Yangi reklama yozuvini bazaga qo'shadi.

    `created_by`/`created_by_name` — reklamani qo'shgan adminning Telegram ID'si
    va ismi (statistika kartasida kim qo'shganini ko'rsatish uchun).
    """
    ad = Ad(
        title=title.strip()[:120],
        description=(description or "").strip(),
        image_file_id=(image_file_id or "").strip() or None,
        image_url=(image_url or "").strip() or None,
        cta_text=(cta_text or "Batafsil").strip()[:64] or "Batafsil",
        cta_url=(cta_url or "").strip() or None,
        is_active=bool(is_active),
        created_by=int(created_by) if created_by is not None else None,
        created_by_name=(created_by_name or "").strip()[:120] or None,
    )
    session.add(ad)
    session.commit()
    session.refresh(ad)
    return ad


def get_seen_ad_ids(session: Session, user_id: int) -> set[int]:
    """Foydalanuvchi ko'rgan reklamalar ID'lari to'plami."""
    rows = session.scalars(
        select(AdView.ad_id).where(AdView.user_id == int(user_id))
    ).all()
    return {int(row) for row in rows}


def mark_ad_view(session: Session, user_id: int, ad_id: int) -> bool:
    """Reklama ko'rilganini yozadi. Qaytaradi: `True` — yangi yozuv qo'shildi."""
    existing = session.scalar(
        select(AdView).where(
            AdView.user_id == int(user_id),
            AdView.ad_id == int(ad_id),
        )
    )
    if existing is not None:
        return False

    session.add(AdView(user_id=int(user_id), ad_id=int(ad_id)))
    try:
        session.commit()
    except Exception:  # parallel so'rovlarda unique constraint
        session.rollback()
        return False
    return True


def list_ads_with_stats(session: Session) -> list[tuple[Ad, int]]:
    """Barcha reklamalarni ko'rishlar soni bilan qaytaradi (admin panel uchun)."""
    rows = session.execute(
        select(Ad, func.count(AdView.id))
        .outerjoin(AdView, AdView.ad_id == Ad.id)
        .group_by(Ad.id)
        .order_by(Ad.created_at.desc(), Ad.id.desc())
    ).all()
    return [(row[0], int(row[1] or 0)) for row in rows]


def toggle_ad_active(session: Session, ad_id: int) -> Optional[Ad]:
    """Reklamani faol/nofaol holatini almashtiradi."""
    ad = get_ad_by_id(session, ad_id)
    if ad is None:
        return None
    ad.is_active = not bool(ad.is_active)
    session.commit()
    session.refresh(ad)
    return ad


def delete_ad(session: Session, ad_id: int) -> bool:
    """Reklamani va unga tegishli ko'rish yozuvlarini o'chiradi."""
    ad = get_ad_by_id(session, ad_id)
    if ad is None:
        return False

    session.query(AdView).filter(AdView.ad_id == ad.id).delete(synchronize_session=False)
    session.delete(ad)
    session.commit()
    return True


def top_vibe_since(
    session: Session, user_id: int, since: datetime
) -> Optional[tuple[str, int]]:
    """Berilgan vaqtdan buyon eng ko'p tanlangan vibe va uning soni."""
    row = session.execute(
        select(VibeLog.vibe_text, func.count(VibeLog.id).label("uses"))
        .where(
            VibeLog.user_id == int(user_id),
            VibeLog.created_at >= since,
        )
        .group_by(VibeLog.vibe_text)
        .order_by(func.count(VibeLog.id).desc(), VibeLog.vibe_text.asc())
        .limit(1)
    ).first()
    if row is None:
        return None
    return str(row[0]), int(row[1] or 0)


def get_visible_users(session: Session, viewer: User) -> list[User]:
    """Simmetriya qoidasi asosida ko'rinadigan foydalanuvchilarni qaytaradi.

    - `viewer.visibility == 'none'` bo'lsa — odatda bo'sh ro'yxat (u hech kimni
      ko'rmaydi), faqat `always_share` istisnosi qo'yilgan odamlar ko'rinadi;
    - `never_share` (ikki tomondan ham) juftlikni butunlay yashiradi va
      `always_share` dan ustuvor turadi;
    - qolgan holatda har bir nishon uchun ikki shart bajarilishi kerak:
      viewer nishonni ko'ra olsin VA nishon viewerga ruxsat bergan bo'lsin;
    - o'zi ro'yxatda qoladi (frontend uni alohida marker sifatida chizadi).
    """
    friend_ids = get_friend_ids(session, viewer.telegram_id)
    relations = get_visibility_relations(session, viewer.telegram_id)
    visible: list[User] = []

    for target in get_all_users(session):
        if target.telegram_id == viewer.telegram_id:
            if viewer.visibility != VISIBILITY_NONE:
                visible.append(target)
            continue

        if relations.is_blocked(target.telegram_id):
            continue

        # `always_share` asosiy rejimdan qat'i nazar juftlikni ochadi.
        if relations.is_always(target.telegram_id):
            visible.append(target)
            continue

        if viewer.visibility == VISIBILITY_NONE:
            continue

        target_is_friend = target.telegram_id in friend_ids
        viewer_can_see = viewer.visibility == VISIBILITY_ALL or (
            viewer.visibility == VISIBILITY_FRIENDS and target_is_friend
        )
        target_allows = _may_view(viewer, target, friend_ids, relations)

        if viewer_can_see and target_allows:
            visible.append(target)

    return visible


# ---------------------------------------------------------------------------
# Doiralar (Circles) — shaxsiy guruhlar, takliflar va rejim filtrlari
# ---------------------------------------------------------------------------


def _clean_circle_name(raw: str) -> str:
    """Doira nomini tozalaydi va uzunligini tekshiradi."""
    name = " ".join(str(raw or "").split())
    if not name:
        raise ValueError("Doira nomi bo'sh bo'lmasin")
    if len(name) > CIRCLE_NAME_MAX:
        raise ValueError(f"Doira nomi {CIRCLE_NAME_MAX} belgidan oshmasin")
    return name


def _clean_circle_emoji(raw: Optional[str]) -> str:
    """Emoji maydonini tozalaydi: bo'sh bo'lsa yulduzcha, 8 belgidan oshmasin."""
    emoji = str(raw or "").strip()
    if not emoji:
        emoji = "⭐"
    if len(emoji) > CIRCLE_EMOJI_MAX:
        raise ValueError(f"Emoji {CIRCLE_EMOJI_MAX} belgidan oshmasin")
    return emoji


def get_owned_circles(session: Session, owner_id: int) -> list[Circle]:
    """Foydalanuvchining doiralarini UI tartibida qaytaradi.

    Tartib: Oila → Do'stlar → custom doiralar → Ommaviy.
    """
    rows = session.scalars(
        select(Circle).where(Circle.owner_id == int(owner_id))
    ).all()
    return sorted(
        rows,
        key=lambda item: (_CIRCLE_KIND_ORDER.get(item.kind, 2), int(item.id or 0)),
    )


def get_circle(session: Session, circle_id: int) -> Optional[Circle]:
    """ID bo'yicha doirani qaytaradi (topilmasa None)."""
    return session.get(Circle, int(circle_id))


def get_owner_public_circle(session: Session, owner_id: int) -> Optional[Circle]:
    """Foydalanuvchining «Ommaviy» rejim doirasini qaytaradi."""
    return session.scalar(
        select(Circle).where(
            Circle.owner_id == int(owner_id),
            Circle.kind == CIRCLE_KIND_PUBLIC,
        )
    )


def ensure_default_circles(session: Session, owner_id: int) -> list[Circle]:
    """Sukut doiralarni (Oila, Do'stlar, Ommaviy) bir marta yaratadi.

    Funksiya idempotent: mavjud doiralar tegilmaydi. Parallel so'rovlarda
    unique constraint xatosi jim yutiladi va ro'yxat qayta o'qiladi.
    """
    owner_id = int(owner_id)
    existing = {circle.kind for circle in get_owned_circles(session, owner_id)}
    created = False
    for name, emoji, kind in DEFAULT_CIRCLE_SPECS:
        if kind in existing:
            continue
        session.add(
            Circle(
                owner_id=owner_id,
                name=name,
                emoji=emoji,
                kind=kind,
                is_default=kind != CIRCLE_KIND_PUBLIC,
                is_public_mode=kind == CIRCLE_KIND_PUBLIC,
                # Ommaviy rejim faqat foydalanuvchi yoqsa faol bo'ladi.
                is_sharing_enabled=kind != CIRCLE_KIND_PUBLIC,
            )
        )
        created = True

    if created:
        try:
            session.commit()
        except IntegrityError:
            session.rollback()

    return get_owned_circles(session, owner_id)


def create_circle(
    session: Session, owner_id: int, *, name: str, emoji: Optional[str] = None
) -> Circle:
    """Yangi custom doira yaratadi (limit va validatsiya bilan)."""
    owner_id = int(owner_id)
    ensure_default_circles(session, owner_id)

    custom_count = int(
        session.scalar(
            select(func.count(Circle.id)).where(
                Circle.owner_id == owner_id,
                Circle.kind == CIRCLE_KIND_CUSTOM,
            )
        )
        or 0
    )
    if custom_count >= CIRCLE_MAX_CUSTOM:
        raise ValueError(f"Ko'pi bilan {CIRCLE_MAX_CUSTOM} ta custom doira yaratish mumkin")

    circle = Circle(
        owner_id=owner_id,
        name=_clean_circle_name(name),
        emoji=_clean_circle_emoji(emoji),
        kind=CIRCLE_KIND_CUSTOM,
        is_default=False,
        is_public_mode=False,
        is_sharing_enabled=True,
    )
    session.add(circle)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ValueError("Bu nom bilan doira allaqachon mavjud") from exc
    session.refresh(circle)
    return circle


def update_circle(
    session: Session,
    circle: Circle,
    *,
    name: Optional[str] = None,
    emoji: Optional[str] = None,
    is_sharing_enabled: Optional[bool] = None,
) -> Circle:
    """Doirani yangilaydi: nom/emoji faqat custom doiralarda, ulashish hammada."""
    if name is not None or emoji is not None:
        if circle.is_default or circle.is_public_mode:
            raise ValueError("Sukut doiralarning nomi va emojisi o'zgartirilmaydi")

    if name is not None:
        circle.name = _clean_circle_name(name)
    if emoji is not None:
        circle.emoji = _clean_circle_emoji(emoji)
    if is_sharing_enabled is not None:
        circle.is_sharing_enabled = bool(is_sharing_enabled)

    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ValueError("Bu nom bilan doira allaqachon mavjud") from exc
    session.refresh(circle)
    return circle


def delete_circle(session: Session, circle: Circle) -> bool:
    """Custom doirani a'zolari bilan birga o'chiradi (sukut doiralar himoyalangan)."""
    if circle.is_default or circle.is_public_mode or circle.kind != CIRCLE_KIND_CUSTOM:
        raise ValueError("Faqat o'zingiz yaratgan doirani o'chirish mumkin")

    session.query(CircleMember).filter(CircleMember.circle_id == circle.id).delete(
        synchronize_session=False
    )
    session.delete(circle)
    session.commit()
    return True


def get_circle_member_rows(
    session: Session, circle_id: int, status: Optional[str] = None
) -> list[CircleMember]:
    """Doira a'zolik yozuvlarini (ixtiyoriy holat bo'yicha) qaytaradi."""
    query = select(CircleMember).where(CircleMember.circle_id == int(circle_id))
    if status is not None:
        query = query.where(CircleMember.status == status)
    return list(session.scalars(query.order_by(CircleMember.id.asc())).all())


def find_user_by_username(session: Session, username: str) -> Optional[User]:
    """@username bo'yicha foydalanuvchini topadi (registrga sezgir emas)."""
    handle = str(username or "").strip().lstrip("@").strip().lower()
    if not handle:
        return None
    return session.scalar(
        select(User).where(func.lower(User.username) == handle)
    )


def get_circle_member_counts(
    session: Session, circle_ids: list[int], status: str = CIRCLE_MEMBER_ACCEPTED
) -> dict[int, int]:
    """Bir nechta doira uchun a'zolar sonini bitta so'rovda qaytaradi."""
    ids = [int(item) for item in circle_ids]
    if not ids:
        return {}
    rows = session.execute(
        select(CircleMember.circle_id, func.count(CircleMember.id))
        .where(
            CircleMember.circle_id.in_(ids),
            CircleMember.status == status,
        )
        .group_by(CircleMember.circle_id)
    ).all()
    return {int(row[0]): int(row[1] or 0) for row in rows}


def get_circle_member_ids(
    session: Session, circle_id: int, status: str = CIRCLE_MEMBER_ACCEPTED
) -> set[int]:
    """Doiraning (sukut bo'yicha tasdiqlangan) a'zolari Telegram ID'lari."""
    rows = session.scalars(
        select(CircleMember.user_id).where(
            CircleMember.circle_id == int(circle_id),
            CircleMember.status == status,
        )
    ).all()
    return {int(row) for row in rows}


def get_circle_member_users(
    session: Session, circle_id: int, status: str = CIRCLE_MEMBER_ACCEPTED
) -> list[User]:
    """Doira a'zolarini `User` obyektlari sifatida (ism bo'yicha) qaytaradi."""
    rows = session.scalars(
        select(User)
        .join(CircleMember, CircleMember.user_id == User.telegram_id)
        .where(
            CircleMember.circle_id == int(circle_id),
            CircleMember.status == status,
        )
        .order_by(User.full_name.asc())
    ).all()
    return list(rows)


def get_circle_membership(
    session: Session, circle_id: int, user_id: int
) -> Optional[CircleMember]:
    """Bitta doira va foydalanuvchi uchun a'zolik yozuvini qaytaradi."""
    return session.scalar(
        select(CircleMember).where(
            CircleMember.circle_id == int(circle_id),
            CircleMember.user_id == int(user_id),
        )
    )


def invite_to_circle(
    session: Session, circle: Circle, inviter_id: int, target_id: int
) -> tuple[CircleMember, str]:
    """Doiraga taklif yozuvini yaratadi yoki mavjudini yangilaydi.

    Qaytaradi: `(yozuv, holat)` — holat `created`, `resent`, `already_member`
    yoki `reactivated` bo'ladi. Taklif faqat qabul qilingandan keyin a'zolik
    hisoblanadi.
    """
    inviter_id = int(inviter_id)
    target_id = int(target_id)
    if target_id == inviter_id or target_id == int(circle.owner_id):
        raise ValueError("O'zingizni yoki doira egasini taklif qilib bo'lmaydi")
    if circle.is_public_mode:
        raise ValueError("«Ommaviy» rejimga a'zo taklif qilinmaydi — uni yoqish kifoya")

    existing = get_circle_membership(session, circle.id, target_id)
    if existing is not None:
        if existing.status == CIRCLE_MEMBER_ACCEPTED:
            return existing, "already_member"
        if existing.status == CIRCLE_MEMBER_PENDING:
            existing.invited_by = inviter_id
            session.commit()
            session.refresh(existing)
            return existing, "resent"
        existing.status = CIRCLE_MEMBER_PENDING
        existing.invited_by = inviter_id
        existing.responded_at = None
        session.commit()
        session.refresh(existing)
        return existing, "reactivated"

    member_count = int(
        session.scalar(
            select(func.count(CircleMember.id)).where(
                CircleMember.circle_id == int(circle.id),
                CircleMember.status.in_(
                    (CIRCLE_MEMBER_PENDING, CIRCLE_MEMBER_ACCEPTED)
                ),
            )
        )
        or 0
    )
    if member_count >= CIRCLE_MAX_MEMBERS:
        raise ValueError(f"Doirada ko'pi bilan {CIRCLE_MAX_MEMBERS} ta a'zo bo'lishi mumkin")

    member = CircleMember(
        circle_id=int(circle.id),
        user_id=target_id,
        status=CIRCLE_MEMBER_PENDING,
        invited_by=inviter_id,
    )
    session.add(member)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        member = get_circle_membership(session, circle.id, target_id)
        if member is None:
            raise
        return member, "resent"
    session.refresh(member)
    return member, "created"


def respond_to_circle_invitation(
    session: Session, circle_id: int, user_id: int, accept: bool
) -> Optional[CircleMember]:
    """Taklifni qabul qiladi yoki rad etadi.

    Faqat `pending` yozuv ustida ishlaydi. Qabul qilinganda a'zolik ikki
    tomonlama bo'ladi: taklif qiluvchi (doira egasi) ham javob beruvchining
    shu turdagi doirasiga `accepted` a'zo sifatida qo'shiladi. Shu tufayli
    «Oila» kabi doiralar ikkala tomonda ham bir xil ko'rinadi.

    Qaytaradi: yangilangan yozuv yoki taklif topilmasa `None`.
    """
    member = get_circle_membership(session, circle_id, user_id)
    if member is None or member.status != CIRCLE_MEMBER_PENDING:
        return None

    member.status = CIRCLE_MEMBER_ACCEPTED if accept else CIRCLE_MEMBER_DECLINED
    member.responded_at = utcnow()

    if accept:
        circle = session.get(Circle, int(circle_id))
        if circle is not None:
            # Javob beruvchining sukut doiralari mavjudligini ta'minlaymiz.
            ensure_default_circles(session, int(user_id))
            conditions = [
                Circle.owner_id == int(user_id),
                Circle.kind == circle.kind,
            ]
            if circle.kind == CIRCLE_KIND_CUSTOM:
                conditions.append(Circle.name == circle.name)
            counterpart = session.scalar(select(Circle).where(*conditions))

            if counterpart is not None and int(counterpart.id) != int(circle.id):
                reverse = get_circle_membership(
                    session, counterpart.id, int(circle.owner_id)
                )
                if reverse is None:
                    session.add(
                        CircleMember(
                            circle_id=int(counterpart.id),
                            user_id=int(circle.owner_id),
                            status=CIRCLE_MEMBER_ACCEPTED,
                            invited_by=int(user_id),
                            responded_at=utcnow(),
                        )
                    )
                elif reverse.status != CIRCLE_MEMBER_ACCEPTED:
                    reverse.status = CIRCLE_MEMBER_ACCEPTED
                    reverse.responded_at = utcnow()

    session.commit()
    session.refresh(member)
    return member


def remove_circle_member(session: Session, circle_id: int, user_id: int) -> bool:
    """A'zoni (yoki kutilayotgan taklifni) doiradan o'chiradi."""
    member = get_circle_membership(session, circle_id, user_id)
    if member is None:
        return False
    session.delete(member)
    session.commit()
    return True


def get_pending_circle_invitations(
    session: Session, user_id: int
) -> list[tuple[CircleMember, Circle, User]]:
    """Foydalanuvchiga kelgan, hali javob berilmagan doira takliflari."""
    rows = session.execute(
        select(CircleMember, Circle, User)
        .join(Circle, Circle.id == CircleMember.circle_id)
        .join(User, User.telegram_id == Circle.owner_id)
        .where(
            CircleMember.user_id == int(user_id),
            CircleMember.status == CIRCLE_MEMBER_PENDING,
        )
        .order_by(CircleMember.created_at.desc(), CircleMember.id.desc())
    ).all()
    return [(row[0], row[1], row[2]) for row in rows]


def get_public_share_ids(session: Session) -> set[int]:
    """«Ommaviy» rejimda ulashishni yoqqan foydalanuvchilar Telegram ID'lari."""
    rows = session.scalars(
        select(Circle.owner_id).where(
            Circle.kind == CIRCLE_KIND_PUBLIC,
            Circle.is_sharing_enabled.is_(True),
        )
    ).all()
    return {int(row) for row in rows}


def get_circle_share_flags(
    session: Session, viewer_id: int, target_ids: list[int]
) -> dict[int, bool]:
    """Nishonlar joriy foydalanuvchi bilan qaysi doiralar orqali ulashayotganini hisoblaydi.

    Qaytaradi: faqat cheklov qo'yilgan nishonlar uchun `{telegram_id: bool}`.
    Ro'yxatda yo'q nishon — o'z doiralari orqali bog'lanmagan, ya'ni unga
    doira darajasidagi cheklov qo'llanmaydi (asosiy visibility qoidalari ishlaydi).

    Mantiq: nishonning joriy foydalanuvchiga tegishli doiralari ichida
    kamida bittasi ulashishni yoqqan bo'lsa — ko'rinadi. `friends` turi
    do'stlarga, `public` turi hammaga ta'sir qiladi.
    """
    viewer_id = int(viewer_id)
    ids = [int(item) for item in target_ids if int(item) != viewer_id]
    if not ids:
        return {}

    rows = session.execute(
        select(Circle.id, Circle.owner_id, Circle.kind, Circle.is_sharing_enabled).where(
            Circle.owner_id.in_(ids)
        )
    ).all()
    if not rows:
        return {}

    circle_ids = [int(row[0]) for row in rows]
    member_circle_ids = {
        int(value)
        for value in session.scalars(
            select(CircleMember.circle_id).where(
                CircleMember.user_id == viewer_id,
                CircleMember.status == CIRCLE_MEMBER_ACCEPTED,
                CircleMember.circle_id.in_(circle_ids),
            )
        ).all()
    }
    friend_ids = get_friend_ids(session, viewer_id)

    relevant: set[int] = set()
    allowed: dict[int, bool] = {}
    for circle_id, owner_id, kind, sharing in rows:
        owner_id = int(owner_id)
        is_relevant = (
            kind == CIRCLE_KIND_PUBLIC
            or (kind == CIRCLE_KIND_FRIENDS and owner_id in friend_ids)
            or int(circle_id) in member_circle_ids
        )
        if not is_relevant:
            continue
        relevant.add(owner_id)
        allowed[owner_id] = bool(allowed.get(owner_id)) or bool(sharing)

    return {owner_id: allowed.get(owner_id, False) for owner_id in relevant}


def filter_users_for_circle(
    session: Session, viewer: User, users: list[User], circle: Circle
) -> list[User]:
    """Xarita foydalanuvchilarini aktiv doira/rejimga mos filtrlaydi.

    - `Ommaviy`: faqat ommaviy ulashishni yoqqanlar (o'zi doim ko'rinadi);
    - `Do'stlar`: do'stlar + doiradagi tasdiqlangan a'zolar;
    - `Oila`/custom: faqat doiradagi tasdiqlangan a'zolar.

    Qo'shimcha: nishonning shu doiradagi ulashishi o'chirilgan bo'lsa,
    u ro'yxatdan chiqariladi (`is_sharing_enabled`).
    """
    viewer_id = int(viewer.telegram_id)

    if circle.is_public_mode:
        public_ids = get_public_share_ids(session)

        def is_allowed(telegram_id: int) -> bool:
            return telegram_id == viewer_id or telegram_id in public_ids

    else:
        member_ids = get_circle_member_ids(session, circle.id)
        if circle.kind == CIRCLE_KIND_FRIENDS:
            member_ids = member_ids | get_friend_ids(session, viewer_id)

        def is_allowed(telegram_id: int) -> bool:
            return telegram_id == viewer_id or telegram_id in member_ids

    target_ids = [item.telegram_id for item in users if item.telegram_id != viewer_id]
    share_flags = get_circle_share_flags(session, viewer_id, target_ids)

    return [
        item
        for item in users
        if is_allowed(int(item.telegram_id))
        and share_flags.get(int(item.telegram_id), True)
    ]
