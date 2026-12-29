"""Запас заранее найденных свободных ников: пользователь получает ник почти мгновенно.

Пока ботом никто не ищет, фоновый воркер ищет свободные 5- и 6-буквенные ники и складывает
их в таблицу free_names, а в остальное свободное время перепроверяет старые запасы.
Если в пуле есть аккаунт, отданный только пользователям (MTProtoPool._reserved), воркер работает
постоянно — пользователям хватает этого аккаунта. Иначе на время поиска пользователя воркер
встаёт на паузу, чтобы не отнимать лимиты проверок. При выдаче ник ещё раз проверяется — и только
потом отдаётся.

Размер запаса — настройки pool_target_5 / pool_target_6 в админке (по умолчанию 500 + 500 строк,
для БД это мелочь). Выданные и занятые ники сразу удаляются. Фон тратит только свою долю лимита
аккаунтов (MTProtoPool.BACKGROUND_SHARE), поэтому большой запас набирается постепенно.
"""

import asyncio
import logging
import time
from contextlib import contextmanager
from datetime import timedelta

from sqlalchemy import delete, func, select

from database.base import session_maker
from database.models import FreeName, utcnow
from services import fragment_parser
from services.username_checker import (
    CheckerUnavailable,
    CheckResult,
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
    # Ник в запасе перепроверяется раз в 6 часов: при большом запасе чаще — сожжёт лимиты аккаунтов,
    # а перед выдачей ник всё равно проверяется заново
    RECHECK_AFTER = timedelta(hours=6)
    BATCH = 6  # проверок за раз
    PAUSE = 1.0  # пауза между порциями, сек (бережём лимиты t.me и Fragment)

    def __init__(self, checker: UsernameChecker):
        self.checker = checker
        self._task: asyncio.Task | None = None
        self._store_lock = asyncio.Lock()
        # Сколько ников держать в запасе для каждой длины; обновляется из настроек (bot.apply_limits)
        self.TARGET = {5: 500, 6: 500}

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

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
                for name in names:
                    if not await s.get(FreeName, name):
                        s.add(FreeName(username=name, length=len(name)))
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

    # ───────────────────────── фоновый воркер ─────────────────────────

    async def _run(self) -> None:
        await asyncio.sleep(5)  # даём боту спокойно стартовать
        while True:
            try:
                pool = self.checker.pool
                if not pool._reserved() and not activity.idle(self.QUIET_SEC):
                    await asyncio.sleep(2)
                    continue
                if time.monotonic() < fragment_parser._limited_until:
                    # Fragment ограничил частоту: без него аккаунтам пришлось бы проверять втрое больше ников
                    await asyncio.sleep(fragment_parser._limited_until - time.monotonic() + 1)
                    continue
                if pool.size and not pool.has_capacity(background=True):
                    # Фоновая доля лимита аккаунтов на этот час исчерпана или все во FloodWait — ждём
                    await asyncio.sleep(30)
                    continue
                # Сначала перепроверка устаревших (её мало), иначе пока запас не полон — она бы не шла
                if await self._recheck_step() or await self._refill_step():
                    await asyncio.sleep(self.PAUSE)
                else:
                    await asyncio.sleep(10)  # запас полный и свежий
            except asyncio.CancelledError:
                raise
            except CheckerUnavailable:
                await asyncio.sleep(60)
            except Exception:
                log.exception("Запас ников: ошибка фоновой работы")
                await asyncio.sleep(30)

    async def _refill_step(self) -> bool:
        """Одна порция поиска для длины, где запас меньше всего. False — запас полный."""
        stock = await self.stock()
        need = [n for n, target in self.TARGET.items() if stock.get(n, 0) < target]
        if not need:
            return False
        length = min(need, key=lambda n: stock.get(n, 0) / self.TARGET[n])
        async with session_maker() as s:
            have = set((await s.scalars(select(FreeName.username))).all())
        names = set()
        for _ in range(self.BATCH * 50):
            if len(names) >= self.BATCH:
                break
            n = generate_nice(length)
            if is_valid_username(n) and n not in have:
                names.add(n)
        results = await asyncio.gather(*(self.checker.check(n, background=True) for n in names))
        free = [r.username for r in results if r.is_free]
        if free:
            await self._store(free[: self.TARGET[length] - stock.get(length, 0)])
            log.info("Запас ников: +%s (%d букв)", ", ".join(free), length)
        if results and all(r.status == "unknown" for r in results):
            raise CheckerUnavailable()
        return True

    async def _recheck_step(self) -> bool:
        """Перепроверяет самые давно проверенные ники. False — перепроверять нечего."""
        border = utcnow() - self.RECHECK_AFTER
        async with session_maker() as s:
            stale = list(
                (
                    await s.scalars(
                        select(FreeName.username)
                        .where(FreeName.checked_at < border)
                        .order_by(FreeName.checked_at)
                        .limit(self.BATCH)
                    )
                ).all()
            )
        if not stale:
            return False
        results = await asyncio.gather(*(self.checker.check(n, fresh=True, background=True) for n in stale))
        await self._touch([r.username for r in results if r.is_free or r.status in ("unknown", "likely")])
        gone = [r.username for r in results if not r.is_free and r.status not in ("unknown", "likely")]
        if gone:
            await self._remove(gone)
            log.info("Запас ников: заняты, удалены — %s", ", ".join(gone))
        return True
