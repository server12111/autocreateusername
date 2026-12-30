"""Запас ников с фоновым пополнением, еженедельной проверкой и проверкой перед выдачей."""

import asyncio
import logging
import time
from contextlib import contextmanager
from collections.abc import Awaitable, Callable

from sqlalchemy import Integer, delete, func, select, update

from database.base import session_maker
from database.models import FreeName, utcnow
from services.username_checker import (
    CheckResult,
    CheckerUnavailable,
    UsernameChecker,
    generate_nice,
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
    FIVE_RESERVE = 1500
    SIX_RESERVE = 100
    LOW_STOCK_THRESHOLDS = {5: FIVE_RESERVE, 6: SIX_RESERVE}

    def __init__(self, checker: UsernameChecker):
        self.checker = checker
        self._task: asyncio.Task | None = None
        self._store_lock = asyncio.Lock()
        self._low_stock_notifier: Callable[[str], Awaitable[None]] | None = None
        self._low_stock_notified: set[int] = set()

    def start(self) -> None:
        if not self._task:
            self._task = asyncio.create_task(self._run())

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
        next_step = (
            "Бот пополняет запас автоматически." if length == 5
            else "Загрузите новый .txt через админку."
        )
        try:
            await self._low_stock_notifier(
                f"⚠️ Запас ников почти закончился\n\n"
                f"Для ников длиной <b>{length}</b> осталось: <b>{count}</b>\n"
                f"Порог уведомления: <b>{threshold}</b>. {next_step}"
            )
        except Exception:
            log.exception("Не удалось отправить уведомление о маленьком запасе ников")

    async def weekly_recheck(self) -> dict[str, int]:
        """Раз в неделю перепроверяет весь ручной запас с фоновой квотой ресурсов."""
        started = utcnow()
        cursor = ""
        checked = removed = kept = 0
        while True:
            async with session_maker() as session:
                chunk = list(await session.scalars(
                    select(FreeName.username)
                    .where(
                        FreeName.username > cursor,
                        (FreeName.found_at.is_(None) | (FreeName.found_at <= started)),
                    )
                    .order_by(FreeName.username).limit(self.BATCH)
                ))
            if not chunk:
                break
            cursor = chunk[-1]
            results = await asyncio.gather(
                *(self.checker.check(name, fresh=True, background=True) for name in chunk),
                return_exceptions=True,
            )
            errors = sum(isinstance(result, BaseException) for result in results)
            if errors:
                log.warning("Недельная перепроверка: %d запросов завершились ошибкой", errors)
            results = [result for result in results if isinstance(result, CheckResult)]
            checked += len(results)
            removable = [result.username for result in results if result.status not in ("free", "unknown", "likely")]
            retained = [result.username for result in results if result.status in ("free", "unknown", "likely")]
            if removable:
                await self._remove(removable)
                removed += len(removable)
            if retained:
                await self._touch(retained)
                kept += len(retained)
            if len(chunk) == self.BATCH:
                await asyncio.sleep(self.PAUSE)
        await self._check_low_stock(5)
        await self._check_low_stock(6)
        log.info("Недельная перепроверка запаса: проверено %d, оставлено %d, удалено %d", checked, kept, removed)
        return {"checked": checked, "kept": kept, "removed": removed}

    async def _refill_length(self) -> int:
        stock = await self.stock()
        five, six = stock.get(5, 0), stock.get(6, 0)
        if six < self.SIX_RESERVE and six * self.FIVE_RESERVE <= five * self.SIX_RESERVE:
            async with session_maker() as session:
                manual = await session.scalar(select(FreeName.username).where(
                    FreeName.length == 6, FreeName.manual.is_(True),
                ).limit(1))
            if manual is None:
                return 6
        return 5

    async def _run(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                pool = self.checker.pool
                resolver = self.checker.resolver
                if not pool.has_capacity(background=True) and not (resolver and resolver.background_available):
                    await asyncio.sleep(30)
                    continue
                length = await self._refill_length()
                names = set()
                for _ in range(self.BATCH * 50):
                    if len(names) >= self.BATCH:
                        break
                    name = generate_nice(length)
                    if is_valid_username(name):
                        names.add(name)
                results = await asyncio.gather(
                    *(self.checker.check(name, background=True) for name in names),
                    return_exceptions=True,
                )
                free = [result.username for result in results if isinstance(result, CheckResult)
                        and result.is_free and result.source in ("bot", "mtproto")]
                if free:
                    await self._store(free, refill_length=length)
                if all(isinstance(result, BaseException) or result.status == "unknown" for result in results):
                    raise CheckerUnavailable()
                await asyncio.sleep(self.PAUSE)
            except asyncio.CancelledError:
                raise
            except CheckerUnavailable:
                await asyncio.sleep(60)
            except Exception:
                log.exception("Автоматическое пополнение запаса: ошибка")
                await asyncio.sleep(30)

    # ───────────────────────── запас в БД ─────────────────────────

    async def stock(self) -> dict[int, int]:
        async with session_maker() as s:
            rows = await s.execute(select(FreeName.length, func.count()).group_by(FreeName.length))
            return {length: count for length, count in rows.all()}

    async def _store(self, names: list[str], *, refill_length: int | None = None) -> None:
        async with self._store_lock:
            async with session_maker() as s:
                unique = set(names)
                if not unique:
                    return
                existing = set(
                    (await s.scalars(select(FreeName.username).where(FreeName.username.in_(unique)))).all()
                )
                new_names = sorted(unique - existing)
                if refill_length in (5, 6):
                    reserve = self.FIVE_RESERVE if refill_length == 5 else self.SIX_RESERVE
                    total, manual = (await s.execute(
                        select(func.count(), func.max(FreeName.manual.cast(Integer)))
                        .where(FreeName.length == refill_length)
                    )).one()
                    if refill_length == 6 and manual:
                        return
                    new_names = [name for name in new_names if len(name) == refill_length]
                    new_names = new_names[:max(0, reserve - total)]
                s.add_all(
                    FreeName(username=name, length=len(name), manual=False)
                    for name in new_names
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
                if existing:
                    await s.execute(update(FreeName).where(FreeName.username.in_(existing)).values(manual=True))
                candidates = sorted(clean - existing)
                for length, reserve in ((5, self.FIVE_RESERVE), (6, self.SIX_RESERVE)):
                    current = await s.scalar(select(func.count()).select_from(FreeName).where(FreeName.length == length)) or 0
                    candidates_for_length = [name for name in candidates if len(name) == length]
                    for name in candidates_for_length[:max(0, reserve - current)]:
                        s.add(FreeName(username=name, length=length, manual=True))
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
                        .order_by(FreeName.manual.desc(), FreeName.checked_at.desc(), FreeName.username)
                    )
                ).all()
            )
        tries = 0
        for name in candidates:
            if name in exclude:
                continue
            res = await self.checker.check(name, fresh=True)
            # Выдаём только после точного свежего подтверждения Telegram.
            if res.is_free and res.source in ("mtproto", "bot"):
                if not await self._claim(name):
                    continue
                await self._check_low_stock(length)
                return res
            if res.status in ("free", "unknown", "likely"):
                # Сервисы не ответили точно — ник не потерян, возвращаем в запас.
                await self._check_low_stock(length)
                return None
            await self._claim(name)
            tries += 1
            if tries >= 3:
                break
        await self._check_low_stock(length)
        return None
