"""Тесты CRUD-слоя: пользователи, промокоды, ловушки, голоса, платежи, рефералы."""

import asyncio
from datetime import timedelta

from sqlalchemy import select

from config import DEFAULT_SETTINGS
from database import crud
from database.base import session_maker
from database.models import utcnow


class TgUser:
    def __init__(self, uid, username=None, first_name="Тест", lang="ru", is_premium=False):
        self.id = uid
        self.username = username
        self.first_name = first_name
        self.language_code = lang
        self.is_premium = is_premium


def run(coro):
    return asyncio.run(coro)


def make_user(uid=1001, **kw):
    async def _make():
        async with session_maker() as s:
            user, created = await crud.get_or_create_user(s, TgUser(uid, **kw))
            return user.tg_id, created
    return run(_make())


# ───────────────────────── users ─────────────────────────

def test_get_or_create_user_twice():
    make_user(2001, username="tester2001")
    async def again():
        async with session_maker() as s:
            user, created = await crud.get_or_create_user(s, TgUser(2001, username="tester2001b"))
            return user.username, created
    username, created = run(again())
    assert created is False
    assert username == "tester2001b"  # username обновился


def test_get_or_create_concurrent_same_user():
    """Два параллельных создания одного пользователя: один создаёт, второй находит существующего."""
    async def flow():
        async def create():
            async with session_maker() as s:
                return await crud.get_or_create_user(s, TgUser(2002, username="race2002"))
        r1, r2 = await asyncio.gather(create(), create())
        return r1[1] + r2[1]
    assert run(flow()) == 1  # ровно одно «создано»


def test_ban_find_user():
    make_user(2003, username="findme")
    async def q():
        async with session_maker() as s:
            return await crud.find_user(s, "@FindMe"), await crud.find_user(s, "2003"), await crud.find_user(s, "nope")
    by_nick, by_id, none = run(q())
    assert by_nick and by_nick.tg_id == 2003
    assert by_id and by_id.tg_id == 2003
    assert none is None


# ───────────────────────── premium ─────────────────────────

def test_premium_days_and_expiry():
    make_user(2004)

    async def flow():
        async with session_maker() as s:
            u = await crud.get_user(s, 2004)
            assert not crud.premium_active(u)
            await crud.add_premium_days(s, u, 3)
            assert crud.premium_active(u)
            base = u.premium_until
            await crud.add_premium_days(s, u, 2)  # срок суммируется
            assert u.premium_until - base == timedelta(days=2)
            # Искусственно устареваем и истекаем
            u.premium_until = utcnow() - timedelta(seconds=1)
            await s.commit()
            expired = await crud.expire_premiums(s)
            assert 2004 in expired
            u2 = await crud.get_user(s, 2004)
            assert not crud.premium_active(u2)
    run(flow())


def test_premium_extension_keeps_future_date_when_flag_is_stale():
    make_user(20041)

    async def flow():
        async with session_maker() as s:
            u = await crud.get_user(s, 20041)
            await crud.add_premium_days(s, u, 1)
            first_until = u.premium_until
            u.is_premium = False  # stale flag from an interrupted background update
            await s.commit()
            assert crud.premium_active(u)
            await crud.add_premium_days(s, u, 1)
            assert u.premium_until - first_until == timedelta(days=1)
            u.is_premium = True
            u.premium_until = utcnow() - timedelta(seconds=1)
            await s.commit()
            assert 20041 in await crud.expire_premiums(s)
            assert await crud.expire_premiums(s) == []

    run(flow())


def test_premium_days_rejects_non_positive_value():
    make_user(20042)

    async def flow():
        async with session_maker() as s:
            u = await crud.get_user(s, 20042)
            try:
                await crud.add_premium_days(s, u, 0)
            except ValueError:
                return
            raise AssertionError("non-positive Premium duration was accepted")

    run(flow())


def test_manual_name_import_filters_and_deduplicates():
    async def flow():
        from services.free_pool import FreeNamePool
        from services.mtproto_pool import MTProtoPool
        from services.username_checker import UsernameChecker

        pool = FreeNamePool(UsernameChecker(MTProtoPool("no_dir", 0, "")))
        added, skipped = await pool.add_manual_names([
            "@Abcde", "abcde", "abcdef", "bad__", "too_long_name", "https://t.me/Zenon",
        ])
        assert added == 3
        assert skipped == 2
        stock = await pool.stock()
        assert stock.get(5, 0) >= 2 and stock.get(6, 0) >= 1

    run(flow())


def test_manual_name_import_can_run_concurrently():
    async def flow():
        from services.free_pool import FreeNamePool
        from services.mtproto_pool import MTProtoPool
        from services.username_checker import UsernameChecker

        pool = FreeNamePool(UsernameChecker(MTProtoPool("no_dir", 0, "")))
        results = await asyncio.gather(
            pool.add_manual_names(["qwert", "asdfg"]),
            pool.add_manual_names(["qwert", "zxcvb"]),
        )
        assert sum(added for added, _ in results) == 3
        assert (await pool.stock()).get(5, 0) >= 3

    run(flow())


def test_premium_daily_left_and_found_today():
    make_user(2005)

    async def flow():
        async with session_maker() as s:
            u = await crud.get_user(s, 2005)
            assert await crud.premium_daily_left(s, u) is None  # не premium
            await crud.add_premium_days(s, u, 1)
            left = await crud.premium_daily_left(s, u)
            assert left == (25, 25)
            await crud.add_search(s, 2005, "abcde", True, True, "free")
            await crud.add_search(s, 2005, "fghij", True, True, "taken")  # не считается
            left = await crud.premium_daily_left(s, u)
            assert left == (24, 25)
    run(flow())


# ───────────────────────── промокоды ─────────────────────────

def test_promocode_lifecycle():
    make_user(2006)
    make_user(2007)

    async def flow():
        async with session_maker() as s:
            promo = await crud.create_promocode(s, "TESTPROMO1", "searches", 5, 1, None)
            assert promo is not None
            dup = await crud.create_promocode(s, "testpromo1", "searches", 5, 1, None)  # регистронезависимо
            assert dup is None
        async with session_maker() as s:
            u1 = await crud.get_user(s, 2006)
            ok, msg = await crud.activate_promocode(s, u1, " testpromo1 ")
            assert ok and "5 поисков" in msg
            assert u1.paid_searches_left == 5
        async with session_maker() as s:
            u1 = await crud.get_user(s, 2006)
            ok, msg = await crud.activate_promocode(s, u1, "TESTPROMO1")
            assert not ok and "уже активировали" in msg
            assert u1.paid_searches_left == 5  # не начислили второй раз
        async with session_maker() as s:
            u2 = await crud.get_user(s, 2007)
            ok, msg = await crud.activate_promocode(s, u2, "TESTPROMO1")
            assert not ok and "Лимит" in msg  # max_activations=1 исчерпан
    run(flow())


def test_promocode_rejects_invalid_values():
    async def flow():
        async with session_maker() as s:
            for args in (("", "searches", 1, 1, None), ("BAD", "unknown", 1, 1, None),
                         ("BAD", "searches", 0, 1, None), ("BAD", "searches", 1, 0, None),
                         ("BAD", "premium_days", 1, 1, 0)):
                try:
                    await crud.create_promocode(s, *args)
                except ValueError:
                    continue
                raise AssertionError(f"invalid promocode accepted: {args}")

    run(flow())


def test_promocode_days_and_expiry():
    make_user(2008)

    async def flow():
        from database.models import utcnow as _now
        async with session_maker() as s:
            # reward_type в БД — «premium_days» (обработчик админки маппит «days» перед созданием)
            await crud.create_promocode(s, "DAYSPROMO", "premium_days", 2, 10, None)
            promo = await crud.create_promocode(s, "OLDPROMO", "searches", 5, 10, None)
            promo.expires_at = _now() - timedelta(seconds=1)  # истёк
            await s.commit()
        async with session_maker() as s:
            u = await crud.get_user(s, 2008)
            ok, msg = await crud.activate_promocode(s, u, "OLDPROMO")
            assert not ok and "Срок действия" in msg
            ok, msg = await crud.activate_promocode(s, u, "DAYSPROMO")
            assert ok and "Premium" in msg and crud.premium_active(u)
            assert u.premium_until - utcnow() > timedelta(days=1, hours=23)
    run(flow())


def test_promocode_delete_cascades_activations():
    make_user(2009)

    async def flow():
        async with session_maker() as s:
            promo = await crud.create_promocode(s, "DELPROMO", "searches", 5, 10, None)
        async with session_maker() as s:
            u = await crud.get_user(s, 2009)
            ok, _ = await crud.activate_promocode(s, u, "DELPROMO")
            assert ok
        async with session_maker() as s:
            deleted = await crud.delete_promocode(s, promo.id)
            assert deleted is not None
            # История активаций удалена вместе с промокодом (без ошибок внешнего ключа)
            from database.models import PromocodeActivation
            from sqlalchemy import select
            left = (await s.scalars(select(PromocodeActivation).where(PromocodeActivation.promocode_id == promo.id))).all()
            assert left == []
    run(flow())


# ───────────────────────── ловушки ─────────────────────────

def test_add_trap_merges_networks():
    make_user(2010)

    async def flow():
        async with session_maker() as s:
            t1 = await crud.add_trap(s, 2010, "SomeNick", "tg,yt")
            assert t1 is not None
            t2 = await crud.add_trap(s, 2010, "somenick", "yt,x")  # тот же ник — сети дополняются
            assert t2.id == t1.id
            t3 = await crud.add_trap(s, 2010, "somenick", "yt")  # ничего нового
            assert t3 is None
            traps = await crud.get_user_traps(s, 2010)
            assert len(traps) == 1
            assert traps[0].networks == "tg,yt,x"
            await crud.delete_trap(s, 2010, t1.id)
            assert await crud.get_user_traps(s, 2010) == []
    run(flow())


def test_add_trap_concurrent_same_nick():
    """Параллельная установка ловушки на один ник: должна получиться одна ловушка."""
    make_user(2011)

    async def flow():
        async def add(nets):
            async with session_maker() as s:
                return await crud.add_trap(s, 2011, "dupnick", nets)
        t1, t2 = await asyncio.gather(add("tg"), add("yt"))
        async with session_maker() as s:
            traps = await crud.get_user_traps(s, 2011)
            assert len(traps) == 1
            assert set(traps[0].networks.split(",")) == {"tg", "yt"}
    run(flow())


# ───────────────────────── битва ─────────────────────────

def test_battle_vote_once_per_pair():
    make_user(2012)

    async def flow():
        async with session_maker() as s:
            assert await crud.add_battle_vote(s, 2012, "alpha", "beta") is True
            assert await crud.add_battle_vote(s, 2012, "beta", "alpha") is False  # та же пара наоборот
            assert await crud.add_battle_vote(s, 2012, "alpha", "gamma") is True
            w, l = await crud.battle_pair_stats(s, "alpha", "beta")
            assert (w, l) == (1, 0)
            top = await crud.battle_top(s)
            assert top[0][0] == "alpha"
    run(flow())


def test_battle_vote_concurrent():
    make_user(2013)

    async def flow():
        async def vote():
            async with session_maker() as s:
                return await crud.add_battle_vote(s, 2013, "nova", "pixel")
        r = await asyncio.gather(vote(), vote())
        assert sorted(r) == [False, True]
        async with session_maker() as s:
            w, _ = await crud.battle_pair_stats(s, "nova", "pixel")
            assert w == 1
    run(flow())


# ───────────────────────── рефералы ─────────────────────────

def test_referral_credit_and_hold():
    make_user(3001)  # реферер
    make_user(3002)  # друг

    async def flow():
        async with session_maker() as s:
            friend = await crud.get_user(s, 3002)
            friend.referrer_id = 3001
            friend.is_captcha_passed = True
            await s.commit()
            assert not crud.referral_ready(friend)  # поисков ещё нет
            friend.total_searches_done = 1
            await s.commit()
            assert crud.referral_ready(friend)
            credited = await crud.credit_referral(s, friend)
            assert credited and credited[0].tg_id == 3001 and credited[1] is None
            # Повторно засчитать нельзя
            assert await crud.credit_referral(s, friend) is None
        async with session_maker() as s:
            ref = await crud.get_user(s, 3001)
            assert ref.referrals_count == 1
    run(flow())


def test_referral_hold_burst_and_trust():
    """REF_BURST_COUNT засчитанных друзей за окно: следующий задерживается; trust=-1 отклоняет молча."""
    for uid in (3100, 3101, 3102, 3103, 3104, 3105, 3106):
        make_user(uid)

    from config import REF_BURST_COUNT

    async def attach(uid):
        async with session_maker() as s:
            u = await crud.get_user(s, uid)
            u.referrer_id = 3100
            u.is_captcha_passed = True
            u.total_searches_done = 1
            await s.commit()
            return await crud.hold_referral_if_burst(s, u)

    async def seed_counted():
        async with session_maker() as s:
            for uid in (3104, 3105, 3106)[: REF_BURST_COUNT]:
                f = await crud.get_user(s, uid)
                f.referrer_id = 3100
                f.is_ref_counted = True
                f.ref_counted_at = utcnow()
                await s.commit()

    async def set_trust(trust):
        async with session_maker() as s:
            await crud.set_ref_trust(s, 3100, trust)

    run(seed_counted())
    assert run(attach(3101)) == 1  # всплеск — друг задержан
    # Админ доверяет пригласившему — задержки больше нет
    run(set_trust(1))
    assert run(attach(3102)) == 0
    # Накрутчик — друг отклонён молча (referrer снят)
    run(set_trust(-1))
    assert run(attach(3103)) == -1

    async def check():
        async with session_maker() as s:
            u = await crud.get_user(s, 3103)
            return u.referrer_id

    assert run(check()) is None


# ───────────────────────── платежи ─────────────────────────

def test_payment_dedup():
    make_user(4001)

    async def flow():
        async with session_maker() as s:
            assert await crud.stage_payment(s, 4001, "p30", 299, "charge-1") is True
            assert await crud.stage_payment(s, 4001, "p30", 299, "charge-1") is False
        # stage + grant в одной сессии, как в process_payment: grant коммитит платёж вместе с начислением
        async with session_maker() as s:
            u = await crud.get_user(s, 4001)
            assert await crud.stage_payment(s, u.tg_id, "p30", 299, "charge-1") is True
            from services.payment_service import _grant as grant
            text = await grant(s, u, "p30", "299 ⭐️", "charge-1")
            assert "Premium" in text and crud.premium_active(u)
        async with session_maker() as s:
            assert await crud.add_payment(s, 4001, "p30", 299, "charge-1") is False
    run(flow())


def test_crypto_invoice_lifecycle():
    make_user(4002)

    async def flow():
        async with session_maker() as s:
            inv = await crud.add_crypto_invoice(s, "cb", "777", 4002, "p3", "0.65", "https://t.me/", 3600)
            again = await crud.find_open_crypto_invoice(s, 4002, "cb", "p3", "0.65")
            assert again and again.id == inv.id
        # Полный цикл через complete_crypto_invoice: claim + начисление одним commit
        async with session_maker() as s:
            inv = await crud.get_crypto_invoice(s, inv.id)
            from services.payment_service import complete_crypto_invoice
            receipt = await complete_crypto_invoice(s, inv)
            assert receipt and "Premium" in receipt
            assert await crud.claim_paid_crypto_invoice(s, inv, 65) is False  # уже «paid»
        async with session_maker() as s:
            from database.models import CryptoInvoice, Payment
            row = await s.get(CryptoInvoice, inv.id)
            assert row.status == "paid"
            pay = (await s.scalars(select(Payment).where(Payment.charge_id == "cb:777"))).all()
            assert len(pay) == 1 and pay[0].amount == 65
        async with session_maker() as s:
            n = await crud.expire_stale_crypto_invoices(s)
            assert n == 0  # оплаченный не «истекает»
    run(flow())


# ───────────────────────── bonus и forced ─────────────────────────

def test_sponsor_bonus_once():
    make_user(4003)

    async def flow():
        async with session_maker() as s:
            u = await crud.get_user(s, 4003)
            assert await crud.claim_sponsor_bonus(s, u) == 2
            assert await crud.claim_sponsor_bonus(s, u) == 0
            await s.refresh(u)
            assert u.free_searches_left == 3  # 1 стартовый + 2 бонусных
    run(flow())


def test_pop_forced_result():
    make_user(4004, username="forced_user")

    async def flow():
        from database.models import Setting
        async with session_maker() as s:
            s.add(Setting(key="forced_results", value='{"4004": {"nick": "@Cool_Nick", "always": true}}'))
            await s.commit()
        async with session_maker() as s:
            u = await crud.get_user(s, 4004)
            assert await crud.pop_forced_result(s, u) == "Cool_Nick"
            assert await crud.pop_forced_result(s, u) == "Cool_Nick"  # always — не исчезает
        async with session_maker() as s:
            u = await crud.get_user(s, 4004)
            from database.models import Setting
            row = await s.get(Setting, "forced_results")
            row.value = '{"4004": "one_shot"}'
            await s.commit()
            assert await crud.pop_forced_result(s, u) == "one_shot"
            assert await crud.pop_forced_result(s, u) is None  # одноразовое
    run(flow())


def test_pop_forced_result_one_shot_is_atomic():
    make_user(4005)

    async def flow():
        from database.models import Setting

        async with session_maker() as s:
            row = await s.get(Setting, "forced_results")
            if row:
                row.value = '{"4005": "one_shot_race"}'
            else:
                s.add(Setting(key="forced_results", value='{"4005": "one_shot_race"}'))
            await s.commit()

        async def pop():
            async with session_maker() as s:
                u = await crud.get_user(s, 4005)
                return await crud.pop_forced_result(s, u)

        values = await asyncio.gather(pop(), pop())
        assert sorted(v for v in values if v) == ["one_shot_race"]

    run(flow())


# ───────────────────────── настройки ─────────────────────────

def test_settings():
    async def flow():
        async with session_maker() as s:
            assert await crud.get_setting(s, "battle_enabled") == "1"
            await crud.set_setting(s, "battle_enabled", "0")
            assert await crud.get_setting(s, "battle_enabled") == "0"
            await crud.set_setting(s, "battle_enabled", "1")
            assert await crud.get_setting_int(s, "acc_interval_sec") == 2
            await crud.set_setting(s, "acc_interval_sec", "abc")
            assert await crud.get_setting_int(s, "acc_interval_sec") == int(DEFAULT_SETTINGS["acc_interval_sec"])
    run(flow())


def test_stats_shape():
    async def flow():
        async with session_maker() as s:
            st = await crud.get_stats(s)
            for key in ("total", "premium", "searches", "found", "traps", "stars", "usd_cents", "payments"):
                assert key in st and st[key] >= 0
    run(flow())
