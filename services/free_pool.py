"""Ручной запас ников, который перепроверяется только непосредственно перед выдачей."""

import asyncio
import logging
import time
from contextlib import contextmanager

from sqlalchemy import delete, func, select

from database.base import session_maker
from database.models import FreeName, utcnow
from services.username_checker import (
    CheckResult,
    UsernameChecker,
    is_valid_username,
    normalize,
)

log = logging.getLogger(__name__)


class _Activity:
    """Сколько пользовательских поисков идёт сейчас и когда закончился последний."""

    def __init__(self) -> None:
        self.running = 0
        self.last_end = 0.0

    @contextmanager
    def user_search(self):
        self.running += 1
        try:
            yield
        finally:
            self.running -= 1
            self.last_end = time.monotonic()

    def idle(self, quiet_sec: float) -> bool:
        return self.running == 0 and time.monotonic() - self.last_end >= quiet_sec


activity = _Activity()


class FreeNamePool:
    QUIET_SEC = 15  # столько секунд без пользовательских поисков — бот «простаивает»
    BATCH = 6  # проверок за раз
    PAUSE = 1.0  # пауза между порциями, сек (бережём лимиты t.me и Fragment)

    def __init__(self, checker: UsernameChecker):
        self.checker = checker
        self._task: asyncio.Task | None = None
        self._store_lock = asyncio.Lock()
        # Сколько ников держать в запасе для каждой длины; обновляется из настроек (bot.apply_limits)
        self.TARGET = {5: 500, 6: 500}

    def start(self) -> None:
        # Автоматический подбор отключён. Запас пополняется только через админскую загрузку .txt.
        self._task = None

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    # ───────────────────────── запас в БД ─────────────────────────

    async def stock(self) -> dict[int, int]:
        async with session_maker() as s:
            rows = await s.execute(select(FreeName.length, func.count()).group_by(FreeName.length))
            return {length: count for length, count in rows.all()}

    async def _store(self, names: list[str]) -> None:
        async with self._store_lock:
            async with session_maker() as s:
                unique = set(names)
                if not unique:
                    return
                existing = set(
                    (await s.scalars(select(FreeName.username).where(FreeName.username.in_(unique)))).all()
                )
                s.add_all(
                    FreeName(username=name, length=len(name))
                    for name in unique - existing
                )
                await s.commit()

    async def add_manual_names(self, names: list[str]) -> tuple[int, int]:
        """Добавляет вручную подготовленные ники в запас.

        Возвращает число добавленных и число пропущенных строк. Перед выдачей
        каждый ник всё равно проходит свежую проверку через UsernameChecker.
        """
        clean: set[str] = set()
        skipped = 0
        for raw in names:
            name = normalize(raw).lower()
            if len(name) not in (5, 6) or not is_valid_username(name):
                skipped += 1
                continue
            clean.add(name)
        if not clean:
            return 0, skipped
        async with self._store_lock:
            async with session_maker() as s:
                existing = set((await s.scalars(select(FreeName.username).where(FreeName.username.in_(clean)))).all())
                for name in sorted(clean - existing):
                    s.add(FreeName(username=name, length=len(name)))
                await s.commit()
        added = len(clean - existing)
        return added, skipped + len(existing)

    async def _remove(self, names: list[str]) -> None:
        if names:
            async with session_maker() as s:
                await s.execute(delete(FreeName).where(FreeName.username.in_(names)))
                await s.commit()

    async def _touch(self, names: list[str]) -> None:
        async with session_maker() as s:
            for name in names:
                row = await s.get(FreeName, name)
                if row:
                    row.checked_at = utcnow()
            await s.commit()

    async def _claim(self, name: str) -> bool:
        """Забирает ник из запаса. False — его уже забрал параллельный поиск."""
        async with session_maker() as s:
            res = await s.execute(delete(FreeName).where(FreeName.username == name))
            await s.commit()
            return res.rowcount == 1

    # ───────────────────────── выдача ─────────────────────────

    async def take(self, length: int, exclude: set[str]) -> CheckResult | None:
        """Выдаёт ник из запаса, предварительно перепроверив его. None — подходящего нет."""
        async with session_maker() as s:
            candidates = list(
                (
                    await s.scalars(
                        select(FreeName.username)
                        .where(FreeName.length == length)
                        .order_by(FreeName.checked_at.desc())
                    )
                ).all()
            )
        tries = 0
        for name in candidates:
            if name in exclude or not await self._claim(name):
                continue
            res = await self.checker.check(name, fresh=True)
            # «Вероятно свободен» из запаса надёжнее нового случайного: аккаунты уже подтверждали его раньше
            if res.is_free or res.is_likely:
                return res
            if res.status == "unknown":
                # Сервисы не ответили — ник не потерян, возвращаем в запас
                await self._store([name])
                return None
            tries += 1
            if tries >= 3:
                break
        return None
