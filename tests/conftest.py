"""Изолированное окружение тестов: временная БД и фиктивные ключи — реальные данные не трогаются.

Переменные окружения задаются ДО импорта config/database (они читают окружение при импорте).
Движок пересоздаётся с NullPool: каждый asyncio.run() делает новый цикл, и переиспользовать
пуловые соединения между циклами нельзя.
"""

import os
import sys
import tempfile

_TMP = tempfile.TemporaryDirectory(prefix="nh_test_")
os.environ.update(
    BOT_TOKEN="123456:TEST_TOKEN_FOR_TESTS",
    ADMIN_IDS="111,222",
    DATA_DIR=_TMP.name,
    DATABASE_URL=f"sqlite+aiosqlite:///{_TMP.name}/test.db",
    API_ID="0",
    API_HASH="",
    SESSIONS_DIR=_TMP.name,
    TGRASS_API_KEY="",
    BANNERS_URL="",
)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import asyncio  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from database import base  # noqa: E402

base.engine = create_async_engine(base.settings.DATABASE_URL, echo=False, poolclass=NullPool)
base.session_maker = async_sessionmaker(base.engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture(scope="session", autouse=True)
def _prepare_db():
    asyncio.run(base.init_db())
    yield
