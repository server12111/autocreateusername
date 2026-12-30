"""Сценарные тесты: начисление покупок, скидки, реферальные награды, воронка соцсетей."""

import asyncio
from datetime import timedelta

from config import PREMIUM_PLANS, REF_TIERS
from database import crud
from database.base import session_maker
from database.models import utcnow


def run(coro):
    return asyncio.run(coro)


def make_user(uid=5001, **kw):
    async def _make():
        async with session_maker() as s:
            user, _ = await crud.get_or_create_user(s, type("T", (), {**{
                "id": uid, "username": kw.get("username"), "first_name": "Тест",
                "language_code": "ru", "is_premium": False}}, {})())
            return user
    return run(_make())


class TgUser:
    def __init__(self, uid, username=None):
        self.id = uid
        self.username = username
        self.first_name = "Тест"
        self.language_code = "ru"
        self.is_premium = False


# ───────────────────────── покупки ─────────────────────────

def test_grant_search_pack():
    async def flow():
        async with session_maker() as s:
            u = await crud.get_user(s, 5001)
            if not u:
                u, _ = await crud.get_or_create_user(s, TgUser(5001))
            assert await crud.stage_payment(s, u.tg_id, "s10", 49, "stars-s10-1") is True
            from services.payment_service import _grant
            text = await _grant(s, u, "s10", "49 ⭐️", "stars-s10-1")
            assert "10 поисков" in text
        async with session_maker() as s:
            u = await crud.get_user(s, 5001)
            assert u.paid_searches_left == 10
    run(flow())


def test_grant_premium_receipt_and_discount_reset():
    async def flow():
        async with session_maker() as s:
            u, _ = await crud.get_or_create_user(s, TgUser(5002))
            u.discount_pct = 20
            u.discount_until = utcnow() + timedelta(hours=10)
            await s.commit()
            assert await crud.stage_payment(s, u.tg_id, "p30", 299, "stars-p30-1") is True
            from services.payment_service import _grant
            text = await _grant(s, u, "p30", "299 ⭐️", "stars-p30-1")
            assert "Premium" in text
            assert u.discount_pct == 0 and u.discount_until is None  # скидка одноразовая
        async with session_maker() as s:
            u = await crud.get_user(s, 5002)
            assert crud.premium_active(u)
            assert u.premium_until - utcnow() > timedelta(days=29)
    run(flow())


def test_user_price_discount_math():
    from services.payment_service import apply_discount, apply_discount_usd, user_price
    from database.models import utcnow as _now

    assert apply_discount(299, 0) == 299
    assert apply_discount(299, 20) == 239  # round(299*0.8)
    assert apply_discount(25, 20) == 20    # min 1
    assert apply_discount_usd("3.69", 0) == "3.69"
    assert apply_discount_usd("3.69", 50) == "1.85"
    assert apply_discount_usd("0.01", 50) == "0.01"  # не ноль

    class FakeUser:
        tg_id = 1
        discount_pct = 20
        discount_until = _now() + timedelta(hours=5)
    stars, usd, pct = user_price("p30", FakeUser())
    assert pct == 20 and stars == apply_discount(299, 20) and usd == apply_discount_usd("3.69", 20)

    class ExpiredUser:
        tg_id = 1
        discount_pct = 20
        discount_until = _now() - timedelta(hours=5)
    assert user_price("p30", ExpiredUser())[2] == 0  # скидка истекла
    assert user_price("s10", FakeUser())[2] == 0      # скидка только на Premium
    assert user_price("nope", None) is None


def test_validate_pre_checkout_amounts():
    from services.payment_service import validate_pre_checkout

    class FakeUser:
        tg_id = 1
        discount_pct = 0
        discount_until = None
    full = PREMIUM_PLANS["p30"][1]
    assert validate_pre_checkout("p30", full, "XTR", FakeUser())
    assert not validate_pre_checkout("p30", full + 1, "XTR", FakeUser())
    assert not validate_pre_checkout("p30", full, "RUB", FakeUser())
    assert not validate_pre_checkout("unknown", full, "XTR", FakeUser())


# ───────────────────────── реферальные награды ─────────────────────────

def test_referral_reward_tiers():
    """Друзья по одному: награда приходит ровно на пороге REF_TIERS."""
    referrer_id = 5100
    async def setup():
        async with session_maker() as s:
            await crud.get_or_create_user(s, TgUser(referrer_id))
    run(setup())

    async def add_friend(n):
        async with session_maker() as s:
            friend, _ = await crud.get_or_create_user(s, TgUser(n))
            friend.referrer_id = referrer_id
            friend.is_captcha_passed = True
            friend.total_searches_done = 1
            await s.commit()
            return await crud.credit_referral(s, friend)

    rewards = []
    for i in range(1, REF_TIERS[-1][0] + 1):
        credited = run(add_friend(5100 + i))
        rewards.append(credited[1] if credited else "skip")
    for need, days in REF_TIERS:
        assert rewards[need - 1] == days, (need, rewards)
    # На непороговых значениях награды нет
    for i, r in enumerate(rewards, 1):
        if i not in {need for need, _ in REF_TIERS}:
            assert r is None or r == "skip", (i, r)


# ───────────────────────── воронка соцсетей ─────────────────────────

def test_free_everywhere_funnel(monkeypatch):
    from services import social_checker

    calls = []

    async def fake_check(code, name, use_cache=True):
        calls.append((code, name))
        if name == "zzzzz":
            return "free" if code == "x" else "taken"  # zzzzz пройдёт X, но занят в YouTube
        return "free"  # abcde свободен везде

    monkeypatch.setattr(social_checker, "check", fake_check)
    out = run(social_checker.free_everywhere(["abcde", "zzzzz"]))
    assert out == ["abcde"]
    # Воронка: zzzzz отсеян на YouTube — TikTok для него не проверяется
    assert ("yt", "zzzzz") in calls and ("tt", "zzzzz") not in calls


def test_free_everywhere_no_codes():
    from services import social_checker
    # codes пуст — воронка не проверяет ничего, возвращает список как есть
    assert run(social_checker.free_everywhere(["abcde"], codes=[])) == ["abcde"]


# ───────────────────────── apply_limits ─────────────────────────

def test_apply_limits_reads_settings():
    from services.free_pool import FreeNamePool
    from services.mtproto_pool import MTProtoPool
    from services.username_checker import UsernameChecker
    import bot as bot_main

    async def flow():
        async with session_maker() as s:
            await crud.set_setting(s, "acc_interval_sec", "3")
            await crud.set_setting(s, "acc_hour_limit", "150")
            await crud.set_setting(s, "pool_target_5", "42")
            await crud.set_setting(s, "pool_target_6", "24")
        checker = UsernameChecker(MTProtoPool("no_dir", 0, ""))
        pool = FreeNamePool(checker)
        checker.pool.interval = 2
        checker.pool.hour_limit = 300
        await bot_main.apply_limits(checker.pool, pool)
        assert checker.pool.interval == 3
        assert checker.pool.hour_limit == 150
        assert pool.SIX_RESERVE == 100
        # Границы: нули и мусор
        await crud.set_setting(s, "acc_interval_sec", "0")
        await crud.set_setting(s, "acc_hour_limit", "0")
        await bot_main.apply_limits(checker.pool, pool)
        assert checker.pool.interval == 1   # max(1, 0)
        assert checker.pool.hour_limit == 10  # max(10, 0)

    run(flow())


def test_cleanup_old_records_keeps_saved():
    async def flow():
        async with session_maker() as s:
            u, _ = await crud.get_or_create_user(s, TgUser(5200))
            old = utcnow() - timedelta(days=40)
            from database.models import SearchHistory
            s.add(SearchHistory(user_id=u.tg_id, username_query="oldfree", is_available_tg=True,
                                is_available_fragment=True, status_detail="free", created_at=old))
            s.add(SearchHistory(user_id=u.tg_id, username_query="oldsaved", is_saved=True, created_at=old))
            await s.commit()
            removed = await crud.cleanup_old_records(s, days=30)
            assert removed["history"] >= 1
            rows = (await s.scalars(
                select(SearchHistory).where(SearchHistory.user_id == u.tg_id))).all()
            names = [r.username_query for r in rows]
            assert "oldsaved" in names        # сохранённые не удаляются
            assert "oldfree" not in names     # старые несохранённые удалены
    from sqlalchemy import select
    run(flow())


def test_findings_pages_include_all_saved_nicknames(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from database.models import SearchHistory
    from handlers import profile

    async def flow():
        async with session_maker() as session:
            user, _ = await crud.get_or_create_user(session, TgUser(5201))
            other, _ = await crud.get_or_create_user(session, TgUser(5202))
            old = utcnow() - timedelta(days=40)
            session.add_all([
                SearchHistory(user_id=user.tg_id, username_query=f"saved_{i:02}", created_at=old, is_saved=True)
                for i in range(22)
            ])
            session.add_all([
                SearchHistory(user_id=user.tg_id, username_query="recent", status_detail="social"),
                SearchHistory(user_id=user.tg_id, username_query="taken", status_detail="taken"),
                SearchHistory(user_id=other.tg_id, username_query="other_saved", is_saved=True),
            ])
            await session.commit()
            await crud.cleanup_old_records(session)

            edit = AsyncMock()
            monkeypatch.setattr(profile, "safe_edit", edit)
            call = SimpleNamespace(data="prof:finds", answer=AsyncMock())

            async def open_page(callback):
                call.data = callback
                await profile.router.propagate_event(update_type="callback_query", event=call, session=session, user=user)
                _, text, markup = edit.await_args.args
                buttons = [[button.callback_data for button in row] for row in markup.inline_keyboard]
                names = [line.split("@", 1)[1].split("</b>", 1)[0] for line in text.splitlines() if "<b>@" in line]
                return text, buttons, names

            first, buttons, first_names = await open_page("prof:finds")
            assert "Страница 1 из 3" in first
            assert buttons == [["prof:finds:2"], ["menu:profile"]]
            second, buttons, second_names = await open_page(buttons[0][0])
            assert "Страница 2 из 3" in second
            assert buttons == [["prof:finds:1", "prof:finds:3"], ["menu:profile"]]
            last, buttons, last_names = await open_page(buttons[0][1])
            assert "Страница 3 из 3" in last
            assert buttons == [["prof:finds:2"], ["menu:profile"]]
            assert [len(first_names), len(second_names), len(last_names)] == [10, 10, 3]
            assert first_names + second_names + last_names == [f"saved_{i:02}" for i in reversed(range(22))] + ["recent"]
            assert (await open_page("prof:finds:99"))[2] == last_names
            assert (await open_page("prof:finds:0"))[2] == first_names

    run(flow())


def test_weekly_recheck_removes_occupied_and_keeps_unknown():
    from database.models import FreeName
    from services.free_pool import FreeNamePool
    from services.username_checker import CheckResult

    async def flow():
        async with session_maker() as session:
            from sqlalchemy import delete
            await session.execute(delete(FreeName))
            session.add_all([
                FreeName(username="free1", length=5),
                FreeName(username="taken1", length=5),
                FreeName(username="unknown1", length=5),
            ])
            await session.commit()

        class Checker:
            async def check(self, username, fresh=False, background=False):
                assert fresh is True and background is True
                status = {"free1": "free", "taken1": "taken", "unknown1": "unknown"}[username]
                return CheckResult(username, status, status == "free", status == "free")

        pool = FreeNamePool(Checker())
        result = await pool.weekly_recheck()
        assert result == {"checked": 3, "kept": 2, "removed": 1}
        async with session_maker() as session:
            names = set((await session.scalars(select(FreeName.username))).all())
            assert names == {"free1", "unknown1"}

    from sqlalchemy import select
    run(flow())


def test_manual_sixes_and_unlimited_fives():
    from sqlalchemy import delete
    from database.models import FreeName
    from services.free_pool import FreeNamePool

    async def flow():
        pool = FreeNamePool(None)
        async with session_maker() as session:
            await session.execute(delete(FreeName))
            await session.commit()
        await pool._store([f"a{i:04d}" for i in range(105)])
        assert await pool._refill_length() == 6
        await pool.add_manual_names(["manual"])
        assert await pool._refill_length() == 5
        await pool._remove(["manual"])
        assert await pool._refill_length() == 6
        await pool._store([f"a{i:05d}" for i in range(99)])
        assert await pool._refill_length() == 5
        for start, end in ((105, 600), (600, 1100), (1100, 1485)):
            await pool._store([f"a{i:04d}" for i in range(start, end)])
        assert await pool._refill_length() == 6
        await pool._store(["a00099"], refill_length=6)
        await pool._store(["a00100"], refill_length=6)
        assert (await pool.stock())[6] == 100
        await pool._store([f"a{i:04d}" for i in range(1485, 1501)], refill_length=5)
        assert await pool._refill_length() == 5
        assert (await pool.stock())[5] == 1500

    run(flow())
