"""Ручной запас ников, который перепроверяется только непосредственно перед выдачей."""

import asyncio
import logging
import time
from contextlib import contextmanager
from collections.abc import Awaitable, Callable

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
    LOW_STOCK_THRESHOLDS = {5: 300, 6: 1000}

    def __init__(self, checker: UsernameChecker):
        self.checker = checker
        self._task: asyncio.Task | None = None
        self._store_lock = asyncio.Lock()
        self._low_stock_notifier: Callable[[str], Awaitable[None]] | None = None
        self._low_stock_notified: set[int] = set()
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

    def set_low_stock_notifier(self, notifier: Callable[[str], Awaitable[None]] | None) -> None:
        """Устанавливает callback для уведомления администратора о маленьком запасе."""
        self._low_stock_notifier = notifier

    async def check_low_stock(self) -> None:
        """Проверяет запас при запуске и отправляет уведомление, если он уже ниже порога."""
        await asyncio.gather(self._check_low_stock(5), self._check_low_stock(6))

    async def _check_low_stock(self, length: int) -> None:
        if not self._low_stock_notifier:
            return
        async with session_maker() as s:
            count = await s.scalar(select(func.count()).select_from(FreeName).where(FreeName.length == length)) or 0
        threshold = self.LOW_STOCK_THRESHOLDS.get(length, 300)
        if count >= threshold:
            self._low_stock_notified.discard(length)
            return
        if length in self._low_stock_notified:
            return
        self._low_stock_notified.add(length)
        try:
            await self._low_stock_notifier(
                f"⚠️ Запас ников почти закончился\n\n"
                f"Для ников длиной <b>{length}</b> осталось: <b>{count}</b>\n"
                f"Порог уведомления: <b>{threshold}</b>. Загрузите новый .txt через админку."
            )
        except Exception:
            log.exception("Не удалось отправить уведомление о маленьком запасе ников")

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
        for length in (5, 6):
            await self._check_low_stock(length)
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
            # Выдаём только после точного свежего подтверждения Telegram.
            if res.is_free:
                await self._check_low_stock(length)
                return res
            if res.status in ("unknown", "likely"):
                # Сервисы не ответили точно — ник не потерян, возвращаем в запас.
                await self._store([name])
                await self._check_low_stock(length)
                return None
            tries += 1
            if tries >= 3:
                break
        await self._check_low_stock(length)
        return None
