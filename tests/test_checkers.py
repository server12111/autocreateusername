"""Тесты генераторов никнеймов, валидации масок/слов и UI-оформления (без сети)."""



from services.ui_style import EmojiMap, _build_map, button_style, strip_tg_emoji, style_markup
from services.username_checker import (
    generate_from_mask,
    generate_nice,
    is_valid_username,
    normalize,
    validate_mask,
    validate_word,
    word_variants,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def test_normalize():
    assert normalize("@User ") == "User"
    assert normalize("https://t.me/user/") == "user"
    assert normalize("  abc  ") == "abc"


def test_is_valid_username():
    assert is_valid_username("abcde")
    assert is_valid_username("a_b_c1")
    assert not is_valid_username("abcd")          # 4 символа
    assert not is_valid_username("1abcd")          # начинается с цифры
    assert not is_valid_username("ab__cd")         # два подчёркивания
    assert not is_valid_username("abcd_")          # заканчивается на _
    assert not is_valid_username("ab-cd")
    assert is_valid_username("a" * 32)
    assert not is_valid_username("a" * 33)


def test_validate_mask():
    assert validate_mask("CVCVC") is None
    assert validate_mask("neoCVC") is None
    assert validate_mask("CVCV_tg") is None
    assert validate_mask("CVCV*") is None
    assert validate_mask("abcd") is not None       # короче 5
    assert validate_mask("a" * 33) is not None     # длиннее 32
    assert validate_mask("CVCV-") is not None      # недопустимый символ
    assert validate_mask("1CVCV") is not None      # начинается с цифры
    assert validate_mask("CVCD_") is not None      # _ в конце
    assert validate_mask("CV__CV") is not None     # два подчёркивания
    assert validate_mask("abcdE") is not None      # нет подстановок (E — заглавная, но не C/V/D/*)
    assert validate_mask("abcdd") is not None      # нет подстановок — только литералы


def test_generate_from_mask_always_valid():
    for mask in ("CVCVC", "CVCVCD", "neoCVC", "CVCV_tg", "C*D*V", "CVCDD"):
        for _ in range(50):
            name = generate_from_mask(mask)
            assert is_valid_username(name), name
            assert len(name) == len(mask)


def test_generate_nice_valid():
    for length in (5, 6):
        for _ in range(100):
            name = generate_nice(length)
            assert is_valid_username(name), name
            assert len(name) == length


def test_validate_word():
    assert validate_word("crypto") is None
    assert validate_word("a1b2c3") is None
    assert validate_word("крипто") is not None     # кириллица
    assert validate_word("ab") is not None         # короткое
    assert validate_word("1abc") is not None       # с цифры
    assert validate_word("a" * 21) is not None


def test_word_variants():
    out = word_variants("crypto")
    assert "crypto" not in out                     # само слово не в вариантах
    assert len(out) == len(set(out))               # без дублей
    assert all(is_valid_username(n) for n in out)
    assert all(not n.endswith("bot") for n in out)
    assert any(n.startswith("get") for n in out)
    assert any(n.endswith("ly") for n in out)


def test_word_variants_min_word():
    out = word_variants("abc")
    assert out and all(is_valid_username(n) for n in out)


# ───────────────────────── ui_style ─────────────────────────

def test_strip_tg_emoji():
    assert strip_tg_emoji('<tg-emoji emoji-id="123">🔍</tg-emoji>') == "🔍"
    assert strip_tg_emoji("plain") == "plain"
    assert strip_tg_emoji(None) is None


def test_emoji_map_wrap_text():
    emap = EmojiMap({"🔍": "111", "💎": "222", "⚡": "333"})
    assert emap.regex is not None
    text = emap.wrap_text("🔍 <code>💎 не менять</code> обычный ⚡️")
    assert '<tg-emoji emoji-id="111">' in text
    assert "<code>💎 не менять</code>" in text     # внутри code эмодзи не тронут
    assert '<tg-emoji emoji-id="333">' in text     # с VS16 и без — тот же ключ


def test_emoji_map_leading():
    emap = EmojiMap({"🔍": "111"})
    emoji_id, rest = emap.leading("🔍 Поиск")
    assert emoji_id == "111" and rest == "Поиск"
    assert emap.leading("текст без эмодзи") == (None, "текст без эмодзи")


def test_button_style():
    def btn(text, **kw):
        return InlineKeyboardButton(text=text, **kw)
    assert button_style(btn("🗑 Удалить", callback_data="x")) == "danger"
    assert button_style(btn("❌ Отмена", callback_data="x")) == "danger"
    assert button_style(btn("🔍 Поиск", callback_data="menu:search")) == "primary"
    assert button_style(btn("💎 Купить", callback_data="buy:p30")) == "success"
    assert button_style(btn("🚀 Отправить", callback_data="adm:bc:go")) == "success"
    assert button_style(btn("📢 Канал", url="https://t.me/x")) == "primary"
    assert button_style(btn("🆘 Поддержка", url="https://t.me/x")) == "primary"
    assert button_style(btn("🔙 Назад", callback_data="menu:main")) is None
    assert button_style(btn("🏠 Главное меню", callback_data="adm:home")) is None
    assert button_style(btn("✍️ Составить", callback_data="adm:bc")) == "primary"


def test_style_markup_preserves_type():
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔍 Поиск", callback_data="menu:search"),
        InlineKeyboardButton(text="plain", callback_data="x"),
    ]])
    out = style_markup(kb, None, False)
    assert isinstance(out, InlineKeyboardMarkup)
    assert out.inline_keyboard[0][0].text == "🔍 Поиск"  # без emap текст не меняется
    out2 = style_markup(kb, _build_map(""), False)
    assert out2.inline_keyboard[0][1].text == "plain"


def test_build_map_cache():
    m1 = _build_map('{"🔍": "999"}')
    m2 = _build_map('{"🔍": "999"}')
    assert m1 is m2  # кэш по сырому значению
    m3 = _build_map('{"🔍": "998"}')
    assert m3 is not m1
    bad = _build_map("not json{")
    assert bad is not None  # сломанный JSON — встроенный пак всё равно работает
