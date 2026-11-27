"""Снайпер (ловушки): уведомления только при активном Premium, включая гонку
«подписка кончилась, пока цикл проверки шёл»."""

import asyncio
from datetime import timedelta

from sqlalchemy import select

from database import crud
from database.base import session_maker
from database.models import NicknameTrap, utcnow
from services import nickname_sniper
from services.mtproto_pool import MTProtoPool
from services.username_checker import UsernameChecker


class TgUser:
    def __init__(self, uid, username=None):
        self.id = uid
        self.username = username
        self.first_name = "Тест"
        self.language_code = "ru"
        self.is_premium = False


def run(coro):
    return asyncio.run(coro)


def make_user(uid, username=None):
    async def _make():
        async with session_maker() as s:
            user, _ = await crud.get_or_create_user(s, TgUser(uid, username))
            return user
    return run(_make())


def _patch_fake_check(monkeypatch, on_check=None, free_networks=("tg",)):
    """Ники освобождаются в заданных сетях. on_check позволяет изменить состояние во время проверки."""

    async def fake_check(checker, net, name):
        if on_check:
            await on_check()
        return net in free_networks

    monkeypatch.setattr(nickname_sniper, "_check", fake_check)


def _patch_notify(monkeypatch):
    sent = []

    async def fake_notify(bot, user_id, net, name):
        sent.append((user_id, net, name))
        return True

    monkeypatch.setattr(nickname_sniper, "_notify", fake_notify)
    return sent


def _traps_by_owner(uid):
    async def _q():
        async with session_maker() as s:
            traps = await s.scalars(select(NicknameTrap).where(NicknameTrap.user_id == uid))
            return {t.target_username: (t.is_active, t.freed, t.last_checked_at) for t in traps}
    return run(_q())


def test_sniper_skips_expired_and_banned(monkeypatch):
    """После окончания подписки и при бане ловушки молчат, у активного Premium — работают."""
    checker = UsernameChecker(MTProtoPool("no_dir", 0, ""))

    # A: Premium активен; B: Premium истёк (is_premium ещё True, срок в прошлом — худший случай);
    # C: Premium есть, но забанен; D: Premium активен, две сети
    for uid in (6001, 6002, 6003, 6004):
        make_user(uid)

    async def setup():
        async with session_maker() as s:
            a = await crud.get_user(s, 6001)
            b = await crud.get_user(s, 6002)
            c = await crud.get_user(s, 6003)
            d = await crud.get_user(s, 6004)
            await crud.add_premium_days(s, a, 1)
            await crud.add_premium_days(s, c, 1)
            await crud.add_premium_days(s, d, 1)
            b.is_premium = True
            b.premium_until = utcnow() - timedelta(hours=1)  # подписка кончилась
            c.is_banned = True
            await s.commit()
            await crud.add_trap(s, 6001, "nick_a", "tg")
            await crud.add_trap(s, 6002, "nick_b", "tg")
            await crud.add_trap(s, 6003, "nick_c", "tg")
            await crud.add_trap(s, 6004, "nick_d", "tg,yt")
    run(setup())

    sent = _patch_notify(monkeypatch)
    _patch_fake_check(monkeypatch)  # ники освободились в Telegram

    run(nickname_sniper.run_sniper_cycle(None, checker))

    assert sorted(sent) == [(6001, "tg", "nick_a"), (6004, "tg", "nick_d")]

    traps_a = _traps_by_owner(6001)
    traps_b = _traps_by_owner(6002)
    traps_c = _traps_by_owner(6003)
    traps_d = _traps_by_owner(6004)

    # A: ник освобождён, ловушка погасла
    assert traps_a["nick_a"][0] is False and "tg" in traps_a["nick_a"][1]
    # B: истёкшая подписка — ловушка не тронута: активна, freed пуст
    assert traps_b["nick_b"][0] is True and traps_b["nick_b"][1] == ""
    # C: бан — то же самое
    assert traps_c["nick_c"][0] is True and traps_c["nick_c"][1] == ""
    # D: освободился только Telegram, YouTube продолжает ловить
    assert traps_d["nick_d"][0] is True and traps_d["nick_d"][1] == "tg"


def test_sniper_premium_expired_mid_cycle(monkeypatch):
    """Гонка: подписка кончилась, ПОКА цикл проверял ники — уведомление не уходит,
    ник остаётся «неловленым» до продления."""
    checker = UsernameChecker(MTProtoPool("no_dir", 0, ""))
    make_user(6101)
    make_user(6102)

    async def setup():
        async with session_maker() as s:
            u1 = await crud.get_user(s, 6101)
            u2 = await crud.get_user(s, 6102)
            await crud.add_premium_days(s, u1, 1)
            await crud.add_premium_days(s, u2, 1)
            await crud.add_trap(s, u1.tg_id, "race_nick", "tg")
            await crud.add_trap(s, u2.tg_id, "ok_nick", "tg")
    run(setup())

    def expire_mid_cycle():
        """Срабатывает посреди цикла (до ответа проверки): у 6101 истекает подписка."""
        async def _expire():
            async with session_maker() as s:
                u = await crud.get_user(s, 6101)
                u.premium_until = utcnow() - timedelta(seconds=1)
                await s.commit()
        return _expire()

    sent = _patch_notify(monkeypatch)
    _patch_fake_check(monkeypatch, on_check=expire_mid_cycle)

    run(nickname_sniper.run_sniper_cycle(None, checker))

    # 6101: подписка кончилась посреди цикла — уведомления нет, ник не помечен освобождённым
    traps_1 = _traps_by_owner(6101)
    assert traps_1["race_nick"][0] is True and traps_1["race_nick"][1] == ""
    # 6102: подписка активна — уведомление пришло, ловушка погасла
    assert (6102, "tg", "ok_nick") in sent
    traps_2 = _traps_by_owner(6102)
    assert traps_2["ok_nick"][0] is False and "tg" in traps_2["ok_nick"][1]
    # Уведомления истёкшему нет
    assert all(uid != 6101 for uid, _, _ in sent)


def test_sniper_resume_after_renewal(monkeypatch):
    """Ник освободился во время паузы: уведомление приходит только после продления подписки."""
    checker = UsernameChecker(MTProtoPool("no_dir", 0, ""))
    make_user(6201)

    async def setup():
        async with session_maker() as s:
            u = await crud.get_user(s, 6201)
            await crud.add_premium_days(s, u, 1)
            u.premium_until = utcnow() - timedelta(hours=1)  # сразу истекаем
            await s.commit()
            await crud.add_trap(s, u.tg_id, "paused_nick", "tg")
    run(setup())

    sent = _patch_notify(monkeypatch)
    _patch_fake_check(monkeypatch)

    # Цикл на истёкшей подписке: тишина
    run(nickname_sniper.run_sniper_cycle(None, checker))
    assert sent == []
    assert _traps_by_owner(6201)["paused_nick"][1] == ""

    # Продление: ловушка возобновляется и сообщает об освободившемся нике
    async def renew():
        async with session_maker() as s:
            u = await crud.get_user(s, 6201)
            await crud.add_premium_days(s, u, 7)
    run(renew())
    run(nickname_sniper.run_sniper_cycle(None, checker))
    assert sent == [(6201, "tg", "paused_nick")]
    assert _traps_by_owner(6201)["paused_nick"][0] is False


def test_sniper_retries_failed_notification(monkeypatch):
    from unittest.mock import AsyncMock

    checker = UsernameChecker(MTProtoPool("no_dir", 0, ""))
    make_user(6301)

    async def setup():
        async with session_maker() as session:
            user = await crud.get_user(session, 6301)
            await crud.add_premium_days(session, user, 1)
            await crud.add_trap(session, user.tg_id, "retry_nick")

    run(setup())
    _patch_fake_check(monkeypatch)
    bot = AsyncMock()
    bot.send_message.side_effect = [OSError("connection dropped"), None]

    run(nickname_sniper.run_sniper_cycle(bot, checker))
    assert _traps_by_owner(6301)["retry_nick"][:2] == (True, "")

    run(nickname_sniper.run_sniper_cycle(bot, checker))
    assert _traps_by_owner(6301)["retry_nick"][:2] == (False, "tg")
    assert bot.send_message.await_count == 2
