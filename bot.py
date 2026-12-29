import argparse
import asyncio
import contextlib
import logging
import os
import sqlite3
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from config import PREMIUM_PLANS, settings
from database import crud
from database.base import engine, init_db, session_maker
from database.models import msk, utcnow
from database.sqlite_storage import CorruptSQLiteFile
from handlers import (
    admin,
    admin_accounts,
    admin_db,
    admin_botohub,
    admin_style,
    db_recovery,
    nickname_battle,
    profile,
    referrals,
    search,
    shop,
    social,
    start,
)
from keyboards import inline
from middlewares.captcha_mw import CaptchaMiddleware
from middlewares.db_middleware import DbSessionMiddleware
from middlewares.required_sub_mw import RequiredSubscriptionMiddleware
from services.free_pool import FreeNamePool
from services.http import close_session
from services.mtproto_pool import BotResolver, MTProtoPool
from services.nickname_sniper import run_sniper_cycle
from services.payment_service import discount_line, plan_prices, poll_crypto_invoices
from services.tg_retry import RetryAfterMiddleware
from services.ui_style import UiStyleMiddleware
from services.username_checker import UsernameChecker

log = logging.getLogger("usersearch")


async def cleanup_db() -> None:
    async with session_maker() as session:
        removed = await crud.cleanup_old_records(session)
    log.info(
        "Чистка БД: удалено записей истории %d, старых ловушек %d, старых счетов %d",
        removed["history"], removed["traps"], removed["invoices"],
    )


async def apply_limits(pool: MTProtoPool, name_pool: FreeNamePool) -> None:
    """Темп и лимиты аккаунтов, размер запаса ников — из настроек админки (применяются раз в минуту)."""
    async with session_maker() as session:
        pool.interval = max(1, await crud.get_setting_int(session, "acc_interval_sec"))
        pool.hour_limit = max(10, await crud.get_setting_int(session, "acc_hour_limit"))
        name_pool.TARGET = {
            5: max(0, await crud.get_setting_int(session, "pool_target_5")),
            6: max(0, await crud.get_setting_int(session, "pool_target_6")),
        }


async def premium_expiry(bot: Bot) -> None:
    async with session_maker() as session:
        await premium_reminders(bot, session)
        expired = await crud.expire_premiums(session)
        for uid in expired:
            user = await crud.get_user(session, uid)
            prices, pct = plan_prices(user)
            text = (
                "⌛️ Срок вашей Premium-подписки истёк\n\n"
                "Продлите её, чтобы снова искать без задержек и пользоваться Ловушкой"
            )
            traps = len(await crud.get_user_traps(session, uid))
            if traps:
                # Ловушки — функция Premium: пока подписки нет, бот их не проверяет, но и не удаляет
                text += (f"\n\n🪤 <b>Ваши ловушки на паузе: {traps}</b> — уведомлений об освобождении ников "
                         "не будет. Продлите Premium, и они продолжат работать, ставить заново не нужно")
            if pct:
                text += f"\n\n{discount_line(user)}"
            try:
                await bot.send_message(uid, text, reply_markup=inline.renew_kb(prices, pct))
            except Exception:
                pass


async def premium_reminders(bot: Bot, session) -> None:
    """Напоминание о скором окончании Premium + скидка на продление (настройка renew_discount_pct)."""
    pct = min(await crud.get_setting_int(session, "renew_discount_pct"), 90)
    for user in await crud.premium_reminder_due(session):
        await crud.mark_premium_reminded(session, user, pct)
        hours = max(1, round((user.premium_until - utcnow()).total_seconds() / 3600))
        prices, active = plan_prices(user)
        text = f"⏳ <b>Ваш Premium закончится через {hours} ч</b> ({msk(user.premium_until):%d.%m %H:%M} МСК)\n\n"
        if active:
            text += (
                f"🎁 Продлите сейчас со скидкой <b>{active}%</b> — она действует до "
                f"{msk(user.discount_until):%d.%m %H:%M} МСК, даже если Premium уже закончится\n\n"
                "Срок продления добавится к текущему — ничего не сгорит"
            )
        else:
            text += "Продлите заранее — срок добавится к текущему, ничего не сгорит"
        traps = len(await crud.get_user_traps(session, user.tg_id))
        if traps:
            text += f"\n\n🪤 Без Premium ваши ловушки ({traps}) встанут на паузу и перестанут сообщать об освобождении ников"
        try:
            await bot.send_message(user.tg_id, text, reply_markup=inline.renew_kb(prices, active))
        except Exception as e:
            log.info("Напоминание о Premium не доставлено %s: %r", user.tg_id, e)


_INACTIVE_TEXTS = {
    3: (
        "👋 <b>Давно вас не видели</b>\n\n"
        "Загляните в NameHunter — мы приготовили для вас новый поиск и скидку на Premium.\n\n"
        "🎁 Вам уже начислен <b>1 бесплатный поиск</b>.\n"
        "⚡️ Скидка на Premium действует только <b>24 часа</b>."
    ),
    7: (
        "💌 <b>NameHunter скучает</b>\n\n"
        "Прошла целая неделя. Вернитесь и найдите ник, который ещё никто не успел занять.\n\n"
        "🎁 Заберите <b>1 бесплатный поиск</b> и скидку на Premium — предложение сгорит через <b>24 часа</b>."
    ),
    30: (
        "🌟 <b>Возвращайтесь — для вас есть подарок</b>\n\n"
        "Месяц без NameHunter — слишком долго. Мы оставили вам <b>1 бесплатный поиск</b> и скидку на Premium.\n\n"
        "⏳ Условия действуют всего <b>24 часа</b>."
    ),
}


async def inactive_reengagement(bot: Bot) -> None:
    """Возвращает пользователей после 3, 7 и 30 дней без входа."""
    async with session_maker() as session:
        pct = min(await crud.get_setting_int(session, "renew_discount_pct"), 90)
        for user, threshold, stage in await crud.inactive_reengagement_due(session):
            try:
                await bot.send_message(
                    user.tg_id,
                    _INACTIVE_TEXTS[threshold],
                    reply_markup=inline.premium_plans_kb(
                        {key: max(1, round(price * (100 - pct) / 100)) for key, (_, price) in PREMIUM_PLANS.items()}
                        if pct else None,
                        pct,
                    ),
                )
            except Exception as error:
                log.info("Напоминание о возвращении не доставлено %s: %r", user.tg_id, error)
                continue
            await crud.mark_inactive_reengagement(session, user, stage, pct)


async def init_with_recovery() -> bool:
    while True:
        try:
            await init_db()
            return True
        except CorruptSQLiteFile as error:
            if not settings.admin_ids:
                raise RuntimeError("Для восстановления SQLite через Telegram укажите ADMIN_IDS") from error
            log.warning("%s. Восстановление доступно администраторам через /admin.", error)
            await engine.dispose()
            async with Bot(settings.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) as repair_bot:
                repair_bot.session.middleware(RetryAfterMiddleware())
                if not await db_recovery.run_recovery(repair_bot):
                    return False


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)

    if not await init_with_recovery():
        return
    admin_db.cleanup_tmp()

    pool = MTProtoPool(settings.SESSIONS_DIR, settings.API_ID, settings.API_HASH)
    await pool.init_pool()
    resolver = BotResolver(
        os.path.join(settings.DATA_DIR, "bot_mtproto"), settings.API_ID, settings.API_HASH, settings.BOT_TOKEN
    )
    # Подключение большого числа дополнительных токенов может занимать минуты.
    # Оно не должно блокировать запуск основного Bot API и polling.
    resolver_start_task = asyncio.create_task(resolver.start(), name="bot-token-resolver-start")
    checker = UsernameChecker(pool, resolver=resolver)

    bot = Bot(settings.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot.session.middleware(RetryAfterMiddleware())  # FloodWait Bot API: подождать и повторить
    bot.session.middleware(UiStyleMiddleware())
    checker.bot = bot
    await db_recovery.replay_payments(bot)

    dp = Dispatcher(storage=MemoryStorage())
    dp["pool"] = pool
    dp["checker"] = checker
    name_pool = FreeNamePool(checker)
    dp["name_pool"] = name_pool

    async def notify_admins(text: str) -> None:
        for admin_id in settings.admin_ids:
            try:
                await bot.send_message(admin_id, text)
            except Exception:
                log.exception("Не удалось отправить уведомление администратору %s", admin_id)

    name_pool.set_low_stock_notifier(notify_admins)
    await name_pool.check_low_stock()

    db_mw = DbSessionMiddleware()
    captcha_mw = CaptchaMiddleware()
    for observer in (dp.message, dp.callback_query, dp.pre_checkout_query):
        observer.outer_middleware(db_mw)
    dp.message.outer_middleware(captcha_mw)
    dp.callback_query.outer_middleware(captcha_mw)
    # После капчи — обязательная подписка на свои каналы администратора
    required_sub_mw = RequiredSubscriptionMiddleware()
    dp.message.outer_middleware(required_sub_mw)
    dp.callback_query.outer_middleware(required_sub_mw)


    dp.include_routers(
        admin.router,
        admin_accounts.router,
        admin_db.router,
        admin_style.router,
        admin_botohub.router,
        start.router,
        shop.payments_router,
        search.router,
        social.router,
        shop.router,
        profile.router,
        referrals.router,
        nickname_battle.router,
        start.fallback_router,
    )

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(cleanup_db, "cron", hour=0, minute=0)  # 00:00 UTC = 03:00 МСК
    await apply_limits(pool, name_pool)
    await pool.keepalive()
    scheduler.add_job(apply_limits, "interval", seconds=60, args=[pool, name_pool])
    scheduler.add_job(pool.keepalive, "interval", hours=24, max_instances=1, coalesce=True)
    scheduler.add_job(premium_expiry, "interval", minutes=5, args=[bot])
    scheduler.add_job(
        inactive_reengagement, "interval", hours=1, args=[bot], max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        poll_crypto_invoices, "interval", seconds=30, args=[bot], max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        run_sniper_cycle, "interval", seconds=settings.SNIPER_INTERVAL, args=[bot, checker],
        max_instances=1, coalesce=True,
    )
    scheduler.start()
    name_pool.start()

    await bot.set_my_commands([
        BotCommand(command="start", description="🏠 Главное меню"),
    ])
    me = await bot.me()
    log.info("Бот @%s запущен. MTProto-аккаунтов: %d", me.username, pool.size)

    try:
        # Не выбрасываем накопившиеся обновления: среди них может быть successful_payment оплаты Stars,
        # подтверждённой прямо перед перезапуском, — Telegram повторно её не пришлёт
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        scheduler.shutdown(wait=False)
        await name_pool.stop()
        await pool.close()
        if not resolver_start_task.done():
            resolver_start_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await resolver_start_task
        await resolver.close()
        await close_session()
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--restore-db", metavar="BACKUP",
        help="restore a SQLite .db or .db.gz while the bot is stopped",
    )
    args = parser.parse_args()
    if args.restore_db:
        try:
            previous = admin_db.restore_offline(args.restore_db)
        except (OSError, ValueError, sqlite3.DatabaseError) as error:
            parser.exit(1, f"Ошибка восстановления SQLite: {error}\n")
        print(f"SQLite восстановлена: {settings.sqlite_path}")
        if previous:
            print(f"Предыдущие файлы сохранены: {previous}")
        sys.exit(0)
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
