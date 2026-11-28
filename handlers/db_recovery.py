"""Восстановление SQLite в личном чате до запуска основного диспетчера."""

import asyncio
import html
import logging
import os
import tempfile
from pathlib import Path
from secrets import token_urlsafe

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message, PreCheckoutQuery, Update

from config import settings
from database import crud
from database.base import session_maker
from handlers.admin_db import _fmt_stats, _kb, _remove, download_db_import, restore_offline
from handlers.sections import safe_edit
from keyboards import inline
from services.payment_service import process_payment

log = logging.getLogger(__name__)
PAYMENT_FILE_PREFIX = "recovery_payment_"


def _save_payment(message: Message, update_id: int) -> None:
    """Сохраняет подтверждённую оплату до подтверждения обновления Telegram."""
    data_dir = Path(settings.DATA_DIR)
    target = data_dir / f"{PAYMENT_FILE_PREFIX}{update_id:020}.json"
    with tempfile.NamedTemporaryFile(dir=data_dir, prefix="restore_tmp_payment_", delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(message.model_dump_json(exclude_none=True).encode("utf-8"))
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            file.close()
            _remove(str(tmp))
            raise
    try:
        tmp.replace(target)
    finally:
        _remove(str(tmp))


async def replay_payments(bot: Bot) -> None:
    for path in sorted(Path(settings.DATA_DIR).glob(f"{PAYMENT_FILE_PREFIX}*.json")):
        try:
            message = Message.model_validate_json(path.read_bytes(), context={"bot": bot})
            if message.from_user is None or message.successful_payment is None:
                raise ValueError("В сохранённом обновлении нет оплаты")
            async with session_maker() as session:
                user, _ = await crud.get_or_create_user(session, message.from_user)
                receipt = await process_payment(session, user, message.successful_payment)
            path.unlink()
        except Exception:
            log.exception("Не удалось обработать отложенную оплату %s", path.name)
            continue
        try:
            await message.answer(receipt, reply_markup=inline.back_kb("menu:main", "🏠 Главное меню"))
        except Exception:
            log.warning("Не удалось отправить подтверждение отложенной оплаты", exc_info=True)


async def run_recovery(bot: Bot) -> bool:
    """Принимает копию от администратора и возвращает True после восстановления."""
    dispatcher = Dispatcher()
    router = Router(name="db_recovery")
    dispatcher.include_router(router)
    router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user.id.in_(settings.admin_ids))
    router.callback_query.filter(
        F.message.chat.type == ChatType.PRIVATE, F.from_user.id.in_(settings.admin_ids),
    )
    pending: dict[int, tuple[str, str]] = {}
    restored = asyncio.Event()

    @dispatcher.message(F.successful_payment)
    async def defer_payment(message: Message, event_update: Update) -> None:
        while True:
            try:
                await asyncio.to_thread(_save_payment, message, event_update.update_id)
                return
            except OSError:
                log.exception("Не удалось сохранить оплату. Повторю запись до обработки следующих обновлений")
                await asyncio.sleep(5)

    @dispatcher.pre_checkout_query()
    async def pause_checkout(query: PreCheckoutQuery) -> None:
        await query.answer(ok=False, error_message="Оплата временно недоступна. Попробуйте позже.")

    @router.message(Command("admin", "start"))
    async def show_instructions(message: Message) -> None:
        await message.answer(
            "🛠 <b>Восстановление базы</b>\n\n"
            "Не удалось открыть SQLite. Пришлите рабочую копию <code>.db</code> или <code>.db.gz</code> "
            "документом, до 20 МБ. Я проверю её и попрошу подтвердить восстановление."
        )

    @router.message(F.document)
    async def receive_backup(message: Message) -> None:
        wait = await message.answer("⏳ Проверяю копию…")
        try:
            path, stats = await download_db_import(bot, message.document)
        except ValueError as error:
            await wait.edit_text(f"⚠️ Копия не принята. {html.escape(str(error))}")
            return
        except Exception as error:
            log.warning("Не удалось скачать или прочитать копию: %s", type(error).__name__)
            await wait.edit_text("⚠️ Не удалось скачать или прочитать копию. Пришли файл ещё раз.")
            return
        admin_id = message.from_user.id
        if old := pending.get(admin_id):
            _remove(old[1])
        confirmation = token_urlsafe(10)
        pending[admin_id] = confirmation, path
        filename = html.escape(message.document.file_name or "копия SQLite")
        await wait.edit_text(
            f"✅ <b>Копия проверена</b>\n\n"
            f"Файл: <code>{filename}</code>\n{_fmt_stats(stats)}\n\n"
            "После подтверждения бот будет работать с данными из этой копии. "
            "Повреждённый файл и его журналы сохранятся на сервере.",
            reply_markup=_kb(
                ("✅ Восстановить", f"db-recover:yes:{confirmation}"),
                ("❌ Отмена", f"db-recover:no:{confirmation}"),
            ),
        )

    @router.callback_query(F.data.regexp(r"^db-recover:(yes|no):[-\w]+$"))
    async def confirm_backup(call: CallbackQuery) -> None:
        _, action, confirmation = call.data.split(":")
        admin_id = call.from_user.id
        choice = pending.get(admin_id)
        if choice is None or choice[0] != confirmation:
            await call.answer("Эта копия больше не выбрана. Пришлите файл заново.", show_alert=True)
            return
        path = choice[1]
        if action == "no":
            pending.pop(admin_id)
            _remove(path)
            await call.answer("Восстановление отменено")
            await safe_edit(call, "Восстановление отменено. Можно прислать другую копию.")
            return

        try:
            await call.answer("⏳ Восстанавливаю базу…")
        except TelegramAPIError:
            log.info("Telegram не принял ответ на нажатие. Восстановление продолжается.")
        try:
            previous = await asyncio.to_thread(restore_offline, path)
        except Exception as error:
            log.exception("Восстановление копии не удалось")
            await safe_edit(call, f"⚠️ Не удалось восстановить базу. {html.escape(str(error))}")
            return

        log.info("База восстановлена администратором %s. Старые файлы: %s", admin_id, previous)
        try:
            await safe_edit(call, "✅ База восстановлена. Бот запускается в обычном режиме. Затем отправь /start.")
        finally:
            restored.set()

    async def stop_after_restore() -> None:
        await restored.wait()
        await dispatcher.stop_polling()

    await bot.delete_webhook(drop_pending_updates=False)
    stop_task = asyncio.create_task(stop_after_restore())
    try:
        await dispatcher.start_polling(
            bot, allowed_updates=dispatcher.resolve_used_update_types(),
            handle_as_tasks=False, close_bot_session=False,
        )
    finally:
        stop_task.cancel()
        await asyncio.gather(stop_task, return_exceptions=True)
        for _, path in pending.values():
            _remove(path)
    return restored.is_set()
