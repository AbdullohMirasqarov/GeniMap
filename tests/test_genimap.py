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
from unittest.mock import AsyncMock, patch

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


def build_init_data(telegram_id: int, first_name: str = "Test", *, start_param: str | None = None) -> str:
    """`main.validate_init_data` qabul qiladigan imzolangan initData yasaydi."""
    payload = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": int(telegram_id), "first_name": first_name}, separators=(",", ":")),
    }
    if start_param is not None:
        payload["start_param"] = start_param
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


class CircleTests(GeniMapTestBase):
    """Doiralar: default'lar, custom doiralar, taklif oqimi va ommaviy rejim."""

    def setUp(self) -> None:
        super().setUp()
        # Bot xabari test paytida haqiqiy Telegram API'ga chiqmasin.
        self.bot_patch = patch("main.send_circle_invite", new=AsyncMock(return_value=True))
        self.bot_patch.start()

    def tearDown(self) -> None:
        self.bot_patch.stop()
        super().tearDown()

    # ------------------------------------------------------------------ helpers

    def circles(self, telegram_id: int) -> dict:
        response = self.client.get("/circles", headers=self.headers(telegram_id))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def circle_of(self, telegram_id: int, kind: str) -> dict:
        return next(
            item for item in self.circles(telegram_id)["circles"] if item["kind"] == kind
        )

    def circle_visible_ids(self, telegram_id: int, circle_id: int) -> list[int]:
        response = self.client.get(
            f"/get_users?circle_id={circle_id}", headers=self.headers(telegram_id)
        )
        self.assertEqual(response.status_code, 200, response.text)
        return [item["telegram_id"] for item in response.json()["users"]]

    def invite(self, owner_id: int, circle_id: int, **body):
        return self.client.post(
            f"/circles/{circle_id}/invite",
            json=body,
            headers=self.headers(owner_id),
        )

    # -------------------------------------------------------------------- tests

    def test_default_circles_are_created_once(self):
        self.make_user(4001, "Ali")

        state = self.circles(4001)
        self.assertEqual([item["kind"] for item in state["circles"]], ["family", "friends", "public"])
        self.assertEqual([item["emoji"] for item in state["circles"]], ["🏠", "🤝", "🌐"])
        self.assertTrue(state["circles"][0]["is_default"])
        # Ommaviy rejim sukut bo'yicha o'chiq.
        self.assertFalse(state["circles"][2]["is_sharing_enabled"])
        self.assertFalse(state["public_sharing"])
        self.assertEqual(state["pending_invites"], [])

        again = self.circles(4001)
        self.assertEqual(
            [item["id"] for item in again["circles"]],
            [item["id"] for item in state["circles"]],
        )

    def test_custom_circle_create_validation_and_delete(self):
        self.make_user(4101, "Ali")

        created = self.client.post(
            "/circles", json={"name": "Kursdoshlar", "emoji": "🎓"}, headers=self.headers(4101)
        )
        self.assertEqual(created.status_code, 200, created.text)
        circle = created.json()["circle"]
        self.assertEqual(circle["kind"], "custom")
        self.assertFalse(circle["is_default"])
        self.assertTrue(circle["is_sharing_enabled"])

        duplicate = self.client.post(
            "/circles", json={"name": "Kursdoshlar"}, headers=self.headers(4101)
        )
        self.assertEqual(duplicate.status_code, 400, duplicate.text)

        too_long = self.client.post(
            "/circles", json={"name": "x" * 41}, headers=self.headers(4101)
        )
        self.assertEqual(too_long.status_code, 422, too_long.text)

        empty = self.client.post("/circles", json={"name": "   "}, headers=self.headers(4101))
        self.assertEqual(empty.status_code, 400, empty.text)

        # Default doira nomini o'zgartirib bo'lmaydi, lekin ulashishni boshqarish mumkin.
        family = self.circle_of(4101, "family")
        rename = self.client.patch(
            f"/circles/{family['id']}", json={"name": "Boshqa"}, headers=self.headers(4101)
        )
        self.assertEqual(rename.status_code, 400, rename.text)

        toggle = self.client.patch(
            f"/circles/{family['id']}",
            json={"is_sharing_enabled": False},
            headers=self.headers(4101),
        )
        self.assertEqual(toggle.status_code, 200, toggle.text)
        self.assertFalse(toggle.json()["circle"]["is_sharing_enabled"])

        default_delete = self.client.delete(
            f"/circles/{family['id']}", headers=self.headers(4101)
        )
        self.assertEqual(default_delete.status_code, 400, default_delete.text)

        removed = self.client.delete(
            f"/circles/{circle['id']}", headers=self.headers(4101)
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertNotIn(
            circle["id"], [item["id"] for item in removed.json()["circles"]]
        )

    def test_invite_visibility_requires_acceptance_and_is_mutual(self):
        self.make_user(4201, "Ali", lat=41.3111, lng=69.2401)
        self.make_user(4202, "Bob", username="bob", lat=41.3200, lng=69.2500)

        family = self.circle_of(4201, "family")
        self.assertNotIn(4202, self.circle_visible_ids(4201, family["id"]))

        invited = self.invite(4201, family["id"], username="@bob")
        self.assertEqual(invited.status_code, 200, invited.text)
        self.assertEqual(invited.json()["member_status"], "pending")
        self.assertEqual(invited.json()["invite_status"], "created")

        # Tasdiqlanmaguncha a'zo ko'rinmaydi.
        self.assertNotIn(4202, self.circle_visible_ids(4201, family["id"]))
        bob_state = self.circles(4202)
        self.assertEqual(len(bob_state["pending_invites"]), 1)
        self.assertEqual(bob_state["pending_invites"][0]["circle"]["id"], family["id"])

        accepted = self.client.post(
            f"/circles/{family['id']}/respond",
            json={"action": "accept"},
            headers=self.headers(4202),
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["member_status"], "accepted")

        self.assertIn(4202, self.circle_visible_ids(4201, family["id"]))
        # Ikki tomonlama a'zolik: Bob'ning «Oila»sida ham Ali bor.
        bob_family = self.circle_of(4202, "family")
        self.assertIn(4201, self.circle_visible_ids(4202, bob_family["id"]))

        # Taklif qayta ko'rib chiqilmaydi.
        second = self.client.post(
            f"/circles/{family['id']}/respond",
            json={"action": "accept"},
            headers=self.headers(4202),
        )
        self.assertEqual(second.status_code, 404, second.text)

    def test_declined_invitation_never_grants_visibility(self):
        self.make_user(4251, "Ali", lat=41.3111, lng=69.2401)
        self.make_user(4252, "Bob", lat=41.3200, lng=69.2500)

        family = self.circle_of(4251, "family")
        self.assertEqual(
            self.invite(4251, family["id"], target_tg_id=4252).status_code, 200
        )
        declined = self.client.post(
            f"/circles/{family['id']}/respond",
            json={"action": "decline"},
            headers=self.headers(4252),
        )
        self.assertEqual(declined.status_code, 200, declined.text)
        self.assertEqual(declined.json()["member_status"], "declined")
        self.assertNotIn(4252, self.circle_visible_ids(4251, family["id"]))
        self.assertEqual(self.circles(4252)["pending_invites"], [])

    def test_public_mode_is_opt_in(self):
        self.make_user(4301, "Ali", lat=41.3111, lng=69.2401)
        self.make_user(4302, "Bob", lat=41.3200, lng=69.2500)

        ali_public = self.circle_of(4301, "public")
        # Sukut bo'yicha hech kim ko'rinmaydi.
        self.assertNotIn(4302, self.circle_visible_ids(4301, ali_public["id"]))

        bob_public = self.circle_of(4302, "public")
        enabled = self.client.patch(
            f"/circles/{bob_public['id']}",
            json={"is_sharing_enabled": True},
            headers=self.headers(4302),
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertIn(4302, self.circle_visible_ids(4301, ali_public["id"]))

        # Ommaviy rejim boshqa doiralar filtriga ta'sir qilmaydi.
        self.assertNotIn(4302, self.circle_visible_ids(4301, self.circle_of(4301, "family")["id"]))

        disabled = self.client.patch(
            f"/circles/{bob_public['id']}",
            json={"is_sharing_enabled": False},
            headers=self.headers(4302),
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertNotIn(4302, self.circle_visible_ids(4301, ali_public["id"]))

    def test_friends_circle_sharing_off_hides_location(self):
        self.make_user(4401, "Ali", lat=41.3111, lng=69.2401)
        self.make_user(4402, "Bob", lat=41.3200, lng=69.2500)
        self.befriend(4401, 4402)

        friends = self.circle_of(4401, "friends")
        self.assertIn(4402, self.circle_visible_ids(4401, friends["id"]))

        bob_friends = self.circle_of(4402, "friends")
        off = self.client.patch(
            f"/circles/{bob_friends['id']}",
            json={"is_sharing_enabled": False},
            headers=self.headers(4402),
        )
        self.assertEqual(off.status_code, 200, off.text)

        # Xaritada ham, do'stlar ro'yxatida ham yashiriladi.
        self.assertNotIn(4402, self.circle_visible_ids(4401, friends["id"]))
        response = self.client.get("/get_friends", headers=self.headers(4401))
        self.assertEqual(response.status_code, 200, response.text)
        bob = {item["telegram_id"]: item for item in response.json()["friends"]}[4402]
        self.assertIsNone(bob["lat"])
        self.assertIsNone(bob["lng"])

    def test_update_location_is_ignored_when_circle_sharing_off(self):
        self.make_user(4501, "Ali")
        family = self.circle_of(4501, "family")

        self.assertEqual(
            self.client.patch(
                f"/circles/{family['id']}",
                json={"is_sharing_enabled": False},
                headers=self.headers(4501),
            ).status_code,
            200,
        )

        response = self.client.post(
            "/update_location",
            json={"lat": 41.31, "lng": 69.24, "circle_id": family["id"]},
            headers=self.headers(4501),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "ignored")
        self.assertEqual(response.json()["reason"], "circle_sharing_off")

        self.session.expire_all()
        self.assertIsNone(get_user_by_telegram_id(self.session, 4501).lat)

        # Boshqa doirada ulashish yoniq bo'lsa yangilanish ishlaydi.
        ok = self.client.post(
            "/update_location",
            json={"lat": 41.31, "lng": 69.24, "circle_id": self.circle_of(4501, "friends")["id"]},
            headers=self.headers(4501),
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["status"], "ok")

    def test_circles_are_private_to_their_owner(self):
        self.make_user(4601, "Ali")
        self.make_user(4602, "Bob")
        family = self.circle_of(4601, "family")

        for method, path, body in (
            ("get", f"/circles/{family['id']}", None),
            ("patch", f"/circles/{family['id']}", {"name": "Hack"}),
            ("delete", f"/circles/{family['id']}", None),
            ("post", f"/circles/{family['id']}/invite", {"target_tg_id": 4601}),
        ):
            response = getattr(self.client, method)(
                path, headers=self.headers(4602), **({"json": body} if body else {})
            )
            self.assertIn(response.status_code, (403, 404), f"{method} {path}")

        filtered = self.client.get(
            f"/get_users?circle_id={family['id']}", headers=self.headers(4602)
        )
        self.assertEqual(filtered.status_code, 404, filtered.text)

        # O'zini taklif qilib bo'lmaydi, noma'lum odam topilmaydi.
        self.assertEqual(
            self.invite(4601, family["id"], target_tg_id=4601).status_code, 400
        )
        self.assertEqual(
            self.invite(4601, family["id"], username="yoq_bunday").status_code, 404
        )

    def test_remove_member_hides_them_again(self):
        self.make_user(4701, "Ali", lat=41.3111, lng=69.2401)
        self.make_user(4702, "Bob", lat=41.3200, lng=69.2500)
        family = self.circle_of(4701, "family")

        self.assertEqual(
            self.invite(4701, family["id"], target_tg_id=4702).status_code, 200
        )
        self.assertEqual(
            self.client.post(
                f"/circles/{family['id']}/respond",
                json={"action": "accept"},
                headers=self.headers(4702),
            ).status_code,
            200,
        )
        self.assertIn(4702, self.circle_visible_ids(4701, family["id"]))

        removed = self.client.delete(
            f"/circles/{family['id']}/members/4702", headers=self.headers(4701)
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertNotIn(4702, self.circle_visible_ids(4701, family["id"]))



class MeetingBridgeV3Tests(GeniMapTestBase):
    """Use Telegram HMAC fixtures and real SQLite/native inbox, not a real bot."""
    launch = "gm2_" + "m" * 24
    pair_launch = "gml_" + "p" * 24

    def post_bridge(self, telegram_id, action="view", token=None, version=None):
        token = token if token is not None else self.launch
        body = {"init_data": build_init_data(telegram_id, start_param=token),
                "action": action, "token": token}
        if version is not None:
            body["version"] = version
        return self.client.post("/meet_bridge", json=body)

    def test_pair_and_opaque_view_with_trusted_identity(self):
        self.make_user(991, "A")
        base = {"title": "Kutubxona", "lat": 41.3, "lng": 69.2, "when": 1796900400000,
                "version": 9, "self_arrived": False, "partner_arrived": True,
                "can_arrive": True, "can_friend": False, "confirmed": True}
        with patch.object(main, "call_genimeet", side_effect=[{"code": "00420073"}, base, dict(base, self_arrived=True)]) as proxy:
            paired = self.post_bridge(991, "pair", self.pair_launch)
            self.assertEqual(paired.status_code, 200, paired.text)
            self.assertEqual(paired.json(), {"code": "00420073"})
            self.assertEqual(paired.headers["Cache-Control"], "no-store")
            self.assertEqual(proxy.call_args.args, ("pair", 991, self.pair_launch[4:]))
            view = self.post_bridge(991)
            self.assertEqual(view.status_code, 200, view.text)
            self.assertEqual(view.json()["lat"], 41.3)
            self.assertEqual(proxy.call_args.args, ("view", 991, self.launch[4:]))
            self.assertEqual(self.post_bridge(991, "arrive").status_code, 422)
            arrived = self.post_bridge(991, "arrive", version=9)
            self.assertEqual(arrived.status_code, 200, arrived.text)
            self.assertEqual(proxy.call_args.args, ("arrive", 991, self.launch[4:], 9))
            self.assertTrue(arrived.json()["self_arrived"])

    def test_forged_or_mismatched_launch_never_contacts_meet(self):
        self.make_user(991, "A")
        with patch.object(main, "call_genimeet") as proxy:
            for signed, expected in [
                (build_init_data(991, start_param=self.pair_launch), 403),
                (build_init_data(991, start_param=self.launch).replace("991", "992"), 401),
                (build_init_data(994, start_param=self.launch), 409),
            ]:
                rejected = self.client.post("/meet_bridge", json={
                    "init_data": signed, "action": "view", "token": self.launch})
                self.assertEqual(rejected.status_code, expected, rejected.text)
            signed = build_init_data(991, start_param=self.launch)
            bad_body = self.client.post("/meet_bridge", json={"init_data": [signed], "action": "pair"})
            self.assertEqual(bad_body.status_code, 422)
            self.assertNotIn("auth_date", bad_body.text)
            proxy.assert_not_called()

    def test_friend_is_pending_until_native_recipient_approval(self):
        self.make_user(991, "A")
        self.make_user(992, "B")
        with patch.object(main, "call_genimeet", side_effect=lambda action, sender, token: {
            "telegram_id": 992 if sender == 991 else 991
        }) as proxy:
            sent = self.post_bridge(991, "friend")
            self.assertEqual(sent.status_code, 200, sent.text)
            self.assertEqual(sent.json(), {"status": "pending"})
            self.assertEqual(proxy.call_args.args, ("friend_target", 991, self.launch[4:]))
            self.assertEqual(self.post_bridge(991, "friend").json()["status"], "pending")
            self.assertEqual(self.post_bridge(992, "friend").json()["status"], "incoming")
            inbox = self.client.get("/get_requests", headers=self.headers(992))
            self.assertEqual([p["telegram_id"] for p in inbox.json()["requests"]], [991])
            self.assertFalse(are_friends(self.session, 991, 992))
            accepted = self.client.post("/accept_friend", headers=self.headers(992),
                                        json={"sender_tg_id": 991})
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(self.post_bridge(991, "friend").json()["status"], "accepted")
            self.assertTrue(are_friends(self.session, 991, 992))

    def test_hidden_relationship_cannot_receive_integration_request(self):
        self.make_user(991, "A")
        self.make_user(992, "B")
        self.assertEqual(self.set_exception(992, 991, EXCEPTION_NEVER_SHARE).status_code, 200)
        with patch.object(main, "call_genimeet", return_value={"telegram_id": 992}):
            self.assertEqual(self.post_bridge(991, "friend").status_code, 403)
        self.assertIsNone(database.get_friendship(self.session, 991, 992))

    def test_expired_pin_does_not_leak_coords(self):
        self.make_user(991, "A")
        payload = {"title": "Kutubxona", "lat": 41.3, "lng": 69.2, "when": 1796900400000,
                   "version": 9, "self_arrived": True, "partner_arrived": True,
                   "can_arrive": False, "can_friend": True, "confirmed": True,
                   "map_available": False}
        with patch.object(main, "call_genimeet", return_value=payload):
            result = self.post_bridge(991)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIsNone(result.json()["lat"])
        self.assertIsNone(result.json()["lng"])
        self.assertTrue(result.json()["can_friend"])


class MeetingBridgeTransportTests(unittest.TestCase):
    def test_only_fixed_https_origin_and_loopback_http(self):
        from meet_bridge import bridge_origin
        self.assertEqual(bridge_origin("https://meet.test:443/"), ("https", "meet.test", 443))
        self.assertEqual(bridge_origin("http://127.0.0.1:8001"), ("http", "127.0.0.1", 8001))
        for invalid in ("http://meet.test", "https://meet.test/api", "https://meet.test?k=v",
                        "https://u:p@meet.test", "https://meet.test/#", "https://meet.test:boo"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                bridge_origin(invalid)

    def test_transport_does_not_follow_redirect(self):
        from fastapi import HTTPException
        from meet_bridge import call_genimeet
        env = {"GENIMEET_BRIDGE_SECRET": "s" * 32, "GENIMEET_BRIDGE_URL": "https://meet.test"}
        with patch.dict(os.environ, env), patch("meet_bridge.http.client.HTTPSConnection") as connect:
            conn = connect.return_value
            conn.getresponse.return_value.status = 302
            with self.assertRaises(HTTPException) as error:
                call_genimeet("arrive", 991, "m" * 24, 7)
            self.assertEqual(error.exception.status_code, 503)
            connect.assert_called_once_with("meet.test", None, timeout=4)
            conn.request.assert_called_once()
            self.assertEqual(conn.request.call_args.args, ("POST", "/api/bridge/genimap"))
            self.assertEqual(json.loads(conn.request.call_args.kwargs["body"]),
                             {"action": "arrive", "telegram_id": 991, "token": "m" * 24, "version": 7})
            conn.close.assert_called_once()

if __name__ == "__main__":
    unittest.main(verbosity=2)
