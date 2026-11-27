"""Раздел «🌐 Ник в соцсетях»: проверка ника в Telegram, YouTube, X, TikTok и поиск ника, свободного везде."""

import asyncio
import logging
import math
import time

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from database import crud
from database.models import User
from handlers.search import (
    LIKELY_NOTE,
    _guarded,
    _premium_gate,
    _refund,
    _reserve_search,
    _show_result,
    _tick,
    _trap_select_text,
    _wait_message,
    format_statuses,
    network_statuses,
)
from handlers.sections import safe_edit
from keyboards import inline
from services import social_checker
from services.op_manager import notify_referrer
from services.username_checker import CheckerUnavailable, UsernameChecker, generate_nice, normalize
from texts import SOCIAL_CHECK_PROMPT, SOCIAL_TEXT

log = logging.getLogger(__name__)
router = Router(name="social")

CHECK_COOLDOWN = 5  # сек между проверками ника у одного пользователя (проверка бьёт в 4 сервиса)
FIND_SECONDS = 90  # сколько ищем ник, свободный везде
_last_check: dict[int, float] = {}


class SocialStates(StatesGroup):
    check = State()


def _menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="🔎 Проверить ник", callback_data="soc:check")
    kb.button(text="🎯 Свободный везде", callback_data="soc:find")
    kb.button(text="🪤 Ловушка в соцсетях", callback_data="s:trap")
    kb.button(text="🔙 Главное меню", callback_data="menu:main")
    kb.adjust(2, 1, 1)
    return kb.as_markup()


@router.callback_query(F.data == "menu:social")
async def social_menu(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(None)
    await call.answer()
    await safe_edit(call, SOCIAL_TEXT, _menu_kb(), "social")


# ───────────────────────── Проверка ника ─────────────────────────


@router.callback_query(F.data == "soc:check")
async def social_check_prompt(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(SocialStates.check)
    await safe_edit(call, SOCIAL_CHECK_PROMPT, inline.cancel_kb("menu:social"))


@router.message(SocialStates.check, F.text)
async def social_check_input(message: Message, user: User, state: FSMContext, checker: UsernameChecker) -> None:
    name = normalize(message.text)
    if not any(net.name_re.fullmatch(name) for code, net in social_checker.ALL.items() if code != "ig"):
        await message.answer("⚠️ Некорректный ник. Допустимы латиница, цифры, «_» и «.». Отправьте другой:",
                             reply_markup=inline.cancel_kb("menu:social"))
        return
    left = CHECK_COOLDOWN - (time.monotonic() - _last_check.get(user.tg_id, 0))
    if left > 0:
        await message.answer(f"⏱ Подождите {math.ceil(left)} сек. и отправьте ник ещё раз")
        return
    await _social_report(message, user, state, checker, name)


@router.callback_query(F.data.startswith("soc:of:"))
async def social_of_found(call: CallbackQuery, user: User, state: FSMContext, checker: UsernameChecker) -> None:
    """Кнопка «🌐 Соцсети» под найденным ником: где ещё он свободен."""
    name = call.data.split(":", 2)[2]
    if not isinstance(call.message, Message):
        await call.answer("Сообщение не найдено — проверьте ник через «🔎 Проверить ник»", show_alert=True)
        return
    left = CHECK_COOLDOWN - (time.monotonic() - _last_check.get(user.tg_id, 0))
    if left > 0:
        await call.answer(f"⏱ Подождите {math.ceil(left)} сек", show_alert=True)
        return
    await call.answer()
    await _social_report(call.message, user, state, checker, name)


async def _social_report(target: Message, user: User, state: FSMContext, checker: UsernameChecker, name: str) -> None:
    """Проверяет ник во всех сетях и отправляет отчёт новым сообщением."""
    _last_check[user.tg_id] = time.monotonic()
    wait = await target.answer(f"⏳ Проверяю @{name} в Telegram и соцсетях…")
    statuses = await network_statuses(checker, name)
    catchable = [code for code, (st, _) in statuses.items() if st in ("taken", "unknown")]
    text = f"🌐 <b>@{name}</b>\n\n{format_statuses(name, statuses)}"
    free = [social_checker.ALL[c].title for c, (st, _) in statuses.items() if st == "free"]
    if free:
        text += f"\n\n⚡️ Свободен в: <b>{', '.join(free)}</b> — занимайте, пока не забрали"

    # Данные для ловушки: если пользователь захочет ловить ник там, где он занят
    await state.set_state(None)
    await state.update_data(trap_name=name, trap_catchable=catchable,
                            trap_selected=["tg"] if "tg" in catchable else catchable[:1],
                            trap_text=format_statuses(name, statuses))
    kb = InlineKeyboardBuilder()
    if catchable:
        kb.button(text="🪤 Ловить, где занят", callback_data="soc:trap")
    kb.button(text="🔎 Проверить другой", callback_data="soc:check")
    kb.button(text="🔙 Назад", callback_data="menu:social")
    kb.adjust(1)
    await _show_result(wait, text, reply_markup=kb.as_markup(), disable_web_page_preview=True)


@router.callback_query(F.data == "soc:trap")
async def social_to_trap(call: CallbackQuery, user: User, state: FSMContext) -> None:
    if not await _premium_gate(call, user):
        return
    data = await state.get_data()
    if not data.get("trap_name") or not data.get("trap_catchable"):
        await call.answer("Проверьте ник заново", show_alert=True)
        return
    await call.answer()
    await safe_edit(call, _trap_select_text(data["trap_name"], data["trap_text"]),
                    inline.trap_networks_kb(data["trap_catchable"], data["trap_selected"]))


# ───────────────────────── Ник, свободный везде ─────────────────────────


def _find_text(selected: list[str]) -> str:
    where = ", ".join(f"{social_checker.icon(c)} {social_checker.ALL[c].title}" for c in inline.FIND_NETWORKS
                      if c in selected) or "—"
    return (
        "🎯 <b>НИК, СВОБОДНЫЙ ВЕЗДЕ</b>\n\n"
        "Отметьте, где ник должен быть свободен — бот найдёт красивый ник из 6 букв, "
        "свободный во всех отмеченных сетях\n\n"
        f"Сейчас: {where}"
    )


async def _find_selection(state: FSMContext) -> list[str]:
    selected = (await state.get_data()).get("find_nets")
    return list(inline.FIND_NETWORKS) if selected is None else selected


@router.callback_query(F.data == "soc:find")
async def social_find(call: CallbackQuery, user: User, state: FSMContext) -> None:
    if not await _premium_gate(call, user):
        return
    selected = await _find_selection(state)
    await call.answer()
    await safe_edit(call, _find_text(selected), inline.find_networks_kb(selected))


@router.callback_query(F.data.startswith("soc:fnet:"))
async def social_find_toggle(call: CallbackQuery, state: FSMContext) -> None:
    code = call.data.split(":", 2)[2]
    if code not in inline.FIND_NETWORKS:
        await call.answer()
        return
    selected = await _find_selection(state)
    selected = [c for c in selected if c != code] if code in selected else selected + [code]
    await state.update_data(find_nets=selected)
    await call.answer()
    await safe_edit(call, _find_text(selected), inline.find_networks_kb(selected))


@router.callback_query(F.data == "soc:fgo")
async def social_find_go(
    call: CallbackQuery, session: AsyncSession, user: User, state: FSMContext, checker: UsernameChecker
) -> None:
    if not await _premium_gate(call, user):
        return
    selected = await _find_selection(state)
    if not selected:
        await call.answer("Отметьте хотя бы одну сеть", show_alert=True)
        return
    # Premium в пределах дневного лимита — бесплатно; сверх лимита — за купленный поиск, если он есть
    source = await _reserve_search(call, session, user)
    if not source:
        return
    await _guarded(call, user, _find_everywhere(call, session, user, checker, selected, source))


async def _find_everywhere(
    call: CallbackQuery, session: AsyncSession, user: User, checker: UsernameChecker, selected: list[str],
    source: str = "premium",
) -> None:
    order = [c for c in inline.FIND_NETWORKS if c in selected]
    titles = ", ".join(social_checker.ALL[c].title for c in order)
    wait_text = f"⏳ <b>Ищу ник, свободный в: {titles}</b>\n\nГенерирую варианты и проверяю их…"
    try:
        msg = await _wait_message(call, wait_text)
    except Exception:
        log.exception("Не удалось показать сообщение поиска")
        await _refund(session, user, source)
        return
    ticker = asyncio.create_task(_tick(msg, wait_text))
    socials = [c for c in order if c != "tg"]
    found, likely = None, False
    try:
        seen = await crud.recently_checked_by_user(session, user.tg_id, since_hours=24 * 7)
        deadline = time.monotonic() + FIND_SECONDS
        while not found and time.monotonic() < deadline:
            batch = []
            tries = 0
            while len(batch) < 12 and tries < 500:  # страховка от бесконечного цикла генерации
                tries += 1
                n = generate_nice(6)
                if n not in seen:
                    seen.add(n)
                    batch.append(n)
            # Сначала дешёвые проверки соцсетей, Telegram (лимиты аккаунтов) — только для прошедших
            candidates = await social_checker.free_everywhere(batch, socials) if socials else batch
            for name in candidates:
                if "tg" not in order:
                    found = name
                    break
                res = await checker.check(name)
                if res.is_free or res.is_likely:  # «вероятно» — когда аккаунты во FloodWait
                    found, likely = name, res.is_likely
                    break
    except CheckerUnavailable:
        found = None
    except Exception:
        log.exception("Ошибка поиска ника во всех соцсетях")
        found = None
    finally:
        ticker.cancel()

    kb = InlineKeyboardBuilder()
    if not found:
        await _refund(session, user, source)
        kb.button(text="🔄 Попробовать ещё", callback_data="soc:fgo")
        kb.button(text="⚙️ Выбрать сети", callback_data="soc:find")
        kb.button(text="🔙 Назад", callback_data="menu:social")
        kb.adjust(1)
        await _show_result(
            msg,
            f"😔 За полторы минуты не нашлось ника, свободного сразу в: {titles}.\n\n"
            "Попробуйте ещё раз или снимите галочку с какой-нибудь сети",
            reply_markup=kb.as_markup(),
        )
        return

    # Без Telegram ник может быть занят там — пишем отдельным статусом, чтобы не портить статистику Telegram
    status = "free" if "tg" in order else "social"
    row = await crud.add_search(session, user.tg_id, found, "tg" in order, True, status)
    user.total_searches_done += 1
    await session.commit()
    try:
        await notify_referrer(call.bot, session, user)
    except Exception:
        log.exception("Не удалось засчитать реферала")  # результат поиска важнее — показываем дальше
    statuses = {c: ("free", social_checker.STATUS_MARK["free"]) for c in order}
    if likely:
        statuses["tg"] = ("unknown", "🟡 вероятно свободен")
    kb.button(text="🔄 Найти ещё", callback_data="soc:fgo")
    kb.button(text="📁 В мои находки", callback_data=f"s:save:{row.id}")
    kb.button(text="⚙️ Выбрать сети", callback_data="soc:find")
    kb.button(text="🔙 Назад", callback_data="menu:social")
    kb.adjust(2, 1, 1)
    await _show_result(
        msg,
        f"🎉 <b>@{found}</b> свободен в: {titles}!\n\n{format_statuses(found, statuses)}\n\n"
        "⚡️ Занимайте скорее, пока не забрали" + (LIKELY_NOTE if likely else ""),
        reply_markup=kb.as_markup(),
        disable_web_page_preview=True,
    )


