import asyncio
import gzip
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import AnswerCallbackQuery, AnswerPreCheckoutQuery, DeleteWebhook, EditMessageText, GetMe, GetUpdates, SendMessage
from aiogram.types import CallbackQuery, Chat, Document, Message, PreCheckoutQuery, SuccessfulPayment, Update, User
from sqlalchemy.ext.asyncio import create_async_engine

import bot as app
from config import settings
from database import crud
from database.base import Base, session_maker
from database.sqlite_storage import CorruptSQLiteFile, open_sqlite
from handlers import db_recovery


ADMIN = User(id=111, is_bot=False, first_name="Admin")
BUYER = User(id=6501, is_bot=False, first_name="Buyer")
DOCUMENT = Document(file_id="test_backup", file_unique_id="backup", file_name="backup.db.gz")
PAYMENT = SuccessfulPayment(
    currency="XTR", total_amount=49, invoice_payload="s10",
    telegram_payment_charge_id="charge-recovery-test", provider_payment_charge_id="",
)


def message(user, **kwargs):
    chat = kwargs.pop("chat", Chat(id=user.id, type="private"))
    return Message(message_id=1, date=datetime.now(timezone.utc), chat=chat, from_user=user, **kwargs)


class RecoverySession(AiohttpSession):
    def __init__(self, live):
        super().__init__()
        self.live = live
        self.buttons = None
        self.batches = 0
        self.answers = []
        self.text = []

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="NameHunter", username="namehunter_test_bot")
        if isinstance(method, DeleteWebhook):
            return True
        if isinstance(method, SendMessage):
            self.text.append(method.text)
            return message(ADMIN, text=method.text).as_(bot)
        if isinstance(method, EditMessageText):
            self.text.append(method.text)
            if method.reply_markup:
                self.buttons = method.reply_markup.inline_keyboard
            return message(ADMIN, text=method.text).as_(bot)
        if isinstance(method, (AnswerCallbackQuery, AnswerPreCheckoutQuery)):
            self.answers.append(method)
            return True
        if isinstance(method, GetUpdates):
            self.batches += 1
            if self.batches == 1:
                return [
                    Update(update_id=1, message=message(BUYER, document=DOCUMENT)),
                    Update(update_id=2, message=message(
                        ADMIN, chat=Chat(id=-123, type="group"), document=DOCUMENT,
                    )),
                    Update(update_id=3, pre_checkout_query=PreCheckoutQuery(
                        id="pending", from_user=BUYER, currency="XTR", total_amount=49, invoice_payload="s10",
                    )),
                    Update(update_id=4, message=message(BUYER, successful_payment=PAYMENT)),
                    Update(update_id=5, message=message(
                        ADMIN, text="/admin", entities=[{"type": "bot_command", "offset": 0, "length": 6}],
                    )),
                    Update(update_id=6, message=message(ADMIN, document=DOCUMENT)),
                ]
            if self.batches == 2:
                assert self.live.read_bytes() == b"corrupt"
                confirmation = self.buttons[0][0].callback_data
                return [
                    Update(update_id=7, callback_query=CallbackQuery(
                        id="foreign", from_user=BUYER, chat_instance="ch",
                        message=message(BUYER), data=confirmation,
                    )),
                    Update(update_id=8, callback_query=CallbackQuery(
                        id="stale", from_user=ADMIN, chat_instance="ch",
                        message=message(ADMIN), data="db-recover:yes:old_button",
                    )),
                    Update(update_id=9, callback_query=CallbackQuery(
                        id="approved", from_user=ADMIN, chat_instance="ch",
                        message=message(ADMIN), data=confirmation,
                    )),
                ]
            await asyncio.Future()
        else:
            raise AssertionError(type(method))


def test_telegram_recovery_and_payment_replay(tmp_path, monkeypatch):
    live = tmp_path / "bot.db"
    candidate = tmp_path / "backup.db"
    live.write_bytes(b"corrupt")
    (tmp_path / "bot.db-wal").write_bytes(b"corrupt journal")
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{live}")
    requests = []

    async def download(self, document, destination, **kwargs):
        requests.append(document.file_id)
        Path(destination).write_bytes(gzip.compress(candidate.read_bytes()))

    monkeypatch.setattr(Bot, "download", download)

    async def flow():
        candidate_engine = create_async_engine(f"sqlite+aiosqlite:///{candidate}")
        try:
            async with candidate_engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
        finally:
            await candidate_engine.dispose()

        transport = RecoverySession(live)
        async with Bot(settings.BOT_TOKEN, session=transport) as repair_bot:
            assert await asyncio.wait_for(db_recovery.run_recovery(repair_bot), timeout=10)
            assert requests == [DOCUMENT.file_id]
            assert any("Восстановление базы" in text for text in transport.text)
            assert any("База восстановлена" in text for text in transport.text)
            assert [answer.callback_query_id for answer in transport.answers if isinstance(answer, AnswerCallbackQuery)] == [
                "stale", "approved",
            ]
            assert any(isinstance(answer, AnswerPreCheckoutQuery) and not answer.ok for answer in transport.answers)
            assert not list(tmp_path.glob("import_tmp_*"))
            saved = next(tmp_path.glob("damaged_*_bot.db"))
            assert saved.read_bytes() == b"corrupt"
            assert saved.with_name(saved.name + "-wal").read_bytes() == b"corrupt journal"
            with closing(open_sqlite(live, mode="ro")) as connection:
                assert connection.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",)

            assert len(list(tmp_path.glob("recovery_payment_*.json"))) == 1
            await db_recovery.replay_payments(repair_bot)
            db_recovery._save_payment(message(BUYER, successful_payment=PAYMENT), 4)
            await db_recovery.replay_payments(repair_bot)
            assert not list(tmp_path.glob("recovery_payment_*.json"))
            async with session_maker() as session:
                buyer = await crud.get_user(session, BUYER.id)
                assert buyer.paid_searches_left == 10

    asyncio.run(flow())


def test_startup_retries_database_initialization_after_recovery(monkeypatch):
    from unittest.mock import AsyncMock

    init = AsyncMock(side_effect=[CorruptSQLiteFile("file is not a database"), None])
    recover = AsyncMock(return_value=True)
    monkeypatch.setattr(app, "init_db", init)
    monkeypatch.setattr(db_recovery, "run_recovery", recover)

    assert asyncio.run(app.init_with_recovery())
    assert init.await_count == 2
    recover.assert_awaited_once()
