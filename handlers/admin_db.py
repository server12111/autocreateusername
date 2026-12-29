"""Админка: экспорт и импорт базы данных (SQLite).

Экспорт — целостная копия «на ходу» через backup API SQLite (учитывает журнал WAL, где лежат
последние изменения; простое копирование файла bot.db их бы потеряло), сжатая gzip.
Импорт — файл проверяется (формат, целостность, таблицы бота), админ видит, что в нём,
и подтверждает. Перед заменой текущая база сохраняется в DATA_DIR — последний импорт
можно откатить кнопкой. После замены бот перезапускается (systemd поднимает его сам), чтобы
аккаунты пула, настройки и кэши загрузились из новой базы.
"""

import asyncio
import gzip
import html
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Document, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import settings
from database.sqlite_storage import (
    SIDECARS, CorruptSQLiteFile, check_existing_file, copy_sqlite, open_sqlite,
)
from handlers.sections import safe_edit

log = logging.getLogger(__name__)

router = Router(name="admin_db")
router.message.filter(F.from_user.id.in_(settings.admin_ids))
router.callback_query.filter(F.from_user.id.in_(settings.admin_ids))

REQUIRED_TABLES = {"users", "settings", "payments", "mtproto_accounts", "bot_tokens", "searches_history"}
MAX_UPLOAD = 20 * 1024 * 1024  # больше Bot API скачать не даёт
MAX_UNPACKED = 1024 * 1024 * 1024  # защита от «gzip-бомбы»
KEEP_BACKUPS = 5
RESTART_DELAY = 1.5  # сек: успеть отправить сообщение перед перезапуском

_lock = asyncio.Lock()  # одна операция с базой за раз (два админа одновременно не смешают импорт)


class DbStates(StatesGroup):
    wait_file = State()


# ───────────────────────── файлы и проверки ─────────────────────────


def _db_path() -> str:
    path = settings.sqlite_path
    if path is None:
        raise ValueError("Нужна файловая база SQLite")
    return str(path)


def _data_file(name: str) -> str:
    return os.path.join(settings.DATA_DIR, name)


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def _snapshot(dest: str) -> None:
    """Целостная копия живой базы (включая изменения из журнала WAL)."""
    copy_sqlite(_db_path(), dest)


def _restore(src_path: str) -> None:
    """Атомарно обновляет содержимое открытой БД через транзакцию SQLite."""
    dst = _db_path()
    with closing(open_sqlite(dst, mode="ro")) as conn:
        conn.execute("PRAGMA schema_version").fetchone()
    copy_sqlite(src_path, dst, destination_mode="rw")


def _stats(path: str, full_check: bool = True) -> dict:
    """Проверяет, что файл — целая база этого бота, и считает основные данные. ValueError — нет.
    full_check=False пропускает integrity_check для быстрого отображения живой базы."""
    try:
        with closing(open_sqlite(path, mode="ro")) as con:
            if full_check and con.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok":
                raise ValueError("файл базы повреждён (integrity_check)")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = REQUIRED_TABLES - tables
            if missing:
                raise ValueError("это база не от этого бота — нет таблиц: " + ", ".join(sorted(missing)))

            def count(table: str) -> int:
                return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if table in tables else 0

            return {
                "users": count("users"),
                "payments": count("payments"),
                "accounts": count("mtproto_accounts"),
                "searches": count("searches_history"),
                "traps": count("nickname_traps"),
                "stock": count("free_names"),
            }
    except sqlite3.DatabaseError as e:
        raise ValueError(f"файл не читается как база: {e}") from e


def _gunzip(src: str, dest: str) -> None:
    written = 0
    with gzip.open(src, "rb") as fin, open(dest, "wb") as fout:
        while chunk := fin.read(1024 * 1024):
            written += len(chunk)
            if written > MAX_UNPACKED:
                raise ValueError("распакованный файл слишком большой")
            fout.write(chunk)


def _gzip(src: str, dest: str) -> None:
    with open(src, "rb") as fin, gzip.open(dest, "wb", compresslevel=6) as fout:
        shutil.copyfileobj(fin, fout)


async def download_db_import(bot: Bot, doc: Document) -> tuple[str, dict]:
    """Скачивает и проверяет копию в DATA_DIR. Вызывающая сторона удаляет возвращённый файл."""
    if doc.file_size and doc.file_size > MAX_UPLOAD:
        raise ValueError("Файл больше 20 МБ. Пришлите сжатый .db.gz")

    fd, raw = tempfile.mkstemp(prefix="import_tmp_", dir=settings.DATA_DIR)
    os.close(fd)
    path = raw + ".db"
    try:
        await bot.download(doc, destination=raw)
        with open(raw, "rb") as file:
            compressed = file.read(2) == b"\x1f\x8b"
        if compressed:
            await asyncio.to_thread(_gunzip, raw, path)
        else:
            os.replace(raw, path)
        return path, await asyncio.to_thread(_stats, path)
    except BaseException:
        _remove(path)
        raise
    finally:
        _remove(raw)


def _remove(*paths: str) -> None:
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


def _backups() -> list[str]:
    return sorted(str(path) for path in Path(settings.DATA_DIR).glob("before_import_*.db") if path.is_file())


def _trim_backups() -> None:
    for path in _backups()[:-KEEP_BACKUPS]:
        _remove(path)


def restore_offline(source: str) -> str | None:
    """Восстанавливает базу из проверенной копии при закрытых соединениях с ней."""
    live = Path(_db_path())
    live.parent.mkdir(parents=True, exist_ok=True)
    fd, stage = tempfile.mkstemp(prefix="restore_tmp_", suffix=".db", dir=settings.DATA_DIR)
    os.close(fd)
    unpacked = stage + ".unpacked"
    try:
        with open(source, "rb") as file:
            compressed = file.read(2) == b"\x1f\x8b"
        if compressed:
            _gunzip(source, unpacked)
            source = unpacked
        _stats(source)
        copy_sqlite(source, stage)
        _stats(stage)
        try:
            check_existing_file(live)
        except CorruptSQLiteFile:
            return _replace_corrupt_file(live, stage)
        if not live.exists():
            os.replace(stage, live)
            return None
        backup = _data_file(f"before_import_{_stamp()}.db")
        try:
            _snapshot(backup)
            _stats(backup)
            _restore(stage)
        except Exception:
            _remove(backup)
            raise
        return backup
    finally:
        _remove(stage, unpacked)


def _replace_corrupt_file(live: Path, stage: str) -> str:
    backup = _data_file(f"damaged_{_stamp()}_{live.name}")
    sidecars = [suffix for suffix in SIDECARS if Path(str(live) + suffix).exists()]
    if live.exists():
        shutil.copy2(live, backup)
    for suffix in sidecars:
        shutil.copy2(str(live) + suffix, backup + suffix)

    removed = []
    try:
        for suffix in sidecars:
            os.unlink(str(live) + suffix)
            removed.append(suffix)
        os.replace(stage, live)
    except OSError:
        for suffix in removed:
            shutil.copy2(backup + suffix, str(live) + suffix)
        raise
    return backup if Path(backup).exists() else backup + sidecars[0]


def _fmt_stats(s: dict) -> str:
    return (f"👥 Пользователей: <b>{s['users']}</b> · 💳 Платежей: <b>{s['payments']}</b>\n"
            f"🤖 Аккаунтов пула: <b>{s['accounts']}</b> · 🔍 Поисков: <b>{s['searches']}</b>\n"
            f"🪤 Ловушек: <b>{s['traps']}</b> · 📦 Ников в запасе: <b>{s['stock']}</b>")


def _size(path: str) -> str:
    total = sum(os.path.getsize(p) for p in (path, path + "-wal") if os.path.exists(p))
    return f"{total / 1024 / 1024:.1f} МБ"


def _kb(*rows: tuple[str, str]):
    kb = InlineKeyboardBuilder()
    for text, data in rows:
        kb.button(text=text, callback_data=data)
    kb.adjust(1)
    return kb.as_markup()


# ───────────────────────── экраны ─────────────────────────


async def _screen() -> tuple[str, object]:
    # Экран должен открываться и с повреждённой базой — именно тогда нужны экспорт, импорт и откат
    try:
        current = _fmt_stats(await asyncio.to_thread(_stats, _db_path(), False))
    except Exception as e:
        current = f"⚠️ Не удалось прочитать текущую базу: {html.escape(str(e))}"
    backups = _backups()
    text = (
        "💾 <b>БАЗА ДАННЫХ</b>\n\n"
        f"{current}\n"
        f"📁 Размер: <b>{_size(_db_path())}</b>\n\n"
        "📤 <b>Экспорт</b> — пришлю файл с полной копией базы\n"
        "📥 <b>Импорт</b> — заменить базу присланным файлом (текущая сохранится, импорт можно откатить)"
    )
    rows = [("📤 Экспорт базы", "adm:db:export"), ("📥 Импорт базы", "adm:db:import")]
    if backups:
        rows.append(("↩️ Откатить последний импорт", "adm:db:undo"))
    rows.append(("🔙 В админку", "adm:home"))
    return text, _kb(*rows)


@router.callback_query(F.data == "adm:db")
async def db_menu(call: CallbackQuery, state: FSMContext) -> None:
    if settings.sqlite_path is None:
        await call.answer("Экспорт и импорт работают только с файловой базой SQLite", show_alert=True)
        return
    await state.clear()
    await call.answer()
    await safe_edit(call, *await _screen())


@router.callback_query(F.data == "adm:db:export")
async def db_export(call: CallbackQuery, bot: Bot) -> None:
    if _lock.locked():
        await call.answer("Уже идёт операция с базой — подождите", show_alert=True)
        return
    async with _lock:
        await call.answer("⏳ Готовлю копию базы…")
        tmp = _data_file(f"export_tmp_bot_{_stamp()}.db")
        packed = tmp + ".gz"
        try:
            await asyncio.to_thread(_snapshot, tmp)
            stats = await asyncio.to_thread(_stats, tmp)
            await asyncio.to_thread(_gzip, tmp, packed)
            with open(packed, "rb") as f:
                data = f.read()
            await bot.send_document(
                call.from_user.id,
                BufferedInputFile(data, filename=os.path.basename(packed).removeprefix("export_tmp_")),
                caption=(
                    f"💾 <b>Копия базы</b> · {datetime.now():%d.%m.%Y %H:%M}\n\n{_fmt_stats(stats)}\n\n"
                    "⚠️ В файле сессии аккаунтов пула (полный доступ к ним) и данные пользователей — "
                    "не пересылайте его"
                ),
            )
        except Exception as e:
            log.exception("Экспорт базы не удался")
            await call.message.answer(f"⚠️ Экспорт не удался: {e}")
        finally:
            _remove(tmp, packed)


@router.callback_query(F.data == "adm:db:import")
async def db_import_prompt(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(DbStates.wait_file)
    await call.answer()
    await safe_edit(
        call,
        "📥 <b>ИМПОРТ БАЗЫ</b>\n\n"
        "Пришлите файл базы <b>документом</b>: <code>.db</code> или сжатый <code>.db.gz</code> "
        "(например, из экспорта), до 20 МБ\n\n"
        "Перед заменой я покажу, что в файле, и спрошу подтверждение",
        _kb(("❌ Отмена", "adm:db")),
    )


@router.message(DbStates.wait_file, F.document)
async def db_import_file(message: Message, state: FSMContext, bot: Bot) -> None:
    wait = await message.answer("⏳ Проверяю файл…")
    try:
        path, new = await download_db_import(bot, message.document)
    except ValueError as e:
        await wait.edit_text(f"⚠️ Этот файл нельзя импортировать: {html.escape(str(e))}\n\nПришлите другой файл",
                             reply_markup=_kb(("❌ Отмена", "adm:db")))
        return
    except Exception as e:
        log.exception("Импорт базы: не удалось прочитать файл")
        await wait.edit_text(f"⚠️ Не удалось прочитать файл: {html.escape(str(e))}",
                             reply_markup=_kb(("❌ Отмена", "adm:db")))
        return
    try:
        current = _fmt_stats(await asyncio.to_thread(_stats, _db_path(), False))
    except Exception as e:
        current = f"⚠️ не читается: {html.escape(str(e))}"
    _remove((await state.get_data()).get("import_path"))
    await state.set_state(None)
    await state.update_data(import_path=path)
    await wait.edit_text(
        "📥 <b>ПРОВЕРКА ПРОЙДЕНА</b>\n\n"
        f"<b>В файле:</b>\n{_fmt_stats(new)}\n\n"
        f"<b>Сейчас в боте:</b>\n{current}\n\n"
        "⚠️ Текущая база будет <b>полностью заменена</b> этой. Перед заменой сохраню копию текущей — "
        "импорт можно будет откатить. После замены бот перезапустится (~20 сек)",
        reply_markup=_kb(("✅ Заменить базу", "adm:db:confirm"), ("❌ Отмена", "adm:db:cancel")),
    )


@router.message(DbStates.wait_file)
async def db_import_not_file(message: Message) -> None:
    await message.answer("Пришлите файл базы документом (📎 → Файл)", reply_markup=_kb(("❌ Отмена", "adm:db")))


@router.callback_query(F.data == "adm:db:cancel")
async def db_import_cancel(call: CallbackQuery, state: FSMContext) -> None:
    _remove((await state.get_data()).get("import_path"))
    await state.clear()
    await call.answer("Импорт отменён")
    await safe_edit(call, *await _screen())


async def _replace_and_restart(
    call: CallbackQuery, dispatcher: Dispatcher, source: str, note: str, on_done=None
) -> None:
    """Сохраняет текущую базу, записывает source в живую базу и перезапускает бота.
    on_done вызывается только после успешной замены."""
    backup = _data_file(f"before_import_{_stamp()}.db")
    try:
        await asyncio.to_thread(_snapshot, backup)
        await asyncio.to_thread(_stats, backup)
        await asyncio.to_thread(_restore, source)
    except Exception:
        _remove(backup)  # замена не прошла — база прежняя, эта копия не нужна
        raise
    # База уже заменена: дальше ничего не должно помешать перезапуску, иначе в памяти останутся
    # аккаунты и настройки от старой базы
    try:
        if on_done:
            on_done()
        _trim_backups()
        log.warning("База данных заменена админом %s (%s); копия прежней: %s", call.from_user.id, note, backup)
        try:
            summary = _fmt_stats(await asyncio.to_thread(_stats, _db_path()))
        except Exception as e:
            summary = f"⚠️ Проверка новой базы: {html.escape(str(e))}"
        await call.message.edit_text(
            f"✅ <b>База заменена</b> ({note})\n\n{summary}\n\n"
            f"Копия прежней базы: <code>{os.path.basename(backup)}</code>\n"
            "🔄 Бот перезапускается — через ~20 сек отправьте /admin"
        )
    except Exception:
        log.exception("После замены базы не удалось сообщить админу — перезапускаюсь всё равно")
    finally:
        # Перезапуск: останавливаем polling, main() завершается, systemd (Restart=always) поднимает бота заново
        await asyncio.sleep(RESTART_DELAY)
        await dispatcher.stop_polling()


@router.callback_query(F.data == "adm:db:confirm")
async def db_import_confirm(call: CallbackQuery, state: FSMContext, dispatcher: Dispatcher) -> None:
    path = (await state.get_data()).get("import_path")
    if not path or not os.path.exists(path):
        await state.clear()
        await call.answer("Файл импорта не найден — пришлите его заново", show_alert=True)
        await safe_edit(call, *await _screen())
        return
    if _lock.locked():
        await call.answer("Уже идёт операция с базой — подождите", show_alert=True)
        return
    async with _lock:
        await call.answer("⏳ Заменяю базу…")
        try:
            await asyncio.to_thread(_stats, path)  # файл могли подменить — проверяем ещё раз
            await state.clear()
            await _replace_and_restart(call, dispatcher, path, "импорт")
        except Exception as e:
            log.exception("Импорт базы не удался")
            await call.message.answer(f"⚠️ Импорт не удался, база осталась прежней: {e}")
        finally:
            _remove(path)


@router.callback_query(F.data == "adm:db:undo")
async def db_undo_prompt(call: CallbackQuery) -> None:
    backups = _backups()
    if not backups:
        await call.answer("Копий до импорта нет", show_alert=True)
        return
    last = backups[-1]
    stats = await asyncio.to_thread(_stats, last)
    await call.answer()
    await safe_edit(
        call,
        "↩️ <b>ОТКАТ ИМПОРТА</b>\n\n"
        f"Вернуть базу, какой она была перед последним импортом (<code>{os.path.basename(last)}</code>):\n"
        f"{_fmt_stats(stats)}\n\n⚠️ Всё, что изменилось после импорта, пропадёт. Бот перезапустится",
        _kb(("✅ Откатить", "adm:db:undo:ok"), ("❌ Отмена", "adm:db")),
    )


@router.callback_query(F.data == "adm:db:undo:ok")
async def db_undo(call: CallbackQuery, dispatcher: Dispatcher) -> None:
    backups = _backups()
    if not backups:
        await call.answer("Копий до импорта нет", show_alert=True)
        return
    if _lock.locked():
        await call.answer("Уже идёт операция с базой — подождите", show_alert=True)
        return
    last = backups[-1]
    async with _lock:
        await call.answer("⏳ Откатываю…")
        try:
            await asyncio.to_thread(_stats, last)
            await _replace_and_restart(call, dispatcher, last, "откат импорта", on_done=lambda: _remove(last))
        except Exception as e:
            log.exception("Откат импорта не удался")
            await call.message.answer(f"⚠️ Откат не удался, база осталась прежней: {e}")


def cleanup_tmp() -> None:
    """Переносит старые резервные копии и чистит временные файлы при запуске."""
    data_dir = Path(settings.DATA_DIR)
    backups = data_dir / "backups"
    if not backups.is_symlink():
        for source in backups.glob("before_import_*.db"):
            if not source.is_file() or source.is_symlink():
                continue
            dest = data_dir / source.name
            if dest.exists() or dest.is_symlink():
                dest = data_dir / f"{source.stem}_{_stamp()}.db"
            source.rename(dest)

    cutoff = time.time() - 3600
    temp_folders = ("export_tmp", "import_tmp")
    for name in (*temp_folders, "restore_tmp", "mtproto_upload"):
        for path in data_dir.glob(f"{name}_*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    _remove(str(path))
            except FileNotFoundError:
                continue

    # Ожидание импорта хранится в памяти, старые временные файлы после перезапуска не нужны.
    legacy_patterns = {"export_tmp": "bot_*.db*", "import_tmp": "upload_*"}
    for name, pattern in legacy_patterns.items():
        folder = data_dir / name
        if folder.is_symlink():
            continue
        for path in folder.glob(pattern):
            if path.is_file():
                _remove(str(path))
    for folder in (backups, *(data_dir / name for name in legacy_patterns)):
        try:
            folder.rmdir()
        except OSError:
            pass
