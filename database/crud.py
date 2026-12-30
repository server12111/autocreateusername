import asyncio
import json
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import DEFAULT_SETTINGS, REF_BURST_COUNT, REF_BURST_MINUTES, REF_MIN_SEARCHES, REF_TIERS
from database.models import (
    BattleVote,
    BotToken,
    CryptoInvoice,
    MTProtoAccount,
    NicknameTrap,
    Payment,
    Promocode,
    PromocodeActivation,
    SearchHistory,
    Setting,
    SponsorChannel,
    MSK_OFFSET,
    User,
    msk,
    utcnow,
)

# ───────────────────────── settings ─────────────────────────

_settings_cache: dict[str, str] = {}
OBSOLETE_SETTINGS = ("daily_free_limit",)
_forced_result_lock = asyncio.Lock()


async def ensure_default_settings(session: AsyncSession) -> None:
    from config import settings as env

    await session.execute(delete(Setting).where(Setting.key.in_(OBSOLETE_SETTINGS)))
    existing = {s.key: s.value for s in (await session.scalars(select(Setting))).all()}
    for key, value in DEFAULT_SETTINGS.items():
        if key not in existing:
            if key == "tgrass_api_key" and env.TGRASS_API_KEY:
                value = env.TGRASS_API_KEY
            if key == "tgrass_enabled" and env.TGRASS_API_KEY:
                value = "1"
            session.add(Setting(key=key, value=value))
            existing[key] = value
    await session.commit()
    _settings_cache.clear()
    _settings_cache.update(existing)


async def get_setting(session: AsyncSession, key: str) -> str:
    if key in _settings_cache:
        return _settings_cache[key]
    row = await session.get(Setting, key)
    value = row.value if row else DEFAULT_SETTINGS.get(key, "")
    _settings_cache[key] = value
    return value


async def get_setting_int(session: AsyncSession, key: str) -> int:
    try:
        return int(await get_setting(session, key))
    except ValueError:
        return int(DEFAULT_SETTINGS.get(key, "0") or 0)


async def pop_forced_result(session: AsyncSession, user: User) -> str | None:
    """Ник, который админ назначил пользователю (настройка forced_results — JSON
    {"username или tg_id": "ник"} — на ближайший поиск, или {"...": {"nick": "ник", "always": true}} —
    на каждый поиск, пока назначение не убрать). Выдаётся без проверок. Читается из БД мимо кэша,
    чтобы назначение работало без перезапуска бота."""
    # Назначение «на один поиск» должно быть одноразовым даже при двух
    # параллельных обновлениях от одного пользователя.
    async with _forced_result_lock:
        row = await session.get(Setting, "forced_results")
        if not row or not row.value:
            return None
        try:
            forced = json.loads(row.value)
        except ValueError:
            return None
        for key in (str(user.tg_id), (user.username or "").lower()):
            if key and key in forced:
                value = forced[key]
                if isinstance(value, dict):
                    if value.get("always"):
                        return str(value.get("nick", "")).lstrip("@") or None
                    value = value.get("nick", "")
                forced.pop(key)
                row.value = json.dumps(forced)
                await session.commit()
                return str(value).lstrip("@") or None
        return None


async def set_setting(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(Setting, key)
    if row:
        row.value = value
    else:
        session.add(Setting(key=key, value=value))
    await session.commit()
    _settings_cache[key] = value


# ───────────────────────── users ─────────────────────────


async def get_user(session: AsyncSession, tg_id: int) -> User | None:
    return await session.scalar(select(User).where(User.tg_id == tg_id))


async def find_user(session: AsyncSession, query: str) -> User | None:
    query = query.strip().lstrip("@")
    if query.lstrip("-").isdigit():
        return await get_user(session, int(query))
    return await session.scalar(select(User).where(func.lower(User.username) == query.lower()))


async def get_or_create_user(session: AsyncSession, tg_user) -> tuple[User, bool]:
    now = utcnow()
    user = await get_user(session, tg_user.id)
    if user:
        changed = False
        if user.username != tg_user.username:
            user.username = tg_user.username
            changed = True
        if user.first_name != (tg_user.first_name or ""):
            user.first_name = tg_user.first_name or ""
            changed = True
        is_tg_premium = bool(getattr(tg_user, "is_premium", False))
        if user.is_tg_premium != is_tg_premium:
            user.is_tg_premium = is_tg_premium
            changed = True
        if user.is_blocked_bot:
            user.is_blocked_bot = False
            changed = True
        # Любое возвращение пользователя начинает новый цикл напоминаний.
        if user.inactivity_reminder_stage:
            user.inactivity_reminder_stage = 0
            changed = True
        # Не пишем last_seen_at на каждый апдейт, чтобы не создавать лишнюю нагрузку на SQLite.
        if user.last_seen_at is None or now - user.last_seen_at >= timedelta(minutes=5):
            user.last_seen_at = now
            changed = True
        if changed:
            await session.commit()
        return user, False

    user = User(
        tg_id=tg_user.id,
        username=tg_user.username,
        first_name=tg_user.first_name or "",
        lang=(tg_user.language_code or "ru")[:8],
        is_tg_premium=bool(getattr(tg_user, "is_premium", False)),
        free_searches_left=await get_setting_int(session, "start_free_searches"),
        last_seen_at=now,
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        # Параллельный апдейт уже создал пользователя
        await session.rollback()
        return await get_user(session, tg_user.id), False
    return user, True


INACTIVITY_STAGES = ((3, 1), (7, 2), (30, 3))


async def inactive_reengagement_due(session: AsyncSession) -> list[tuple[User, int, int]]:
    """Возвращает неактивных пользователей и следующий этап напоминания.

    Этапы идут один раз за цикл неактивности: 3, 7 и 30 дней. После любого
    возвращения пользователя get_or_create_user сбрасывает этап в ноль.
    """
    now = utcnow()
    rows = (
        await session.scalars(
            select(User).where(
                User.is_banned.is_(False),
                User.is_blocked_bot.is_(False),
                or_(User.premium_until.is_(None), User.premium_until <= now),
            )
        )
    ).all()
    due: list[tuple[User, int, int]] = []
    for user in rows:
        # У старых записей last_seen_at отсутствует, поэтому берём дату регистрации.
        last_seen = user.last_seen_at or user.registered_at
        days = (now - last_seen).total_seconds() / 86400
        for threshold, stage in reversed(INACTIVITY_STAGES):
            if days >= threshold and user.inactivity_reminder_stage < stage:
                due.append((user, threshold, stage))
                break
    return due


async def mark_inactive_reengagement(
    session: AsyncSession, user: User, stage: int, discount_pct: int, now: datetime | None = None
) -> None:
    """Фиксирует отправленное напоминание, начисляет поиск и скидку на 24 часа."""
    now = now or utcnow()
    user.inactivity_reminder_stage = stage
    user.free_searches_left += 1
    if discount_pct > 0:
        user.discount_pct = discount_pct
        user.discount_until = now + timedelta(hours=24)
    await session.commit()


def premium_active(user: User) -> bool:
    # Срок окончания надёжнее флага is_premium, который обновляется отдельной
    # фоновой задачей и может на короткое время быть рассинхронизирован.
    return bool(user.premium_until and user.premium_until > utcnow())


def first_search_free(user: User) -> bool:
    """Самый первый поиск новичка можно сделать и в Premium-режиме 5 букв (тратит бесплатный поиск):
    без Premium, ещё ничего не нашёл и есть бесплатный поиск."""
    return not premium_active(user) and user.total_searches_done == 0 and user.free_searches_left > 0


# Начисления Premium одного пользователя идут последовательно. Это защищает срок
# от потери при двух быстрых оплатах или одновременной оплате и реферальной награде.
_premium_locks: dict[int, asyncio.Lock] = {}


async def add_premium_days(session: AsyncSession, user: User, days: int) -> datetime:
    if days <= 0:
        raise ValueError("Срок Premium должен быть положительным")
    async with _premium_locks.setdefault(user.tg_id, asyncio.Lock()):
        # Обновляем только поля Premium, сохраняя возможные изменения этой же
        # транзакции, например одноразовый сброс скидки после оплаты.
        await session.refresh(user, attribute_names=["premium_until", "is_premium", "premium_extended_at"])
        now = utcnow()
        # Дата окончания является источником истины. Флаг is_premium может временно
        # отставать после фонового истечения или ручного изменения записи. Если дата
        # ещё в будущем, продление должно сохранить весь оставшийся срок.
        base = user.premium_until if user.premium_until and user.premium_until > now else now
        user.premium_until = base + timedelta(days=days)
        user.is_premium = True
        user.premium_extended_at = now
        await session.commit()
        return user.premium_until


REMIND_BEFORE = timedelta(hours=24)


async def premium_reminder_due(session: AsyncSession) -> list[User]:
    """Пользователи, которым пора напомнить о скором окончании Premium (по одному разу на срок).

    Напоминаем за сутки, а при коротком сроке — в последней четверти (купил на 1 день → за 6 ч),
    чтобы напоминание не пришло сразу после покупки.
    """
    now = utcnow()
    rows = (
        await session.scalars(
            select(User).where(
                User.premium_until.is_not(None),
                User.premium_until > now + timedelta(minutes=10),
                User.premium_until <= now + REMIND_BEFORE,
                User.is_banned.is_(False),
                User.is_blocked_bot.is_(False),
            )
        )
    ).all()
    due = []
    for u in rows:
        if u.premium_notified_for == u.premium_until:
            continue
        period = u.premium_until - u.premium_extended_at if u.premium_extended_at else REMIND_BEFORE * 4
        if u.premium_until - now <= min(REMIND_BEFORE, period / 4):
            due.append(u)
    return due


async def mark_premium_reminded(session: AsyncSession, user: User, discount_pct: int) -> None:
    """Запоминает напоминание и выдаёт скидку на продление — до суток после окончания Premium."""
    user.premium_notified_for = user.premium_until
    if discount_pct > 0:
        user.discount_pct = discount_pct
        user.discount_until = user.premium_until + timedelta(hours=24)
    await session.commit()


async def remove_premium(session: AsyncSession, user: User) -> None:
    user.is_premium = False
    user.premium_until = None
    await session.commit()


async def expire_premiums(session: AsyncSession) -> list[int]:
    rows = (
        await session.scalars(
            select(User).where(User.is_premium.is_(True), User.premium_until <= utcnow())
        )
    ).all()
    if not rows:
        return []
    for u in rows:
        u.is_premium = False
    await session.commit()
    return [u.tg_id for u in rows]


async def bonus_sponsors_enabled(session: AsyncSession) -> bool:
    """Включён ли хоть один источник спонсоров за бонусные поиски (Tgrass или BotoHub с ключом)."""
    for name in ("tgrass", "botohub"):
        if await get_setting(session, f"{name}_enabled") == "1" and await get_setting(session, f"{name}_api_key"):
            return True
    return False


async def claim_sponsor_bonus(session: AsyncSession, user: User) -> int:
    """Разово начисляет бонус за подписку на спонсоров. Возвращает кол-во поисков (0 — уже получал)."""
    if user.sponsor_bonus_claimed:
        return 0
    bonus = await get_setting_int(session, "sponsor_bonus")
    # Атомарно и только если бонус ещё не получен: двойное нажатие не начислит его дважды
    res = await session.execute(
        update(User).where(User.tg_id == user.tg_id, User.sponsor_bonus_claimed.is_(False))
        .values(sponsor_bonus_claimed=True, free_searches_left=User.free_searches_left + bonus)
    )
    await session.commit()
    await session.refresh(user)
    return bonus if res.rowcount == 1 else 0


async def cleanup_old_records(session: AsyncSession, days: int = 30) -> dict[str, int]:
    """Удаляет старые записи, которые больше не нужны, чтобы база не разрасталась."""
    border = utcnow() - timedelta(days=days)
    history = await session.execute(
        delete(SearchHistory).where(SearchHistory.is_saved.is_(False), SearchHistory.created_at < border)
    )
    traps = await session.execute(
        delete(NicknameTrap).where(NicknameTrap.is_active.is_(False), NicknameTrap.created_at < border)
    )
    # Оплаченные счета остаются в payments, сами счета старше 30 дней не нужны
    invoices = await session.execute(
        delete(CryptoInvoice).where(CryptoInvoice.status != "active", CryptoInvoice.created_at < border)
    )
    await session.commit()
    return {"history": history.rowcount or 0, "traps": traps.rowcount or 0, "invoices": invoices.rowcount or 0}


def referral_ready(user: User) -> bool:
    """Друга пора засчитывать: прошёл капчу, сделал REF_MIN_SEARCHES поисков, не засчитан и не задержан."""
    return bool(
        user.referrer_id and user.is_captcha_passed and not user.is_ref_counted and not user.ref_hold
        and user.total_searches_done >= REF_MIN_SEARCHES
    )


async def hold_referral_if_burst(session: AsyncSession, user: User) -> int:
    """Задерживает друга, если у пригласившего подозрительно много друзей за последние минуты
    или уже есть задержанные. Возвращает число задержанных у пригласившего (0 — друг не задержан,
    -1 — пригласивший помечен админом как накрутчик, и друг отклонён без уведомления)."""
    trust = await session.scalar(select(User.ref_trust).where(User.tg_id == user.referrer_id))
    if trust == 1:
        return 0
    since = utcnow() - timedelta(minutes=REF_BURST_MINUTES)
    recent = await session.scalar(
        select(func.count()).select_from(User).where(
            User.referrer_id == user.referrer_id, User.is_ref_counted.is_(True), User.ref_counted_at >= since
        )
    )
    held = await session.scalar(
        select(func.count()).select_from(User).where(User.referrer_id == user.referrer_id, User.ref_hold.is_(True))
    )
    if recent < REF_BURST_COUNT and not held:
        return 0
    if trust == -1:
        await session.execute(
            update(User).where(User.tg_id == user.tg_id, User.is_ref_counted.is_(False)).values(referrer_id=None)
        )
        await session.commit()
        await session.refresh(user)
        return -1
    res = await session.execute(
        update(User)
        .where(User.tg_id == user.tg_id, User.is_ref_counted.is_(False), User.ref_hold.is_(False))
        .values(ref_hold=True)
    )
    await session.commit()
    await session.refresh(user)
    return held + 1 if res.rowcount == 1 else 0


async def held_referrals(session: AsyncSession, referrer_id: int) -> list[User]:
    return list((await session.scalars(
        select(User).where(User.referrer_id == referrer_id, User.ref_hold.is_(True)).order_by(User.registered_at)
    )).all())


async def set_ref_trust(session: AsyncSession, referrer_id: int, trust: int) -> None:
    await session.execute(update(User).where(User.tg_id == referrer_id).values(ref_trust=trust))
    await session.commit()


async def reject_held_referrals(session: AsyncSession, referrer_id: int) -> int:
    """Админ отклонил задержанных друзей: они больше не считаются приглашёнными этим пользователем."""
    res = await session.execute(
        update(User).where(User.referrer_id == referrer_id, User.ref_hold.is_(True))
        .values(ref_hold=False, referrer_id=None)
    )
    await session.commit()
    return res.rowcount


async def credit_referral(
    session: AsyncSession, user: User, approved: bool = False
) -> tuple[User, int | None] | None:
    """Засчитывает реферала. Возвращает (реферер, дни награды | None) или None.
    approved — админ одобрил задержанного друга: засчитать, несмотря на задержку."""
    if user.is_ref_counted or not user.referrer_id or not user.is_captcha_passed:
        return None
    if not approved and not referral_ready(user):
        return None
    # Атомарно и только один раз: два параллельных обновления одного друга не засчитают его дважды
    cond = [User.tg_id == user.tg_id, User.is_ref_counted.is_(False)]
    if not approved:
        cond.append(User.ref_hold.is_(False))
    res = await session.execute(
        update(User).where(*cond).values(is_ref_counted=True, ref_hold=False, ref_counted_at=utcnow())
    )
    if res.rowcount != 1:
        await session.commit()
        await session.refresh(user)
        return None
    await session.execute(
        update(User).where(User.tg_id == user.referrer_id).values(referrals_count=User.referrals_count + 1)
    )
    # Номер этого друга читаем ДО commit: транзакция держит запись, параллельный друг не вклинится,
    # и порог награды увидит ровно один из них (после commit оба могли прочитать одно и то же число)
    count = await session.scalar(select(User.referrals_count).where(User.tg_id == user.referrer_id))
    await session.commit()
    await session.refresh(user)
    referrer = await get_user(session, user.referrer_id)
    if not referrer:
        return None
    await session.refresh(referrer)
    reward = next((days for need, days in REF_TIERS if need == count), None)
    if reward:
        await add_premium_days(session, referrer, reward)
    return referrer, reward


# ───────────────────────── searches ─────────────────────────


async def add_search(
    session: AsyncSession,
    user_id: int,
    username: str,
    tg_ok: bool,
    fragment_ok: bool,
    status: str,
) -> SearchHistory:
    row = SearchHistory(
        user_id=user_id,
        username_query=username,
        is_available_tg=tg_ok,
        is_available_fragment=fragment_ok,
        status_detail=status,
    )
    session.add(row)
    await session.commit()
    return row


def msk_day_start() -> datetime:
    """Начало текущих суток по Москве — в UTC, как хранится время в БД."""
    now_msk = msk(utcnow())
    return now_msk.replace(hour=0, minute=0, second=0, microsecond=0) - MSK_OFFSET


async def found_today(session: AsyncSession, user_id: int) -> int:
    """Сколько юзернеймов пользователь получил с 00:00 МСК (все режимы поиска)."""
    return await session.scalar(
        select(func.count()).select_from(SearchHistory).where(
            SearchHistory.user_id == user_id,
            SearchHistory.status_detail.in_(("free", "social")),
            SearchHistory.created_at >= msk_day_start(),
        )
    ) or 0


async def found_today_by_length(session: AsyncSession, user_id: int, length: int) -> int:
    """Сколько свободных ников указанной длины пользователь получил сегодня по МСК."""
    return await session.scalar(
        select(func.count()).select_from(SearchHistory).where(
            SearchHistory.user_id == user_id,
            SearchHistory.status_detail == "free",
            func.length(SearchHistory.username_query) == length,
            SearchHistory.created_at >= msk_day_start(),
        )
    ) or 0


async def six_char_daily_left(session: AsyncSession, user: User) -> tuple[int, int] | None:
    """Остаток дневного лимита 6-символьных ников для бесплатного или Premium пользователя."""
    from config import settings as env

    if user.tg_id in env.admin_ids:
        return None
    limit = 100 if premium_active(user) else 5
    return max(0, limit - await found_today_by_length(session, user.tg_id, 6)), limit


async def premium_daily_left(session: AsyncSession, user: User) -> tuple[int, int] | None:
    """(осталось сегодня, лимит) для Premium. None — лимит не действует (нет Premium, админ, лимит 0)."""
    from config import settings as env

    if not premium_active(user) or user.tg_id in env.admin_ids:
        return None
    limit = await get_setting_int(session, "premium_daily_limit")
    if limit <= 0:
        return None
    return max(0, limit - await found_today(session, user.tg_id)), limit


async def save_finding(session: AsyncSession, user_id: int, search_id: int) -> bool:
    row = await session.get(SearchHistory, search_id)
    if not row or row.user_id != user_id:
        return False
    row.is_saved = True
    await session.commit()
    return True


async def get_findings_page(
    session: AsyncSession, user_id: int, page: int = 1, page_size: int = 10
) -> tuple[list[SearchHistory], int, int]:
    """Возвращает находки, фактический номер страницы и количество страниц."""
    filters = (
        SearchHistory.user_id == user_id,
        or_(SearchHistory.is_saved.is_(True), SearchHistory.status_detail.in_(("free", "social"))),
    )
    total = await session.scalar(select(func.count()).select_from(SearchHistory).where(*filters)) or 0
    page_count = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, page_count))
    rows = await session.scalars(
        select(SearchHistory)
        .where(*filters)
        .order_by(SearchHistory.is_saved.desc(), SearchHistory.created_at.desc(), SearchHistory.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(rows.all()), page, page_count


async def recently_checked_by_user(session: AsyncSession, user_id: int, since_hours: int = 24) -> set[str]:
    rows = await session.scalars(
        select(SearchHistory.username_query).where(
            SearchHistory.user_id == user_id,
            SearchHistory.created_at >= utcnow() - timedelta(hours=since_hours),
        )
    )
    return set(rows.all())


# ───────────────────────── traps ─────────────────────────


# Ловушки одного пользователя ставятся по очереди: двойное нажатие не создаст две ловушки на один ник
_trap_locks: dict[int, asyncio.Lock] = {}


async def add_trap(session: AsyncSession, user_id: int, username: str, networks: str = "tg") -> NicknameTrap | None:
    """Новая ловушка. None — на этот ник уже есть активная и в ней уже есть все эти сети."""
    async with _trap_locks.setdefault(user_id, asyncio.Lock()):
        exists = await session.scalar(
            select(NicknameTrap).where(
                NicknameTrap.user_id == user_id,
                func.lower(NicknameTrap.target_username) == username.lower(),
                NicknameTrap.is_active.is_(True),
            )
        )
        if exists:
            # Дополняем сети существующей ловушки, а не заводим вторую на тот же ник
            old = [n for n in (exists.networks or "tg").split(",") if n]
            new = [n for n in networks.split(",") if n]
            added = [n for n in new if n not in old]
            if not added:
                return None
            exists.networks = ",".join(old + added)
            await session.commit()
            return exists
        trap = NicknameTrap(user_id=user_id, target_username=username, networks=networks)
        session.add(trap)
        await session.commit()
        return trap


async def get_user_traps(session: AsyncSession, user_id: int) -> list[NicknameTrap]:
    return list(
        (
            await session.scalars(
                select(NicknameTrap)
                .where(NicknameTrap.user_id == user_id, NicknameTrap.is_active.is_(True))
                .order_by(NicknameTrap.created_at)
            )
        ).all()
    )


async def get_active_traps(session: AsyncSession) -> list[NicknameTrap]:
    return list((await session.scalars(select(NicknameTrap).where(NicknameTrap.is_active.is_(True)))).all())


async def delete_trap(session: AsyncSession, user_id: int, trap_id: int) -> None:
    await session.execute(
        update(NicknameTrap)
        .where(NicknameTrap.id == trap_id, NicknameTrap.user_id == user_id)
        .values(is_active=False)
    )
    await session.commit()


# ───────────────────────── sponsors ─────────────────────────


async def get_sponsors(session: AsyncSession, only_active: bool = True) -> list[SponsorChannel]:
    q = select(SponsorChannel).order_by(SponsorChannel.priority, SponsorChannel.id)
    if only_active:
        q = q.where(SponsorChannel.is_active.is_(True))
    return list((await session.scalars(q)).all())


async def add_sponsor(session: AsyncSession, title: str, channel_id: int, invite_link: str, priority: int = 0) -> SponsorChannel:
    ch = SponsorChannel(title=title, channel_id=channel_id, invite_link=invite_link, priority=priority)
    session.add(ch)
    await session.commit()
    return ch


async def toggle_sponsor(session: AsyncSession, sponsor_id: int) -> SponsorChannel | None:
    ch = await session.get(SponsorChannel, sponsor_id)
    if ch:
        ch.is_active = not ch.is_active
        await session.commit()
    return ch


async def delete_sponsor(session: AsyncSession, sponsor_id: int) -> None:
    await session.execute(delete(SponsorChannel).where(SponsorChannel.id == sponsor_id))
    await session.commit()


# ───────────────────────── promocodes ─────────────────────────


async def create_promocode(
    session: AsyncSession, code: str, reward_type: str, value: int, max_act: int, days_valid: int | None
) -> Promocode | None:
    code = code.strip()
    if not code or reward_type not in {"premium_days", "searches"}:
        raise ValueError("Некорректный промокод")
    if value <= 0 or max_act <= 0 or (days_valid is not None and days_valid <= 0):
        raise ValueError("Значения промокода должны быть положительными")
    if await session.scalar(select(Promocode).where(func.lower(Promocode.code) == code.lower())):
        return None
    promo = Promocode(
        code=code,
        reward_type=reward_type,
        reward_value=value,
        max_activations=max_act,
        expires_at=utcnow() + timedelta(days=days_valid) if days_valid else None,
    )
    session.add(promo)
    await session.commit()
    return promo


async def list_promocodes(session: AsyncSession) -> list[Promocode]:
    return list((await session.scalars(select(Promocode).order_by(Promocode.id.desc()).limit(30))).all())


async def toggle_promocode(session: AsyncSession, promo_id: int) -> Promocode | None:
    promo = await session.get(Promocode, promo_id)
    if promo:
        promo.is_active = not promo.is_active
        await session.commit()
    return promo


async def delete_promocode(session: AsyncSession, promo_id: int) -> Promocode | None:
    """Удаляет промокод вместе с историей его активаций (награды у пользователей остаются)."""
    promo = await session.get(Promocode, promo_id)
    if promo:
        await session.execute(delete(PromocodeActivation).where(PromocodeActivation.promocode_id == promo_id))
        await session.delete(promo)
        await session.commit()
    return promo


async def activate_promocode(session: AsyncSession, user: User, code: str) -> tuple[bool, str]:
    promo = await session.scalar(select(Promocode).where(func.lower(Promocode.code) == code.strip().lower()))
    if not promo or not promo.is_active:
        return False, "❌ Промокод не найден или отключён."
    if promo.expires_at and promo.expires_at < utcnow():
        return False, "⌛️ Срок действия промокода истёк."
    used = await session.scalar(
        select(PromocodeActivation).where(
            PromocodeActivation.promocode_id == promo.id, PromocodeActivation.user_id == user.tg_id
        )
    )
    if used:
        return False, "⚠️ Вы уже активировали этот промокод."

    value, reward_type = promo.reward_value, promo.reward_type
    # Счётчик активаций растёт атомарно в базе и только пока не достиг лимита:
    # два одновременных пользователя не превысят max_activations
    res = await session.execute(
        update(Promocode)
        .where(Promocode.id == promo.id, Promocode.activations_count < promo.max_activations)
        .values(activations_count=Promocode.activations_count + 1)
    )
    if res.rowcount != 1:
        await session.rollback()
        return False, "😔 Лимит активаций промокода исчерпан."
    session.add(PromocodeActivation(promocode_id=promo.id, user_id=user.tg_id))
    try:
        if reward_type == "premium_days":
            until = await add_premium_days(session, user, value)
            return True, (
                f"✅ Промокод активирован!\n\n💎 Начислено: <b>+{value} дн. Premium</b>\n"
                f"Premium активен до: <b>{msk(until):%d.%m.%Y %H:%M}</b> МСК"
            )
        await session.execute(
            update(User).where(User.tg_id == user.tg_id).values(paid_searches_left=User.paid_searches_left + value)
        )
        await session.commit()
        await session.refresh(user)
    except IntegrityError:
        # Код отправили дважды подряд: первая активация уже прошла, вторая упёрлась в уникальность
        await session.rollback()
        return False, "⚠️ Вы уже активировали этот промокод."
    return True, f"✅ Промокод активирован!\n\n🔍 Начислено: <b>+{value} поисков</b>"


# ───────────────────────── payments ─────────────────────────


async def add_payment(
    session: AsyncSession, user_id: int, payload: str, amount: int, charge_id: str, currency: str = "XTR"
) -> bool:
    """amount: Stars для XTR, центы для USD. False — платёж уже учтён."""
    if await session.scalar(select(Payment).where(Payment.charge_id == charge_id)):
        return False
    session.add(Payment(user_id=user_id, payload=payload, amount=amount, currency=currency, charge_id=charge_id))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return False
    return True


async def stage_payment(
    session: AsyncSession, user_id: int, payload: str, amount: int, charge_id: str, currency: str = "XTR"
) -> bool:
    """Как add_payment, но БЕЗ commit — его сделает начисление покупки. False — платёж уже учтён."""
    if await session.scalar(select(Payment.id).where(Payment.charge_id == charge_id)):
        return False
    session.add(Payment(user_id=user_id, payload=payload, amount=amount, currency=currency, charge_id=charge_id))
    return True


async def add_crypto_invoice(
    session: AsyncSession, provider: str, invoice_id: str, user_id: int, payload: str, amount_usd: str,
    pay_url: str, ttl_sec: int,
) -> CryptoInvoice:
    now = utcnow()
    inv = CryptoInvoice(
        provider=provider, invoice_id=invoice_id, user_id=user_id, payload=payload, amount_usd=amount_usd,
        pay_url=pay_url, created_at=now, expires_at=now + timedelta(seconds=ttl_sec),
    )
    session.add(inv)
    await session.commit()
    return inv


async def find_open_crypto_invoice(
    session: AsyncSession, user_id: int, provider: str, payload: str, amount_usd: str, min_left_sec: int = 300
) -> CryptoInvoice | None:
    """Неоплаченный счёт на тот же товар, который ещё долго будет действовать, — чтобы не плодить новые."""
    return await session.scalar(
        select(CryptoInvoice)
        .where(
            CryptoInvoice.user_id == user_id,
            CryptoInvoice.provider == provider,
            CryptoInvoice.payload == payload,
            CryptoInvoice.amount_usd == amount_usd,
            CryptoInvoice.status == "active",
            CryptoInvoice.expires_at > utcnow() + timedelta(seconds=min_left_sec),
        )
        .order_by(CryptoInvoice.id.desc())
        .limit(1)
    )


async def get_crypto_invoice(session: AsyncSession, inv_id: int) -> CryptoInvoice | None:
    return await session.get(CryptoInvoice, inv_id)


async def pending_crypto_invoices(session: AsyncSession, grace_sec: int = 600) -> list[CryptoInvoice]:
    """Активные счета, включая недавно истёкшие (оплата могла пройти в последний момент)."""
    return list(
        (
            await session.scalars(
                select(CryptoInvoice).where(
                    CryptoInvoice.status == "active",
                    CryptoInvoice.expires_at > utcnow() - timedelta(seconds=grace_sec),
                )
            )
        ).all()
    )


async def claim_paid_crypto_invoice(session: AsyncSession, inv: CryptoInvoice, cents: int) -> bool:
    """Помечает счёт оплаченным и добавляет платёж — БЕЗ commit: начисление товара коммитит всё разом.

    False — счёт уже обработан другим вызовом. Если начисление упадёт до commit, откатится и статус,
    и следующая проверка попробует снова.
    """
    res = await session.execute(
        update(CryptoInvoice).where(CryptoInvoice.id == inv.id, CryptoInvoice.status == "active").values(status="paid")
    )
    if res.rowcount != 1:
        return False  # UPDATE ничего не изменил — откатывать нечего (rollback устарил бы объекты сессии)
    session.add(
        Payment(user_id=inv.user_id, payload=inv.payload, amount=cents, currency="USD",
                charge_id=f"{inv.provider}:{inv.invoice_id}")
    )
    return True


async def set_crypto_invoice_status(session: AsyncSession, inv_id: int, status: str, only_if: str = "active") -> bool:
    """Атомарно меняет статус. True — именно этот вызов перевёл счёт (защита от двойного начисления)."""
    res = await session.execute(
        update(CryptoInvoice)
        .where(CryptoInvoice.id == inv_id, CryptoInvoice.status == only_if)
        .values(status=status)
    )
    await session.commit()
    return res.rowcount == 1


async def expire_stale_crypto_invoices(session: AsyncSession, grace_sec: int = 600) -> int:
    res = await session.execute(
        update(CryptoInvoice)
        .where(CryptoInvoice.status == "active", CryptoInvoice.expires_at <= utcnow() - timedelta(seconds=grace_sec))
        .values(status="expired")
    )
    await session.commit()
    return res.rowcount


# ───────────────────────── MTProto-аккаунты ─────────────────────────


async def list_mtproto_accounts(session: AsyncSession) -> list[MTProtoAccount]:
    return list((await session.scalars(select(MTProtoAccount).order_by(MTProtoAccount.created_at))).all())


async def save_mtproto_account(session: AsyncSession, name: str, session_string: str) -> None:
    row = await session.get(MTProtoAccount, name)
    if row:
        row.session = session_string
    else:
        session.add(MTProtoAccount(name=name, session=session_string))
    await session.commit()


async def set_mtproto_busy(session: AsyncSession, name: str, until: datetime) -> None:
    await session.execute(update(MTProtoAccount).where(MTProtoAccount.name == name).values(busy_until=until))
    await session.commit()


async def delete_mtproto_account(session: AsyncSession, name: str) -> bool:
    res = await session.execute(delete(MTProtoAccount).where(MTProtoAccount.name == name))
    await session.commit()
    return res.rowcount > 0


async def list_bot_tokens(session: AsyncSession) -> list[BotToken]:
    return list((await session.scalars(select(BotToken).order_by(BotToken.created_at))).all())


async def save_bot_token(session: AsyncSession, token: str) -> bool:
    token = token.strip()
    if not token or await session.get(BotToken, token):
        return False
    session.add(BotToken(token=token))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return False
    return True


async def delete_bot_token(session: AsyncSession, token: str) -> bool:
    res = await session.execute(delete(BotToken).where(BotToken.token == token))
    await session.commit()
    return res.rowcount > 0


# ───────────────────────── battle ─────────────────────────


# Голоса одного пользователя идут по очереди: двойное нажатие не запишет голос в пару дважды
_vote_locks: dict[int, asyncio.Lock] = {}


async def add_battle_vote(session: AsyncSession, user_id: int, winner: str, loser: str) -> bool:
    """Один голос пользователя на пару ников. False — уже голосовал."""
    async with _vote_locks.setdefault(user_id, asyncio.Lock()):
        voted = await session.scalar(
            select(BattleVote.id).where(
                BattleVote.user_id == user_id,
                or_(
                    (BattleVote.winner == winner) & (BattleVote.loser == loser),
                    (BattleVote.winner == loser) & (BattleVote.loser == winner),
                ),
            )
        )
        if voted:
            return False
        session.add(BattleVote(user_id=user_id, winner=winner, loser=loser))
        await session.commit()
        return True


async def battle_pair_stats(session: AsyncSession, a: str, b: str) -> tuple[int, int]:
    async def count(w: str, l: str) -> int:
        return await session.scalar(
            select(func.count()).select_from(BattleVote).where(BattleVote.winner == w, BattleVote.loser == l)
        ) or 0

    return await count(a, b), await count(b, a)


async def battle_top(session: AsyncSession, limit: int = 10) -> list[tuple[str, int]]:
    rows = await session.execute(
        select(BattleVote.winner, func.count().label("c"))
        .group_by(BattleVote.winner)
        .order_by(func.count().desc())
        .limit(limit)
    )
    return [(r[0], r[1]) for r in rows.all()]


# ───────────────────────── stats ─────────────────────────


async def get_stats(session: AsyncSession) -> dict:
    now = utcnow()

    async def count_users(since: datetime | None = None) -> int:
        q = select(func.count()).select_from(User)
        if since:
            q = q.where(User.registered_at >= since)
        return await session.scalar(q) or 0

    return {
        "total": await count_users(),
        "day": await count_users(now - timedelta(days=1)),
        "week": await count_users(now - timedelta(days=7)),
        "month": await count_users(now - timedelta(days=30)),
        "premium": await session.scalar(
            select(func.count()).select_from(User).where(User.premium_until.is_not(None), User.premium_until > now)
        )
        or 0,
        "blocked": await session.scalar(
            select(func.count()).select_from(User).where(User.is_blocked_bot.is_(True))
        )
        or 0,
        "searches": await session.scalar(select(func.count()).select_from(SearchHistory)) or 0,
        "found": await session.scalar(
            select(func.count()).select_from(SearchHistory).where(SearchHistory.status_detail == "free")
        )
        or 0,
        "traps": await session.scalar(
            select(func.count()).select_from(NicknameTrap).where(NicknameTrap.is_active.is_(True))
        )
        or 0,
        "stars": await session.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.currency == "XTR")
        )
        or 0,
        "usd_cents": await session.scalar(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.currency == "USD")
        )
        or 0,
        "payments": await session.scalar(select(func.count()).select_from(Payment)) or 0,
    }


async def all_user_ids(session: AsyncSession) -> list[int]:
    return list(
        (
            await session.scalars(
                select(User.tg_id).where(User.is_banned.is_(False), User.is_blocked_bot.is_(False))
            )
        ).all()
    )


async def mark_blocked(session: AsyncSession, tg_ids: list[int]) -> None:
    if tg_ids:
        await session.execute(update(User).where(User.tg_id.in_(tg_ids)).values(is_blocked_bot=True))
        await session.commit()
