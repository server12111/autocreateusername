"""Тесты инфраструктуры: пул MTProto (без сети), БД-утилиты админки, бэкап/импорт."""

import asyncio
import gzip
import os
import sqlite3
import time

import pytest

from config import DEFAULT_SETTINGS, plan_period, plural
from services.mtproto_pool import _Worker, MTProtoPool


def test_plural_and_plan_period():
    assert plural(1, "день", "дня", "дней") == "день"
    assert plural(2, "день", "дня", "дней") == "дня"
    assert plural(5, "день", "дня", "дней") == "дней"
    assert plural(11, "день", "дня", "дней") == "дней"
    assert plural(12, "день", "дня", "дней") == "дней"
    assert plural(22, "день", "дня", "дней") == "дня"
    assert plan_period(1) == "1 день"
    assert plan_period(3) == "3 дня"
    assert plan_period(10) == "10 дней"
    assert plan_period(30) == "1 месяц"
    assert plan_period(90) == "3 месяца"


def test_worker_hour_reset_and_floods():
    w = _Worker("t", client=None)
    w.hour_count = 5
    w.hour_start = time.time() - 3700
    assert w.used_this_hour() == 0          # окно сброшено
    assert w.hour_start > time.time() - 5
    w.floods.append(time.time() - 90000)    # старый FloodWait
    w.floods.append(time.time())
    assert w.floods_24h() == 1


def test_pool_quota_and_reserved():
    pool = MTProtoPool("no_dir", 0, "")
    pool.interval = 2
    pool.hour_limit = 10
    for name in ("a", "b", "c", "d", "e"):
        w = _Worker(name, client=None)
        pool.workers.append(w)
    # Все готовы, лимит не исчерпан
    assert pool.has_capacity(False)
    assert pool.has_capacity(True)
    # Фоновая квота: 60% от 10 = 6 — никто не исчерпал
    picked = pool._pick(False)
    assert picked is not None
    w, slot = picked
    assert w.hour_count == 1
    # Резервные аккаунты: каждый 5-й готовый (мин. 1 из >=2) — фон их не трогает
    reserved = pool._reserved()
    assert len(reserved) == max(1, len(pool.workers) // pool.RESERVED_EVERY)
    # Исчерпаем фоновую долю у всех, кроме резервных
    for worker in pool.workers:
        if worker in reserved:
            continue
        worker.hour_count = int(pool.hour_limit * pool.BACKGROUND_SHARE) + 1
    assert not pool.has_capacity(True)
    assert pool.has_capacity(False)  # пользователи могут
    # Все исчерпали и пользовательскую квоту
    for worker in pool.workers:
        worker.hour_count = pool.hour_limit + 1
    assert not pool.has_capacity(False)
    picked = pool._pick(False)
    assert picked is None
    # FloodWait: готовых нет
    for worker in pool.workers:
        worker.hour_count = 0
        worker.busy_until = time.time() + 999
    assert not pool.has_capacity(False)
    assert pool.alive == 0


def test_pool_check_username_no_clients():
    pool = MTProtoPool("no_dir", 0, "")
    result = asyncio.run(pool.check_username("abcde"))
    assert result == {"available": False, "status": "no_clients"}


def test_pool_stats_shape():
    pool = MTProtoPool("no_dir", 0, "")
    pool.workers.append(_Worker("acc1", client=None))
    stats = pool.stats()
    assert stats[0]["name"] == "acc1"
    assert "interval" in stats[0] and "hour" in stats[0] and stats[0]["frozen"] is False


def test_bot_resolver_serializes_tokens_and_disconnects_cancelled_clients(monkeypatch):
    from types import SimpleNamespace

    from services import mtproto_pool

    class FakeClient:
        instances = []
        started = asyncio.Event()

        def __init__(self, *args, **kwargs):
            self.disconnected = False
            self.instances.append(self)

        async def start(self, **kwargs):
            self.started.set()
            await asyncio.sleep(0.01)

        async def get_me(self):
            return SimpleNamespace(username="test_bot")

        async def disconnect(self):
            self.disconnected = True

    monkeypatch.setattr(mtproto_pool, "TelegramClient", FakeClient)

    async def flow():
        resolver = mtproto_pool.BotResolver("unused", 1, "hash", "main")
        results = await asyncio.gather(
            resolver.add_token("duplicate", persist=False),
            resolver.add_token("duplicate", persist=False),
        )
        assert sorted(result[0] for result in results) == [False, True]
        assert len(resolver._workers) == 1

        FakeClient.started.clear()
        pending = asyncio.create_task(resolver.add_token("cancelled", persist=False))
        await FakeClient.started.wait()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        assert FakeClient.instances[-1].disconnected is True
        await resolver.close()

    asyncio.run(flow())


# ───────────────────────── admin_db ─────────────────────────

def _make_valid_db(path: str) -> None:
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY, tg_id INTEGER);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE payments (id INTEGER PRIMARY KEY);
        CREATE TABLE mtproto_accounts (name TEXT PRIMARY KEY);
        CREATE TABLE searches_history (id INTEGER PRIMARY KEY);
        CREATE TABLE nickname_traps (id INTEGER PRIMARY KEY);
        CREATE TABLE free_names (username TEXT PRIMARY KEY);
        INSERT INTO users VALUES (1, 42);
        INSERT INTO users VALUES (2, 43);
        """
    )
    con.commit()
    con.close()


def test_admin_db_stats_and_gzip():
    import tempfile
    from handlers.admin_db import _gunzip, _stats

    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "x.db")
        _make_valid_db(db)
        st = _stats(db)
        assert st["users"] == 2
        # Не-SQLite файл
        bad = os.path.join(d, "bad.db")
        with open(bad, "wb") as f:
            f.write(b"MZ garbage not sqlite")
        with pytest.raises(ValueError):
            _stats(bad)
        # База не от этого бота
        alien = os.path.join(d, "alien.db")
        con = sqlite3.connect(alien)
        con.execute("CREATE TABLE other (x INT)")
        con.commit()
        con.close()
        with pytest.raises(ValueError):
            _stats(alien)
        # gzip-файл с базой распаковывается
        gz = db + ".gz"
        with open(db, "rb") as fin, gzip.open(gz, "wb") as fout:
            fout.write(fin.read())
        unpacked = os.path.join(d, "unpacked.db")
        _gunzip(gz, unpacked)
        assert _stats(unpacked)["users"] == 2


def test_gunzip_bomb_guard():
    import tempfile
    from handlers.admin_db import MAX_UNPACKED, _gunzip

    with tempfile.TemporaryDirectory() as d:
        gz = os.path.join(d, "bomb.gz")
        with gzip.open(gz, "wb") as f:
            f.write(b"\0" * (MAX_UNPACKED + 1024))
        dest = os.path.join(d, "out.db")
        with pytest.raises(ValueError):
            _gunzip(gz, dest)
        assert not os.path.exists(dest) or os.path.getsize(dest) <= MAX_UNPACKED


def test_trim_backups(tmp_path, monkeypatch):
    from config import settings
    from handlers.admin_db import KEEP_BACKUPS, _backups, _trim_backups

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    backups = [tmp_path / f"before_import_2026010{i}_000000.db" for i in range(KEEP_BACKUPS + 3)]
    for backup in backups:
        backup.touch()
    _trim_backups()
    assert _backups() == [str(backup) for backup in backups[-KEEP_BACKUPS:]]


def test_cleanup_tmp_stale_and_migrate_backups(tmp_path, monkeypatch):
    from handlers.admin_db import cleanup_tmp
    from config import settings

    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    backup = tmp_path / "backups" / "before_import_20260101_000000.db"
    backup.parent.mkdir()
    backup.write_bytes(b"backup")
    (tmp_path / backup.name).write_bytes(b"existing backup with the same name")
    for folder, filename in (("import_tmp", "upload_old.db"), ("export_tmp", "bot_old.db.gz")):
        legacy = tmp_path / folder / filename
        legacy.parent.mkdir()
        legacy.touch()
    fresh = tmp_path / "export_tmp_fresh.db"
    fresh.touch()
    stale = tmp_path / "import_tmp_stale.db"
    stale.touch()
    two_hours_ago = time.time() - 7200
    os.utime(stale, (two_hours_ago, two_hours_ago))
    cleanup_tmp()
    assert fresh.exists()
    assert not stale.exists()
    assert all(path.is_file() for path in tmp_path.iterdir())
    assert {path.read_bytes() for path in tmp_path.glob("before_import_*.db")} == {
        b"backup", b"existing backup with the same name",
    }


def test_snapshot_and_restore_roundtrip(tmp_path, monkeypatch):
    from contextlib import closing
    from handlers.admin_db import _restore, _snapshot, _stats
    from config import settings

    live = tmp_path / "bot.db"
    snap = tmp_path / "snap.db"
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{live}")
    _make_valid_db(live)
    with closing(sqlite3.connect(live)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO users VALUES (3, 44)")
        writer.commit()
        _snapshot(snap)
        assert _stats(snap)["users"] == 3
        writer.execute("DELETE FROM users")
        writer.commit()
        _restore(snap)
        assert writer.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 3


def test_restore_corrupt_database_offline(tmp_path, monkeypatch):
    from config import settings
    from handlers.admin_db import _restore, _stats, restore_offline

    live = tmp_path / "bot.db"
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{live}")
    snap = tmp_path / "snap.db"
    _make_valid_db(snap)
    live.write_bytes(b"broken")
    journal = tmp_path / "bot.db-wal"
    journal.write_bytes(b"old journal")
    with pytest.raises(sqlite3.DatabaseError):
        _restore(snap)
    with pytest.raises(ValueError):
        restore_offline(live)
    assert live.read_bytes() == b"broken"
    assert journal.read_bytes() == b"old journal"
    packed = tmp_path / "snap.db.gz"
    packed.write_bytes(gzip.compress(snap.read_bytes()))
    previous = restore_offline(packed)
    with open(previous, "rb") as saved:
        assert saved.read() == b"broken"
    with open(previous + "-wal", "rb") as saved:
        assert saved.read() == b"old journal"
    assert not journal.exists()
    assert _stats(live)["users"] == 2
    assert not list(tmp_path.glob("restore_tmp_*"))


def test_bothost_database_path(tmp_path, monkeypatch):
    import config

    project = tmp_path / "app"
    data = project / "data"
    project.mkdir()
    monkeypatch.setattr(config, "PROJECT_DIR", project)
    monkeypatch.setattr(config, "HOST_APP_DIR", project)
    monkeypatch.setattr(config, "HOST_DATA_DIR", data)
    monkeypatch.chdir(tmp_path)
    settings = config.Settings(DATABASE_URL="", DATA_DIR="old", _env_file=None)
    assert settings.sqlite_path == data / "bot.db"
    legacy = config.Settings(DATABASE_URL="sqlite+aiosqlite:///data/bot.db", _env_file=None)
    assert legacy.sqlite_path == settings.sqlite_path
    with pytest.raises(ValueError, match="Файл SQLite должен лежать прямо"):
        config.Settings(DATABASE_URL="sqlite+aiosqlite:///data/nested/bot.db", _env_file=None)


def test_default_settings_integrity():
    # Все настройки из bot.apply_limits и экранов существуют в DEFAULT_SETTINGS
    for key in ("acc_interval_sec", "acc_hour_limit", "pool_target_5", "pool_target_6",
                "premium_daily_limit", "search_cooldown_sec", "sponsor_bonus",
                "renew_discount_pct", "battle_enabled", "captcha_enabled", "support_url",
                "premium_emoji", "premium_emoji_enabled", "button_colors_enabled"):
        assert key in DEFAULT_SETTINGS


def test_search_uses_replacement_wait_message(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText
    from aiogram.types import CallbackQuery, Chat, Message, User

    from handlers.search import _wait_message

    chat = Chat(id=123, type="private")
    now = datetime.now(timezone.utc)
    original = Message(message_id=1, date=now, chat=chat)
    replacement = Message(message_id=2, date=now, chat=chat)
    callback = CallbackQuery(
        id="test", from_user=User(id=123, is_bot=False, first_name="Test"),
        chat_instance="test", message=original,
    )
    error = TelegramBadRequest(EditMessageText(chat_id=123, message_id=1, text="Ищу"), "message to edit not found")
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    monkeypatch.setattr(Message, "edit_text", AsyncMock(side_effect=error))
    monkeypatch.setattr(Message, "answer", AsyncMock(return_value=replacement))

    assert asyncio.run(_wait_message(callback, "Ищу")) is replacement


def test_freepool_stop_without_start():
    """stop() без start() не падает, start/stop дают корректную остановку задачи."""
    from services.free_pool import FreeNamePool
    from services.username_checker import UsernameChecker
    from services.mtproto_pool import MTProtoPool

    checker = UsernameChecker(MTProtoPool("no_dir", 0, ""))
    pool = FreeNamePool(checker)

    async def flow():
        pool.start()
        await asyncio.sleep(0.05)
        await pool.stop()  # задача отменена и дожидается
        assert pool._task is None

    asyncio.run(pool.stop())  # задачи нет — ничего не происходит
    asyncio.run(flow())
