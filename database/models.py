from datetime import datetime, timedelta, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from database.base import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


MSK_OFFSET = timedelta(hours=3)  # Москва: UTC+3 круглый год, без перехода на летнее время


def msk(dt: datetime) -> datetime:
    """В БД время хранится в UTC; пользователям показываем московское."""
    return dt + MSK_OFFSET


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_name: Mapped[str] = mapped_column(String(128), default="")
    lang: Mapped[str] = mapped_column(String(8), default="ru")
    is_tg_premium: Mapped[bool] = mapped_column(Boolean, default=False)
    registered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    is_captcha_passed: Mapped[bool] = mapped_column(Boolean, default=False)
    is_premium: Mapped[bool] = mapped_column(Boolean, default=False)
    premium_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    premium_extended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # когда последний раз продлён
    premium_notified_for: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # premium_until, о котором уже напомнили
    discount_pct: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # скидка на продление Premium
    discount_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    free_searches_left: Mapped[int] = mapped_column(Integer, default=1)
    sponsor_bonus_claimed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    paid_searches_left: Mapped[int] = mapped_column(Integer, default=0)
    total_searches_done: Mapped[int] = mapped_column(Integer, default=0)
    last_search_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Последний вход в бота и этап напоминания о возвращении.
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    inactivity_reminder_stage: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_bonus_claim: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    referrer_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    referrals_count: Mapped[int] = mapped_column(Integer, default=0)
    is_ref_counted: Mapped[bool] = mapped_column(Boolean, default=False)
    ref_counted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Друг задержан как подозрительный (много друзей за минуты) и ждёт решения админа
    ref_hold: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # Решение админа о пригласившем: 1 — доверяем (друзей не задерживаем), -1 — накрутчик
    # (подозрительных друзей отклоняем сами, без уведомлений), 0 — решения не было
    ref_trust: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    is_blocked_bot: Mapped[bool] = mapped_column(Boolean, default=False)


class SearchHistory(Base):
    __tablename__ = "searches_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.tg_id"), index=True)
    username_query: Mapped[str] = mapped_column(String(64), index=True)
    is_available_tg: Mapped[bool] = mapped_column(Boolean, default=False)
    is_available_fragment: Mapped[bool] = mapped_column(Boolean, default=False)
    status_detail: Mapped[str] = mapped_column(String(128), default="")
    is_saved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NicknameTrap(Base):
    __tablename__ = "nickname_traps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.tg_id"), index=True)
    target_username: Mapped[str] = mapped_column(String(64), index=True)
    # Где ловим ник: коды сетей через запятую (tg, yt, x, tt); freed — где уже освободился и мы сообщили
    networks: Mapped[str] = mapped_column(String(32), default="tg", server_default="tg")
    freed: Mapped[str] = mapped_column(String(32), default="", server_default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SponsorChannel(Base):
    __tablename__ = "sponsor_channels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(128))
    channel_id: Mapped[int] = mapped_column(BigInteger)
    invite_link: Mapped[str] = mapped_column(String(256))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Promocode(Base):
    __tablename__ = "promocodes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    reward_type: Mapped[str] = mapped_column(String(16))  # premium_days | searches
    reward_value: Mapped[int] = mapped_column(Integer)
    max_activations: Mapped[int] = mapped_column(Integer, default=100)
    activations_count: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class PromocodeActivation(Base):
    __tablename__ = "promocode_activations"
    __table_args__ = (UniqueConstraint("promocode_id", "user_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    promocode_id: Mapped[int] = mapped_column(Integer, ForeignKey("promocodes.id"))
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.tg_id"))
    activated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.tg_id"), index=True)
    payload: Mapped[str] = mapped_column(String(64))
    amount: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(8), default="XTR")
    charge_id: Mapped[str] = mapped_column(String(256), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CryptoInvoice(Base):
    """Счёт на оплату в долларах через CryptoBot (cb) или xRocket (xr)."""

    __tablename__ = "crypto_invoices"
    __table_args__ = (UniqueConstraint("provider", "invoice_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(8))
    invoice_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.tg_id"), index=True)
    payload: Mapped[str] = mapped_column(String(64))
    amount_usd: Mapped[str] = mapped_column(String(16))
    pay_url: Mapped[str] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)  # active | paid | expired
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class MTProtoAccount(Base):
    """Аккаунт пула проверки ников: сессия Telethon (StringSession) хранится в БД,
    чтобы не пропадать при обновлении бота вместе с папкой sessions/."""

    __tablename__ = "mtproto_accounts"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)  # обычно «79991234567.session»
    session: Mapped[str] = mapped_column(Text)  # полный доступ к аккаунту — не показывать и не логировать
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # До какого момента (UTC) аккаунт во FloodWait или заморожен — чтобы перезапуск бота это не забывал
    busy_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class BotToken(Base):
    """Дополнительный токен Telegram-бота для проверки занятости юзернеймов."""

    __tablename__ = "bot_tokens"

    token: Mapped[str] = mapped_column(String(256), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FreeName(Base):
    """Ручной запас ников, загруженный администратором и перепроверяемый перед выдачей."""

    __tablename__ = "free_names"

    username: Mapped[str] = mapped_column(String(32), primary_key=True)
    length: Mapped[int] = mapped_column(Integer, index=True)
    manual: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    found_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class BattleVote(Base):
    __tablename__ = "battle_votes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    winner: Mapped[str] = mapped_column(String(64), index=True)
    loser: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
