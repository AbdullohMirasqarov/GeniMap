"""GeniMap — referal, visibility istisnolari va Vibe muddati uchun avtomatik testlar.

Testlar haqiqiy bazaga va Telegram API'ga murojaat qilmaydi: `DATABASE_URL`
vaqtinchalik SQLite fayliga almashtiriladi, HTTP so'rovlar esa FastAPI
`TestClient` orqali imzolangan sessiya tokeni bilan yuboriladi.

Ishga tushirish:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import atexit
import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.parse
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Bu qiymatlar `database`/`main` import qilinishidan OLDIN o'rnatilishi shart.
_TMP_DIR = Path(tempfile.mkdtemp(prefix="genimap-tests-"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP_DIR / 'test.db').as_posix()}"
os.environ["BOT_TOKEN"] = "123456:TEST-TOKEN"
os.environ["WEBAPP_URL"] = "https://genimap.test"
os.environ["GENIMAP_SESSION_TTL"] = "3600"
# Vaqtinchalik baza fayli butun test sessiyasi davomida kerak — oxirida tozalanadi.
atexit.register(shutil.rmtree, _TMP_DIR, True)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

import database  # noqa: E402
import main  # noqa: E402
from database import (  # noqa: E402
    EXCEPTION_ALWAYS_SHARE,
    EXCEPTION_NEVER_SHARE,
    FRIENDSHIP_ACCEPTED,
    FRIENDSHIP_PENDING,
    VISIBILITY_ALL,
    VISIBILITY_NONE,
    Base,
    Friendship,
    SessionLocal,
    VisibilityException,
    active_vibe_text,
    apply_referral,
    are_friends,
    get_friend_ids,
    get_user_by_telegram_id,
    is_pioneer,
    upsert_user,
    utcnow,
)


def build_init_data(telegram_id: int, first_name: str = "Test") -> str:
    """`main.validate_init_data` qabul qiladigan imzolangan initData yasaydi."""
    payload = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": int(telegram_id), "first_name": first_name}, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(payload.items()))
    secret = hmac.new(b"WebAppData", main.BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    signature = hmac.new(secret, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode({**payload, "hash": signature})


def iso_in(hours: float) -> str:
    """Hozirdan `hours` soat keyingi UTC vaqtni ISO-8601 ko'rinishida qaytaradi."""
    return (utcnow() + timedelta(hours=hours)).isoformat()


class GeniMapTestBase(unittest.TestCase):
    """Har bir test uchun toza baza va HTTP klient tayyorlaydi."""

    @classmethod
    def setUpClass(cls) -> None:
        # Lifespan (bot polling) ishga tushmasligi uchun klient kontekst menejerisiz yaratiladi.
        cls.client = TestClient(main.app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()

    def setUp(self) -> None:
        Base.metadata.drop_all(bind=database.engine)
        Base.metadata.create_all(bind=database.engine)
        self.session = SessionLocal()

    def tearDown(self) -> None:
        self.session.close()

    # ------------------------------------------------------------------ helpers

    def make_user(
        self,
        telegram_id: int,
        name: str,
        *,
        username: str | None = None,
        visibility: str = VISIBILITY_ALL,
        lat: float | None = None,
        lng: float | None = None,
    ):
        """Test foydalanuvchisini bazaga yozadi."""
        user = upsert_user(
            self.session,
            telegram_id=int(telegram_id),
            full_name=name,
            username=username,
        )
        user.visibility = visibility
        if lat is not None and lng is not None:
            user.lat = float(lat)
            user.lng = float(lng)
            user.last_updated = utcnow()
        self.session.commit()
        self.session.refresh(user)
        return user

    def headers(self, telegram_id: int) -> dict[str, str]:
        """Berilgan foydalanuvchi uchun imzolangan sessiya sarlavhasi."""
        token, _ = main.create_session_token(int(telegram_id))
        return {"Authorization": f"Bearer {token}"}

    def visible_ids(self, telegram_id: int) -> list[int]:
        """`/get_users` qaytargan Telegram ID'lar ro'yxati."""
        response = self.client.get("/get_users", headers=self.headers(telegram_id))
        self.assertEqual(response.status_code, 200, response.text)
        return [item["telegram_id"] for item in response.json()["users"]]

    def set_exception(self, owner_id: int, target_id: int, mode: str):
        """Istisnoni API orqali qo'shadi (frontend ishlatadigan yo'l bilan)."""
        return self.client.post(
            "/visibility_exceptions",
            json={"target_tg_id": int(target_id), "mode": mode},
            headers=self.headers(owner_id),
        )

    def befriend(self, first_id: int, second_id: int) -> None:
        """Ikki foydalanuvchini to'g'ridan-to'g'ri do'st qiladi."""
        self.session.add(
            Friendship(
                user_id_1=int(first_id),
                user_id_2=int(second_id),
                status=FRIENDSHIP_ACCEPTED,
            )
        )
        self.session.commit()


class ReferralTests(GeniMapTestBase):
    """Referal qoidalari: o'zini taklif qilish, takror, Pioneer va do'stlik."""

    def test_self_referral_is_rejected(self):
        ali = self.make_user(1001, "Ali")
        self.assertIsNone(apply_referral(self.session, ali, 1001))
        self.session.refresh(ali)
        self.assertIsNone(ali.referred_by)
        self.assertEqual(ali.referral_count, 0)
        self.assertFalse(is_pioneer(ali))

    def test_repeated_referral_is_ignored(self):
        ali = self.make_user(1001, "Ali")
        vali = self.make_user(1002, "Vali")
        soli = self.make_user(1003, "Soli")

        self.assertIsNotNone(apply_referral(self.session, vali, 1001))
        self.session.refresh(vali)
        self.assertEqual(vali.referred_by, 1001)

        # Ikkinchi urinish boshqa taklif qiluvchi bilan ham hisoblanmaydi.
        self.assertIsNone(apply_referral(self.session, vali, 1003))
        self.session.refresh(ali)
        self.session.refresh(vali)
        self.session.refresh(soli)
        self.assertEqual(vali.referred_by, 1001)
        self.assertEqual(ali.referral_count, 1)
        self.assertEqual(soli.referral_count, 0)

    def test_referral_with_unknown_referrer_is_ignored(self):
        vali = self.make_user(1002, "Vali")
        self.assertIsNone(apply_referral(self.session, vali, 999_999))
        self.session.refresh(vali)
        self.assertIsNone(vali.referred_by)

    def test_third_referral_creates_friendship_and_unlocks_pioneer(self):
        ali = self.make_user(1101, "Ali")
        invited_ids = (1102, 1103, 1104)

        for index, telegram_id in enumerate(invited_ids, start=1):
            invited = self.make_user(telegram_id, f"Do'st {index}")
            self.assertIsNotNone(apply_referral(self.session, invited, 1101))
            self.session.refresh(ali)
            self.assertFalse(invited.referred_by is None)
            self.assertEqual(ali.referral_count, index)
            # Pioneer 3 ta taklifdan keyin ochiladi (2 tada hali yo'q).
            self.assertEqual(is_pioneer(ali), index >= 3)

        self.assertEqual(get_friend_ids(self.session, 1101), set(invited_ids))

    def test_referral_accepts_existing_pending_request(self):
        ali = self.make_user(1201, "Ali")
        vali = self.make_user(1202, "Vali")
        self.session.add(
            Friendship(user_id_1=1202, user_id_2=1201, status=FRIENDSHIP_PENDING)
        )
        self.session.commit()

        apply_referral(self.session, vali, 1201)
        self.assertTrue(are_friends(self.session, 1201, 1202))
        self.assertEqual(len(get_friend_ids(self.session, 1201)), 1)

    def test_auth_applies_referral_only_once(self):
        self.make_user(1301, "Ali")
        self.make_user(1303, "Cid")

        response = self.client.post(
            "/auth",
            json={"init_data": build_init_data(1302, "Bob"), "start_param": "inv_1301"},
        )
        self.assertEqual(response.status_code, 200, response.text)

        # Qayta kirishda `start_param` boshqa taklif qiluvchini ko'rsatsa ham hisoblanmaydi.
        again = self.client.post(
            "/auth",
            json={"init_data": build_init_data(1302, "Bob"), "start_param": "inv_1303"},
        )
        self.assertEqual(again.status_code, 200, again.text)

        self.session.expire_all()
        ali = get_user_by_telegram_id(self.session, 1301)
        cid = get_user_by_telegram_id(self.session, 1303)
        bob = get_user_by_telegram_id(self.session, 1302)
        self.assertEqual(ali.referral_count, 1)
        self.assertEqual(cid.referral_count, 0)
        self.assertEqual(bob.referred_by, 1301)

        info = self.client.get("/referral_info", headers=self.headers(1301))
        self.assertEqual(info.status_code, 200, info.text)
        body = info.json()
        self.assertEqual(body["referral_count"], 1)
        self.assertFalse(body["is_pioneer"])
        self.assertEqual(body["bonus_vibe_hours"], 24)
        self.assertEqual(body["pioneer_vibe_hours"], 48)

    def test_auth_ignores_self_invite(self):
        response = self.client.post(
            "/auth",
            json={"init_data": build_init_data(1304, "Self"), "start_param": "inv_1304"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.session.expire_all()
        self.assertIsNone(get_user_by_telegram_id(self.session, 1304).referred_by)


class VisibilityExceptionTests(GeniMapTestBase):
    """Individual istisnolar: never_share simmetriyasi, ustuvorligi, always_share."""

    def test_never_share_hides_both_directions(self):
        self.make_user(2001, "Ali")
        self.make_user(2002, "Bob")

        # Boshlang'ich holat: ikkalasi ham bir-birini ko'radi.
        self.assertIn(2002, self.visible_ids(2001))
        self.assertIn(2001, self.visible_ids(2002))

        response = self.set_exception(2001, 2002, EXCEPTION_NEVER_SHARE)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["counts"]["never_share"], 1)

        # A → B va B → A yo'nalishlarining ikkalasi ham yopiq.
        self.assertNotIn(2002, self.visible_ids(2001))
        self.assertNotIn(2001, self.visible_ids(2002))

    def test_never_share_beats_always_share(self):
        self.make_user(2101, "Ali")
        self.make_user(2102, "Bob")

        self.assertEqual(
            self.set_exception(2101, 2102, EXCEPTION_NEVER_SHARE).status_code, 200
        )
        # Bob Ali'ni «har doim ulashish»ga qo'shsa ham never_share ustuvor.
        self.assertEqual(
            self.set_exception(2102, 2101, EXCEPTION_ALWAYS_SHARE).status_code, 200
        )

        self.assertNotIn(2102, self.visible_ids(2101))
        self.assertNotIn(2101, self.visible_ids(2102))

    def test_switching_mode_replaces_single_record(self):
        self.make_user(2201, "Ali")
        self.make_user(2202, "Bob")

        self.set_exception(2201, 2202, EXCEPTION_NEVER_SHARE)
        self.assertNotIn(2202, self.visible_ids(2201))

        self.assertEqual(
            self.set_exception(2201, 2202, EXCEPTION_ALWAYS_SHARE).status_code, 200
        )
        self.session.expire_all()
        rows = self.session.scalars(
            select(VisibilityException).where(VisibilityException.owner_id == 2201)
        ).all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].mode, EXCEPTION_ALWAYS_SHARE)
        self.assertIn(2202, self.visible_ids(2201))

    def test_always_share_works_in_none_mode(self):
        self.make_user(2301, "Ali", visibility=VISIBILITY_NONE)
        self.make_user(2302, "Bob", visibility=VISIBILITY_NONE)
        self.make_user(2303, "Cid", visibility=VISIBILITY_NONE)

        # «Hech kimga» rejimida hech kim ko'rinmaydi.
        self.assertNotIn(2302, self.visible_ids(2301))

        self.assertEqual(
            self.set_exception(2301, 2302, EXCEPTION_ALWAYS_SHARE).status_code, 200
        )
        # Istisno juftlikni simmetrik ochadi: A B'ni, B A'ni ko'radi.
        self.assertIn(2302, self.visible_ids(2301))
        self.assertIn(2301, self.visible_ids(2302))
        # Ro'yxatga kirmagan odam yopiq qoladi.
        self.assertNotIn(2303, self.visible_ids(2301))
        self.assertNotIn(2302, self.visible_ids(2303))

    def test_exception_requires_existing_target_and_rejects_self(self):
        self.make_user(2401, "Ali")
        self.assertEqual(
            self.set_exception(2401, 2401, EXCEPTION_NEVER_SHARE).status_code, 400
        )
        self.assertEqual(
            self.set_exception(2401, 999_999, EXCEPTION_NEVER_SHARE).status_code, 404
        )

    def test_delete_removes_exception_and_restores_visibility(self):
        self.make_user(2501, "Ali")
        self.make_user(2502, "Bob")
        self.set_exception(2501, 2502, EXCEPTION_NEVER_SHARE)
        self.assertNotIn(2502, self.visible_ids(2501))

        response = self.client.delete(
            "/visibility_exceptions/2502", headers=self.headers(2501)
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["counts"]["never_share"], 0)
        self.assertIn(2502, self.visible_ids(2501))

    def test_get_friends_hides_location_for_never_share(self):
        self.make_user(2601, "Ali", lat=41.3111, lng=69.2401)
        self.make_user(2602, "Bob", lat=41.3200, lng=69.2500)
        self.make_user(2603, "Cid", lat=41.3112, lng=69.2402)
        self.befriend(2601, 2602)
        self.befriend(2601, 2603)

        # Bob Ali'ga lokatsiyasini ko'rsatmaydi.
        self.assertEqual(
            self.set_exception(2602, 2601, EXCEPTION_NEVER_SHARE).status_code, 200
        )

        response = self.client.get("/get_friends", headers=self.headers(2601))
        self.assertEqual(response.status_code, 200, response.text)
        friends = {item["telegram_id"]: item for item in response.json()["friends"]}

        # Do'st ro'yxatda qoladi, lekin koordinata/masofa oshkor bo'lmaydi.
        self.assertIn(2602, friends)
        self.assertIsNone(friends[2602]["lat"])
        self.assertIsNone(friends[2602]["lng"])
        self.assertIsNone(friends[2602]["last_updated"])
        self.assertIsNone(friends[2602]["distance_m"])
        self.assertFalse(friends[2602]["is_nearby"])

        # Oddiy do'st uchun koordinata va masofa saqlanadi.
        self.assertIsNotNone(friends[2603]["lat"])
        self.assertIsInstance(friends[2603]["distance_m"], int)


class VibeDurationTests(GeniMapTestBase):
    """Vibe muddati: oddiy foydalanuvchi 24 soat, Pioneer 48 soat."""

    def test_regular_user_cannot_exceed_24_hours(self):
        self.make_user(3001, "Ali")
        response = self.client.post(
            "/update_vibe",
            json={"text": "☕ Kofe", "expires_at": iso_in(47)},
            headers=self.headers(3001),
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("24 soat", response.json()["detail"])
        self.session.expire_all()
        self.assertIsNone(get_user_by_telegram_id(self.session, 3001).vibe_text)

    def test_regular_user_can_set_24_hours(self):
        self.make_user(3002, "Ali")
        response = self.client.post(
            "/update_vibe",
            json={"text": "☕ Kofe", "expires_at": iso_in(23)},
            headers=self.headers(3002),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["vibe_text"], "☕ Kofe")

    def test_pioneer_can_set_48_hours(self):
        ali = self.make_user(3101, "Ali")
        for telegram_id in (3102, 3103, 3104):
            invited = self.make_user(telegram_id, f"Do'st {telegram_id}")
            apply_referral(self.session, invited, 3101)
        self.session.refresh(ali)
        self.assertTrue(is_pioneer(ali))

        allowed = self.client.post(
            "/update_vibe",
            json={"text": "🏋️ Zal", "expires_at": iso_in(47)},
            headers=self.headers(3101),
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["vibe_text"], "🏋️ Zal")

    def test_pioneer_cannot_exceed_48_hours(self):
        ali = self.make_user(3201, "Ali")
        for telegram_id in (3202, 3203, 3204):
            apply_referral(self.session, self.make_user(telegram_id, f"Do'st {telegram_id}"), 3201)
        self.session.refresh(ali)
        self.assertTrue(is_pioneer(ali))

        response = self.client.post(
            "/update_vibe",
            json={"text": "📚 O'qish", "expires_at": iso_in(49)},
            headers=self.headers(3201),
        )
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("48 soat", response.json()["detail"])

    def test_expired_vibe_is_not_returned(self):
        user = self.make_user(3301, "Ali")
        self.client.post(
            "/update_vibe",
            json={"text": "⚽ O'yin", "expires_at": iso_in(2)},
            headers=self.headers(3301),
        )

        self.session.expire_all()
        stored = get_user_by_telegram_id(self.session, 3301)
        stored.vibe_expires_at = utcnow() - timedelta(minutes=1)
        self.session.commit()

        self.assertIsNone(active_vibe_text(get_user_by_telegram_id(self.session, 3301)))

        response = self.client.get("/get_users", headers=self.headers(3301))
        self.assertEqual(response.status_code, 200, response.text)
        me = next(item for item in response.json()["users"] if item["telegram_id"] == 3301)
        self.assertIsNone(me["vibe_text"])
        self.assertIsNone(me["vibe_expires_at"])

    def test_vibe_requires_future_expiry(self):
        self.make_user(3401, "Ali")
        response = self.client.post(
            "/update_vibe",
            json={"text": "🏠 Uyda", "expires_at": iso_in(-1)},
            headers=self.headers(3401),
        )
        self.assertEqual(response.status_code, 422, response.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
