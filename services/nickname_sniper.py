import asyncio
import logging
from collections import defaultdict

from aiogram import Bot
from sqlalchemy import select, update

from database import crud
from database.base import session_maker
from database.models import NicknameTrap, User, utcnow
from services import social_checker
from services.username_checker import UsernameChecker

log = logging.getLogger(__name__)

# Где и как занять освободившийся ник (сам ник подставляется в {name})
CLAIM_HINT = {
    "tg": "Займите его на свой аккаунт или канал:\n👉 https://t.me/{name}",
    "yt": "Укажите его как псевдоним канала: YouTube → Настройки канала → Псевдоним\n👉 https://www.youtube.com/handle",
    "x": "Смените имя пользователя: X → Настройки → Аккаунт → Имя пользователя\n👉 https://x.com/settings/screen_name",
    "tt": "Смените имя пользователя в приложении TikTok: Профиль → Изменить профиль → Имя пользователя",
}


def trap_networks(trap) -> list[str]:
    """Сети, в которых ловушка ещё ждёт освобождения ника."""
    freed = set(filter(None, (trap.freed or "").split(",")))
    return [n for n in (trap.networks or "tg").split(",") if n and n not in freed]


async def _check(checker: UsernameChecker, net: str, name: str) -> bool:
    """True — ник точно свободен в сети. Сомнительные ответы (unknown) свободным не считаем."""
    if net == "tg":
        return (await checker.check(name, fresh=True)).is_free
    return await social_checker.check(net, name, use_cache=False) == "free"


async def run_sniper_cycle(bot: Bot, checker: UsernameChecker) -> None:
    """Один проход «Ловушки на ник»: проверяет все активные ловушки Premium-пользователей."""
    async with session_maker() as session:
        rows = (
            await session.execute(
                select(NicknameTrap, User)
                .join(User, User.tg_id == NicknameTrap.user_id)
                .where(NicknameTrap.is_active.is_(True))
            )
        ).all()
        if not rows:
            return

        by_target = defaultdict(list)  # (сеть, ник) -> ID ловушек
        for trap, user in rows:
            if user.is_banned or not crud.premium_active(user):
                continue
            for net in trap_networks(trap):
                by_target[(net, trap.target_username.lower())].append(trap.id)

    targets = list(by_target)
    if not targets:
        return
    free = []
    for i in range(0, len(targets), 10):
        chunk = targets[i : i + 10]
        results = await asyncio.gather(*(_check(checker, net, name) for net, name in chunk), return_exceptions=True)
        free.extend(target for target, ok in zip(chunk, results) if ok is True)

    checked_ids = list({trap_id for ids in by_target.values() for trap_id in ids})
    now = utcnow()
    async with session_maker() as session:
        for start in range(0, len(checked_ids), 500):
            await session.execute(
                update(NicknameTrap)
                .where(NicknameTrap.id.in_(checked_ids[start : start + 500]))
                .values(last_checked_at=now)
            )
        await session.commit()

    for net, name in free:
        for trap_id in by_target[(net, name)]:
            await _notify_trap(bot, trap_id, net)


async def _notify_trap(bot: Bot, trap_id: int, net: str) -> None:
    async with session_maker() as session:
        trap = await session.get(NicknameTrap, trap_id)
        if not trap or not trap.is_active or net not in trap_networks(trap):
            return
        owner = await crud.get_user(session, trap.user_id)
        if not owner or owner.is_banned or not crud.premium_active(owner):
            return
        # Отправка в Telegram может затянуться. Закрываем транзакцию перед сетевым запросом.
        await session.commit()
        if not await _notify(bot, trap.user_id, net, trap.target_username):
            return
        trap = await session.get(NicknameTrap, trap_id, populate_existing=True)
        if not trap or not trap.is_active or net not in trap_networks(trap):
            return
        trap.freed = ",".join(filter(None, [trap.freed, net]))
        if not trap_networks(trap):
            trap.is_active = False
            trap.notified_at = utcnow()
        await session.commit()


async def _notify(bot: Bot, user_id: int, net: str, name: str) -> bool:
    where = social_checker.icon(net) + " " + social_checker.ALL[net].title
    try:
        await bot.send_message(
            user_id,
            "🚨 <b>ВНИМАНИЕ! НИКНЕЙМ ОСВОБОДИЛСЯ!</b> 🚨\n\n"
            f"Юзернейм <b>@{name}</b> прямо сейчас свободен в {where}!\n\n"
            "⚡️ " + CLAIM_HINT[net].format(name=name),
            disable_notification=False,
            disable_web_page_preview=True,
        )
    except Exception as e:
        log.info("Снайпер: не удалось уведомить %s: %s", user_id, e)
        return False
    return True
