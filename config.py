from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url

PROJECT_DIR = Path(__file__).resolve().parent
HOST_APP_DIR = Path("/app")
HOST_DATA_DIR = HOST_APP_DIR / "data"
RESERVED_DATA_PREFIXES = (
    "before_import_", "damaged_", "export_tmp_", "import_tmp_", "restore_tmp_", "mtproto_upload_",
    "recovery_payment_",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_DIR / ".env", env_file_encoding="utf-8", extra="ignore",
    )

    BOT_TOKEN: str
    ADMIN_IDS: str = ""
    # Локальная папка данных. На Bothost всегда используется /app/data.
    DATA_DIR: str = "data"
    DATABASE_URL: str = ""  # пусто — SQLite в DATA_DIR/bot.db

    API_ID: int = 0
    API_HASH: str = ""
    SESSIONS_DIR: str = "sessions"

    TGRASS_API_KEY: str = ""
    SNIPER_INTERVAL: int = 120
    HTTP_PROXY: str = ""

    # Баннеры разделов (assets/banners/*.jpg); пусто — без баннеров
    BANNERS_URL: str = "https://raw.githubusercontent.com/server12111/autocreateusername/main/assets/banners"

    # Оплата в долларах: Crypto Pay API (@CryptoBot) и xRocket Pay API
    CRYPTOBOT_TOKEN: str = ""
    XROCKET_TOKEN: str = ""

    @model_validator(mode="after")
    def _defaults_in_data_dir(self) -> "Settings":
        on_host = (
            PROJECT_DIR.is_relative_to(HOST_APP_DIR)
            or Path.cwd() == HOST_APP_DIR
            or (HOST_DATA_DIR.is_absolute() and HOST_DATA_DIR.is_dir())
        )
        data_dir = (HOST_DATA_DIR if on_host else PROJECT_DIR / self.DATA_DIR).resolve()
        self.DATA_DIR = str(data_dir)

        url = make_url(self.DATABASE_URL) if self.DATABASE_URL else URL.create(
            "sqlite+aiosqlite", database=str(data_dir / "bot.db"),
        )
        if url.get_backend_name() == "sqlite":
            if url.database not in (None, "", ":memory:"):
                if url.database.startswith("file:") or url.query.get("uri", "").lower() == "true":
                    raise ValueError("DATABASE_URL должен указывать путь к файлу SQLite без URI-параметров")
                path = ((HOST_APP_DIR if on_host else PROJECT_DIR) / url.database).resolve()
                if path.parent != data_dir:
                    raise ValueError(f"Файл SQLite должен лежать прямо в {data_dir}: {path}")
                if path.name.startswith(RESERVED_DATA_PREFIXES) or path.name == "bot_mtproto.session":
                    raise ValueError(f"Имя {path.name} зарезервировано для служебных файлов")
                self.DATABASE_URL = url.set(database=str(path)).render_as_string(hide_password=False)
                return self
        if on_host:
            raise ValueError(f"DATABASE_URL должен указывать файл SQLite прямо в {data_dir}")
        return self

    @property
    def sqlite_path(self) -> Path | None:
        url = make_url(self.DATABASE_URL)
        if url.get_backend_name() == "sqlite" and url.database not in (None, "", ":memory:"):
            return Path(url.database)
        return None

    @property
    def admin_ids(self) -> set[int]:
        return {int(x) for x in self.ADMIN_IDS.replace(" ", "").split(",") if x}


settings = Settings()

# Тарифы Premium: ключ -> (дни, цена в Stars)
PREMIUM_PLANS = {
    "p1": (1, 25),
    "p3": (3, 50),
    "p10": (10, 160),
    "p30": (30, 299),
    "p90": (90, 650),
}
# Пакеты поисков: ключ -> (кол-во поисков, цена в Stars)
SEARCH_PACKS = {
    "s10": (10, 49),
    "s50": (50, 129),
    "s150": (150, 299),
}
# Цены в долларах для оплаты через CryptoBot / xRocket: ключ товара -> USD
PRICES_USD = {
    "p1": "0.35",
    "p3": "0.65",
    "p10": "1.99",
    "p30": "3.69",
    "p90": "7.99",
    "s10": "0.60",
    "s50": "1.99",
    "s150": "4.99",
}
# Уровни реферальных наград: (кол-во друзей, дни Premium)
REF_TIERS = [(7, 1), (9, 3), (18, 10), (35, 25)]
# Защита от накрутки: друг засчитывается только после стольких поисков, а если у пригласившего
# за REF_BURST_MINUTES минут уже засчитано REF_BURST_COUNT друзей — следующие ждут решения админа
REF_MIN_SEARCHES = 1
REF_BURST_COUNT = 3
REF_BURST_MINUTES = 10


def plan_period(days: int) -> str:
    """Срок тарифа по-человечески: 1 день, 3 дня, 10 дней, 1 месяц, 3 месяца."""
    if days % 30 == 0:
        months = days // 30
        return f"{months} {plural(months, 'месяц', 'месяца', 'месяцев')}"
    return f"{days} {plural(days, 'день', 'дня', 'дней')}"


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


# Значения по умолчанию для таблицы settings
DEFAULT_SETTINGS = {
    "tgrass_api_key": "",
    "tgrass_enabled": "0",
    "botohub_api_key": "",
    "botohub_enabled": "0",
    "start_free_searches": "1",
    "sponsor_bonus": "2",
    "search_cooldown_sec": "20",
    "support_url": "https://t.me/avalnm",
    "battle_enabled": "1",
    "captcha_enabled": "0",
    "renew_discount_pct": "20",
    "premium_daily_limit": "25",  # найденных юзернеймов в сутки (МСК) для Premium; 0 — без лимита
    "acc_interval_sec": "2",  # пауза между запросами одного аккаунта пула (защита от FloodWait)
    "acc_hour_limit": "300",  # запросов в час на аккаунт пула
    "pool_target_5": "500",  # запас готовых 5-буквенных ников
    "pool_target_6": "500",  # запас готовых 6-буквенных ников
    "premium_emoji": "{}",
    "premium_emoji_enabled": "1",
    "button_colors_enabled": "1",
}
