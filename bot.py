from __future__ import annotations

import asyncio
from contextlib import suppress
import html
import math
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import json
import re
from urllib.parse import quote

from aiohttp import web

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ChatJoinRequest,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from dotenv import load_dotenv

from db import (
    add_anxiety_log,
    add_health_medication,
    add_med,
    add_therapy_message,
    build_audit_payload_hash,
    build_profile_summary,
    claim_crisis,
    complete_therapy_homework,
    clear_therapy_history,
    clear_therapy_memory,
    count_completed,
    count_paid_users,
    count_therapy_messages,
    count_users,
    create_crisis,
    create_med_reminder_event,
    create_payment,
    create_therapy_homework,
    delete_med,
    delete_health_diary_data,
    dismiss_therapy_homework,
    extend_subscription,
    get_all_user_ids,
    get_active_therapy_homework,
    get_anxiety_stats,
    get_active_health_medications,
    get_books_chat_members_to_remove,
    get_completed_user_ids,
    get_crisis,
    get_first_anxiety_log_date,
    get_med,
    get_med_reminder_event,
    get_meds,
    get_meds_for_time,
    get_meds_with_reminders,
    get_health_medication,
    get_health_weekly_summary_users,
    get_pending_therapy_homework_followups,
    get_payment_by_invoice,
    get_pending_payments,
    get_recent_med_reminder_events,
    get_recent_therapy_messages,
    get_referral_stats,
    get_referrer_id,
    get_therapy_homework,
    has_seen_start_disclaimer,
    log_audit_event,
    get_subscription_until,
    get_therapy_memory,
    get_user_timezone,
    get_user,
    get_user_pending_payment,
    get_weekly_health_report_data,
    has_health_consent,
    has_weekly_report_sent,
    increment_referral_count,
    init_db,
    is_30d_summary_sent,
    is_questionnaire_completed,
    is_referral_bonus_paid,
    is_subscribed,
    mark_30d_summary_sent,
    mark_books_chat_member_joined,
    mark_books_chat_member_removed,
    mark_med_reminder_status,
    mark_start_disclaimer_sent,
    mark_referral_bonus_paid,
    mark_therapy_homework_followup_sent,
    record_weekly_report,
    save_questionnaire,
    save_therapy_feedback,
    save_therapy_homework,
    save_webhook_event,
    set_user_timezone,
    set_med_reminder_message,
    set_crisis_message,
    set_health_consent,
    set_referrer_if_unset,
    set_weekly_summary_enabled,
    skip_therapy_homework,
    update_med_field,
    update_payment_status,
    upsert_health_anxiety,
    upsert_health_medication_log,
    upsert_symptom_log,
    upsert_therapy_memory,
    upsert_user,
)
import ai
from health_report import build_weekly_pdf, weekly_data_has_entries
import lava

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан. Заполни .env по образцу .env.example")

# Resolved at startup from the channel's creator (see init_admin_id()).
# Optional override via ADMIN_CHAT_ID env var for local testing.
ADMIN_ID: int = 0
ADMIN_ID_OVERRIDE = int(os.getenv("ADMIN_CHAT_ID") or "0")

# Optional separate admin bot. If set, all admin alerts and the broadcast UI
# move to this bot, leaving the main bot focused on end users.
ADMIN_BOT_TOKEN = os.getenv("ADMIN_BOT_TOKEN") or None
admin_bot: "Bot | None" = None
main_bot: "Bot | None" = None

# Optional managers' group chat. If set, actionable alerts go there with
# a "🆘 Взять" claim button instead of admin's DM.
_managers_chat_env = os.getenv("MANAGERS_CHAT_ID") or "0"
try:
    MANAGERS_CHAT_ID = int(_managers_chat_env)
except ValueError:
    MANAGERS_CHAT_ID = 0


def is_admin(user_id: int) -> bool:
    return ADMIN_ID > 0 and user_id == ADMIN_ID


def claim_keyboard(crisis_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🆘 Взять", callback_data=f"claim:{crisis_id}")],
        ]
    )


async def notify_admin(text: str, kind: str = "general", user_id: Optional[int] = None) -> None:
    """Route an actionable alert.

    If MANAGERS_CHAT_ID is set and we have admin_bot — post to managers' chat
    with a claim button. Also mirror the same alert to admin's DM so important
    events are visible in both places.
    """
    if MANAGERS_CHAT_ID and admin_bot is not None:
        crisis_id = create_crisis(user_id=user_id, kind=kind, payload=text)
        try:
            msg = await admin_bot.send_message(
                chat_id=MANAGERS_CHAT_ID,
                text=text,
                reply_markup=claim_keyboard(crisis_id),
            )
            set_crisis_message(crisis_id, MANAGERS_CHAT_ID, msg.message_id)
        except Exception as exc:
            logging.warning(
                "Failed to post to managers chat %s: %s",
                MANAGERS_CHAT_ID, exc,
            )

    if ADMIN_ID <= 0:
        return
    target = admin_bot or main_bot
    if target is None:
        return
    try:
        await target.send_message(ADMIN_ID, text)
    except Exception as exc:
        logging.warning("notify_admin DM failed via primary: %s", exc)
        if target is admin_bot and main_bot is not None:
            try:
                await main_bot.send_message(ADMIN_ID, text)
            except Exception as exc2:
                logging.warning("notify_admin DM fallback failed: %s", exc2)


async def notify_team(text: str) -> None:
    """Send a non-crisis support/proposal message to both team chat and admin DM."""
    if MANAGERS_CHAT_ID and admin_bot is not None:
        try:
            await admin_bot.send_message(chat_id=MANAGERS_CHAT_ID, text=text)
        except Exception as exc:
            logging.warning(
                "Failed to post team message to managers chat %s: %s",
                MANAGERS_CHAT_ID,
                exc,
            )

    if ADMIN_ID <= 0:
        return
    target = admin_bot or main_bot
    if target is None:
        return
    try:
        await target.send_message(ADMIN_ID, text)
    except Exception as exc:
        logging.warning("notify_team DM failed via primary: %s", exc)
        if target is admin_bot and main_bot is not None:
            try:
                await main_bot.send_message(ADMIN_ID, text)
            except Exception as exc2:
                logging.warning("notify_team DM fallback failed: %s", exc2)

BASE_DIR = Path(__file__).parent
WELCOME_IMAGE = BASE_DIR / "assets" / "welcome.png"
MENU_IMAGE = "assets/menu.png"
PHARMA_IMAGE = "assets/pharma.png"

CHANNEL_USERNAME = "@cozymind_russia"
BOOKS_CHAT_ID = int(os.getenv("BOOKS_CHAT_ID", "-1003993657418"))
BOOKS_CHAT_REF = os.getenv("BOOKS_CHAT_REF", "3993657418").strip() or "3993657418"
BOOKS_CHAT_JOIN_URL = os.getenv("BOOKS_CHAT_JOIN_URL", "").strip()

# Referral program: bonus for the inviter when invitee makes their first paid purchase.
REFERRAL_BONUS_DAYS = 7

# Cached bot username for building referral links (resolved on first use).
_bot_username_cache: Optional[str] = None
_books_join_link_cache: Optional[str] = None


async def get_bot_username(bot: Bot) -> str:
    global _bot_username_cache
    if _bot_username_cache is None:
        try:
            me = await bot.get_me()
            _bot_username_cache = me.username or ""
        except Exception as exc:
            logging.warning("Failed to fetch bot username: %s", exc)
            _bot_username_cache = ""
    return _bot_username_cache or ""
CHANNEL_URL = "https://t.me/cozymind_russia"

# ===== Texts =====

GATE_TEXT = (
    "<b>Привет!</b>\n\n"
    "Чтобы продолжить, подпишись на наш канал и нажми кнопку "
    "<b>«✅ Подписан»</b>."
)

NOT_SUBSCRIBED_ALERT = (
    "Ты ещё не подписан на канал. Подпишись и нажми «Подписан» снова."
)

WELCOME_TEXT = (
    "<b>Добро пожаловать в CozyMind!\n\n"
    "Этот проект создан для людей с невротическими и психическими "
    "расстройствами, у которых нет финансовой возможности пользоваться "
    "услугами психотерапевта.\n\n"
    "В нашего бота внедрён ИИ-ассистент, знания и подход которого "
    "основаны на методах КПТ и ACT-терапии.\n\n"
    "Также в боте есть библиотека с книгами, имеющими научную "
    "квалификацию. Они распределены по категориям и содержат множество "
    "рабочих техник самопомощи, а также реальные истории людей, которые "
    "делятся опытом восстановления после психических расстройств.\n\n"
    "Контролируйте уровень тревоги с помощью трекера в боте.\n\n"
    "Обязательно ознакомьтесь с инструкцией, чтобы у вас не возникало "
    "проблем при использовании.\n\n"
    "Важно! Этот бот не заменяет психотерапевта, но может стать полезным "
    "инструментом для самопомощи.</b>"
)

START_DISCLAIMER_TEXT = (
    "<b>Согласие на использование CozyMind</b>\n\n"
    "Используя CozyMind, ты понимаешь, что это инструмент самопомощи, "
    "а не медицинская или психотерапевтическая услуга. Если ты можешь "
    "навредить себе или кому-то, чувствуешь угрозу жизни или резкое "
    "ухудшение состояния — обратись в экстренные службы прямо сейчас."
)

THERAPY_INTRO = (
    "<b>🧠 Cozy — твой AI-психотерапевт</b>\n\n"
    "Привет! Меня зовут <b>Cozy</b>. Я работаю в подходе "
    "<b>КПТ</b> (когнитивно-поведенческая терапия) и <b>ACT</b> "
    "(терапия принятия и обязательств).\n\n"
    "<i>⚠️ Я не заменяю живого терапевта, но я отличный инструмент "
    "для самопомощи между визитами или когда нет возможности к специалисту.</i>\n\n"
    "Когда нажмёшь кнопку ниже — пиши мне о чём угодно: что тревожит, "
    "что было сегодня, какие мысли крутятся в голове. "
    "Я задаю уточняющие вопросы, помогаю заметить искажения мышления "
    "и предлагаю простые техники."
)

THERAPY_DISORDER_TEXT = (
    "<b>🧠 С чем хочешь поработать сейчас?</b>\n\n"
    "Выбери состояние, которое сейчас ближе всего к твоему запросу. "
    "Это поможет Cozy точнее держать фокус в сессии."
)

THERAPY_HISTORY_HINT = (
    "\n\n<i>💡 У нас уже есть история общения. Хочешь продолжить — нажми «✨ Продолжить сессию». "
    "Хочешь начать с чистого листа — «🆕 Очистить историю».</i>"
)
THERAPY_HOMEWORK_HINT = (
    "\n\n<i>📌 У тебя есть сохранённая домашка. Можешь открыть её перед новой сессией.</i>"
)

THERAPY_THINKING = "💭 <i>Cozy думает...</i>"
THERAPY_WRAPUP_THINKING = "📝 <i>Cozy собирает короткий итог сессии...</i>"

THERAPY_NOT_TEXT = (
    "Пока я понимаю только текстовые сообщения. "
    "Опиши словами что чувствуешь — постараюсь помочь."
)

THERAPY_AI_DOWN = (
    "⚠️ AI временно недоступен. Попробуй через минуту или напиши в @cozymind_support."
)

THERAPY_NOT_CONFIGURED = (
    "<b>🔧 AI ещё подключается</b>\n\n"
    "Раздел в стадии настройки — скоро Cozy сможет с тобой говорить.\n"
    "Пока можешь воспользоваться другими разделами или запиши уровень тревоги."
)

PHARMA_HEADER = "<b>💊 Медикаментозная терапия</b>"

PHARMA_PROMPT_NAME = (
    "<b>💊 Добавление препарата</b>\n\nВведи название препарата:"
)
PHARMA_PROMPT_DOSE = "Введи дозировку (например: 50 мг, 25 мг утром):"
PHARMA_PROMPT_START_DATE = "Введи дату начала приёма (ДД.ММ.ГГГГ):"
PHARMA_PROMPT_EFFECT = (
    "Опиши эффект препарата (или напиши «пока не оценил», если рано судить):"
)
PHARMA_PROMPT_REMINDERS = (
    "<b>🔔 Напоминания о приёме</b>\n\n"
    "Во сколько напоминать тебе принимать препарат?\n\n"
    "Введи время в формате <b>ЧЧ:ММ</b>.\n"
    "Если несколько раз в день — через запятую:\n"
    "<code>08:00, 20:00</code>\n\n"
    "Время считается по выбранному часовому поясу в разделе <b>💊 Фарма</b>.\n\n"
    "Или нажми кнопку ниже, если напоминания не нужны."
)
PHARMA_EDIT_PROMPTS = {
    "name": "Введи новое название препарата:",
    "dose": "Введи новую дозировку:",
    "start_date": "Введи новую дату начала (ДД.ММ.ГГГГ):",
    "effect": "Введи новую оценку эффекта:",
    "reminder_times": (
        "Введи новое время напоминаний в формате <b>ЧЧ:ММ</b>.\n"
        "Несколько — через запятую: <code>08:00, 20:00</code>\n"
        "Время считается по выбранному часовому поясу.\n\n"
        "Чтобы убрать напоминания — введи <b>off</b> или <b>выкл</b>."
    ),
}
PHARMA_FIELD_LABELS = {
    "name": "Препарат",
    "dose": "Дозировка",
    "start_date": "Начало приёма",
    "effect": "Эффект",
    "reminder_times": "Напоминания",
}

HEALTH_DIARY_HEADER = "<b>📘 Дневник здоровья</b>"
HEALTH_CONSENT_TEXT = (
    "<b>Согласие на обработку чувствительных данных</b>\n\n"
    "Дневник здоровья хранит ваши самозаписи: уровень тревоги, симптомы, "
    "препараты, дозировки и пропуски приёма. Эти данные могут относиться "
    "к чувствительной информации о здоровье.\n\n"
    "CozyMind не является медицинским сервисом, не ставит диагнозы, "
    "не назначает лечение и не даёт рекомендаций по препаратам.\n\n"
    "Продолжая, вы соглашаетесь на сохранение этих данных для ведения "
    "дневника и формирования еженедельных сводок."
)
HEALTH_MENU_TEXT = (
    f"{HEALTH_DIARY_HEADER}\n\n"
    "Здесь можно вести самозаписи по тревоге, симптомам и препаратам, "
    "а потом получать аккуратную сводку за неделю.\n\n"
    "<i>CozyMind не делает медицинских выводов и не даёт рекомендаций "
    "по лечению или дозировкам.</i>"
)
HEALTH_ANXIETY_PROMPT = (
    "Оцени уровень тревоги за сегодня по шкале от 0 до 10."
)
HEALTH_SYMPTOM_LEVEL_PROMPT = (
    "Оцени выраженность симптомов за сегодня по шкале от 0 до 10.\n\n"
    "0 — симптомов нет\n"
    "10 — максимально выражены"
)
HEALTH_SYMPTOM_TEXT_PROMPT = (
    "Опиши симптомы своими словами.\n\n"
    "Например:\n"
    "— дереализация\n"
    "— головокружение\n"
    "— давление в груди\n"
    "— навязчивые мысли\n"
    "— напряжение в теле\n"
    "— слабость\n"
    "— тошнота\n"
    "— проблемы со сном"
)
HEALTH_MEDICATIONS_TEXT = (
    "<b>💊 Препараты</b>\n\n"
    "Здесь можно записывать препараты и отмечать сам факт приёма или "
    "пропуска для недельной сводки.\n\n"
    "<i>Бот не проверяет дозировки и не подсказывает, менять ли препарат "
    "или схему приёма.</i>"
)
HEALTH_MED_NAME_PROMPT = "Напиши название препарата."
HEALTH_MED_DOSAGE_PROMPT = "Напиши дозировку. Например: 50 мг утром."
HEALTH_WEEKLY_NO_DATA_TEXT = (
    "За эту неделю пока нет данных для сводки. Заполняй дневник здоровья, "
    "и я соберу отчёт на следующей неделе."
)
HEALTH_DELETE_CONFIRM_TEXT = (
    "Вы уверены? Это удалит все записи дневника здоровья, симптомы, "
    "препараты и историю приёма. Действие нельзя отменить."
)

THERAPY_HOMEWORK_STEP_RE = re.compile(
    r"<b>Шаг до следующего раза:</b>\s*(.+?)(?:\n\s*\n|$)",
    re.IGNORECASE | re.DOTALL,
)
HTML_TAG_RE = re.compile(r"<[^>]+>")
TYPING_ACTION_INTERVAL = 4.0

# H:M / HH:MM (24-hour). Forgiving: '8:00' → '08:00', '8:5' → '08:05'.
import re as _re
_TIME_RE = _re.compile(r"^(\d{1,2}):(\d{1,2})$")


def parse_reminder_times(text: str) -> Optional[list[str]]:
    """Parse '08:00, 20:00' → ['08:00', '20:00'].

    Forgiving: accepts '8:00' / '8:5' and normalizes to HH:MM.
    Returns None if any token is invalid. Deduplicates and sorts.
    """
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        return None
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        m = _TIME_RE.match(p)
        if not m:
            return None
        try:
            h = int(m.group(1))
            mn = int(m.group(2))
        except ValueError:
            return None
        if not (0 <= h <= 23 and 0 <= mn <= 59):
            return None
        normalized = f"{h:02d}:{mn:02d}"
        if normalized not in seen:
            out.append(normalized)
            seen.add(normalized)
    out.sort()
    return out


def format_reminder_times(stored: Optional[str]) -> str:
    """Render '08:00,20:00' → '08:00, 20:00'. Empty/None → '🔕 не настроены'."""
    if not stored:
        return "🔕 не настроены"
    times = [t.strip() for t in stored.split(",") if t.strip()]
    return "🔔 " + ", ".join(times) if times else "🔕 не настроены"


REMINDER_STATUS_LABELS = {
    "pending": "⏳ ждёт отметки",
    "taken": "✅ принято",
    "skipped": "⏭ пропущено",
}


def format_reminder_event_time(scheduled_for: str) -> str:
    raw = (scheduled_for or "").strip()
    if not raw:
        return "—"
    try:
        dt = datetime.strptime(raw, "%Y-%m-%d %H:%M")
        return dt.strftime("%d.%m %H:%M")
    except ValueError:
        return raw


def render_recent_med_events(med_id: int, limit: int = 4) -> str:
    events = get_recent_med_reminder_events(med_id, limit=limit)
    if not events:
        return ""
    lines = ["", "<b>Последние отметки:</b>"]
    for event in events:
        when = format_reminder_event_time(event.get("scheduled_for") or "")
        status = REMINDER_STATUS_LABELS.get(event.get("status") or "", "—")
        lines.append(f"• {when} — {status}")
    return "\n".join(lines)


def timezone_label(timezone: str) -> str:
    return TIMEZONE_LABELS.get(timezone, "Москва (UTC+3)")


def pharma_timezone_text(user_id: int) -> str:
    timezone = get_user_timezone(user_id)
    return (
        "<b>🕒 Часовой пояс напоминаний</b>\n\n"
        f"Сейчас выбран: <b>{timezone_label(timezone)}</b>\n\n"
        "Напоминания о препаратах будут приходить по этому часовому поясу."
    )


def resolve_user_timezone(timezone: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone)
    except Exception:
        return ZoneInfo("Europe/Moscow")

EMERGENCY_TEXT = (
    "<b>🆘 СРОЧНАЯ ПОМОЩЬ</b>\n\n"
    "Если вы переживаете тяжёлый момент в жизни и вас преследуют навязчивые "
    "мысли о суициде или самоповреждении, то <b>НЕЗАМЕДЛИТЕЛЬНО</b> обратитесь:\n\n"
    "📞 <b>8 800 2000 122</b> — Единый общероссийский телефон доверия "
    "для детей, подростков и их родителей\n\n"
    "📞 <b>112</b> — Служба спасения\n\n"
    "Теперь быстро сообщите мне — собираетесь ли вы себе навредить?\n\n"
    "<i>⚠️ Не используйте эту кнопку ради забавы, она создана только для "
    "экстренных случаев!</i>"
)

EMERGENCY_RECOMMENDATIONS_TEXT = (
    "Не беспокойтесь! Я уже передал саппортам нашего проекта о вашем намерении. "
    "Скоро с вами свяжутся и окажут моральную поддержку, а также объяснят вам "
    "дальнейшие действия.\n\n"
    "<b>Прямо сейчас</b> — не оставайся один, позвони другу или выйди на улицу, "
    "постарайся огородить себя от колющих/режущих предметов и медикаментов, "
    "которые могут вызвать тяжёлое отравление.\n\n"
    "Если нету возможности выполнить мои просьбы, то <b>ЗВОНИ В 112</b>.\n\n"
    "Напиши мне пожалуйста, ты можешь придерживаться моих рекомендаций?"
)

EMERGENCY_AI_PLACEHOLDER_TEXT = (
    "Хорошо, я рядом. Расскажи, что сейчас происходит — что ты чувствуешь, "
    "что произошло сегодня?\n\n"
    "<i>⚠️ AI-поддержка ещё не подключена (нужен OpenAI API-ключ). "
    "Пока не оставайся один. Если станет хуже — звони:</i>\n"
    "📞 <b>112</b>\n"
    "📞 <b>8 800 2000 122</b>"
)

CRISIS_SESSION_INTRO = (
    "<b>🫂 Я рядом</b>\n\n"
    "Сейчас не нужно решать всё сразу. Давай сфокусируемся только на ближайших минутах и на том, "
    "как помочь тебе остаться в безопасности.\n\n"
    "Если вдруг станет опасно и ты почувствуешь, что можешь навредить себе прямо сейчас — "
    "<b>сразу звони 112</b> или <b>8 800 2000 122</b> и позови живого человека рядом."
)

CRISIS_THINKING = "💭 <i>Cozy рядом и думает, как помочь прямо сейчас...</i>"

CRISIS_NOT_TEXT = (
    "Сейчас я понимаю только текст. Напиши коротко, что происходит прямо сейчас, и будем идти по шагам."
)

CRISIS_AI_DOWN = (
    "⚠️ AI-поддержка временно недоступна.\n\n"
    "Пожалуйста, не оставайся один. Если риск высокий — звони <b>112</b> или "
    "<b>8 800 2000 122</b> прямо сейчас."
)

CRISIS_HOTLINES_TEXT = (
    "<b>🆘 Важные номера прямо сейчас</b>\n\n"
    "📞 <b>112</b> — служба спасения\n"
    "📞 <b>8 800 2000 122</b> — единый общероссийский телефон доверия\n"
    "📞 <b>8 (495) 989-50-50</b> — Москва, круглосуточно\n\n"
    "<i>Если рядом есть человек, которому ты доверяешь — лучше позови его прямо сейчас и не оставайся один.</i>"
)

EMERGENCY_CANNOT_FOLLOW_TEXT = (
    "Понимаю, тебе сейчас очень тяжело.\n\n"
    "<b>СЕЙЧАС позвони:</b>\n"
    "📞 <b>112</b> — Служба спасения\n"
    "📞 <b>8 800 2000 122</b> — Телефон доверия\n\n"
    "Они помогут. Они работают круглосуточно.\n\n"
    "Не оставайся один — открой дверь близкому, выйди на улицу, найди людей рядом.\n\n"
    "<i>Я уже передал нашим саппортам, что тебе нужна срочная помощь — "
    "с тобой скоро свяжутся.</i>"
)

DIAGNOSIS_TEXT = (
    "<b>📋 Диагноз</b>\n\n"
    "<i>Раздел в разработке.</i>"
)

LIBRARY_TEXT = (
    "<b>📚 Библиотека</b>\n\n"
    "Рады видеть вас в нашей библиотеке! Здесь собрано множество зарубежных книг "
    "о различных психических расстройствах и техник психотерапии с научной "
    "квалификацией, переведенных на русский язык.\n\n"
    "Сначала открой доступ в книжный чат, а затем выбирай нужную категорию ниже."
)

ASK_PSYCHIATRIST_TEXT = (
    "<b>🩺 Задать вопрос психиатру</b>\n\n"
    "Отправьте свой вопрос одним сообщением.\n\n"
    "<b>Важно!</b> Укажите имя, возраст, ваш пол, рост/вес, город проживания, "
    "хронические заболевания, диагнозы психических заболеваний (если есть), "
    "приём медицинских препаратов с дозировкой (если есть), пройденные обследования.\n\n"
    "Врач-специалист ответит на ваш вопрос в ближайшее время. Наберитесь "
    "немного терпения!"
)

ASK_PSY_PROMPT = (
    "Напиши свой вопрос <b>одним сообщением</b>. Я передам его врачу-специалисту."
)

ASK_PSY_SENT = (
    "✅ Спасибо! Твой вопрос передан врачу-специалисту.\n\n"
    "Ответ придёт сюда, в этот бот. Наберись немного терпения 🙏"
)

BOOK_PSYCHIATRIST_TEXT = (
    "<b>📝 Запись к психиатру</b>\n\n"
    "Тут вы можете записаться на онлайн приём к психиатрам, которые были "
    "проверены и одобрены нашей администрацией.\n\n"
    "Также если вас интересует очный приём — заполните форму, а наши сотрудники "
    "подберут лучшего врача поблизости и сообщат вам!"
)

BOOK_PSY_ONLINE_TEXT = (
    "<b>💻 Онлайн приём</b>\n\n"
    "Выберите психиатра из списка ниже. После выбора откроется карточка с "
    "фотографией, описанием и прямым контактом для записи."
)

BOOK_PSY_OFFLINE_PROMPT_CITY = "Укажите ваш <b>город</b>:"
BOOK_PSY_OFFLINE_PROMPT_AGE = "Укажите ваш <b>возраст</b>:"
BOOK_PSY_OFFLINE_PROMPT_DESC = "Опишите, что вас беспокоит:"
BOOK_PSY_OFFLINE_DONE = (
    "✅ Заявка на очный приём отправлена. Наш специалист свяжется с вами в ближайшее время."
)

BOOK_PSY_DOCTORS = {
    "valentina_yastrebova": {
        "name": "Валентина Владимировна Ястребова",
        "photo": "assets/psychiatrists/valentina_yastrebova.jpg",
        "booking_url": "https://t.me/yavalenti",
        "booking_contact": "@yavalenti",
        "caption": (
            "<b>Валентина Владимировна Ястребова</b>\n"
            "<i>Врач-психиатр, геронтопсихиатр</i>\n\n"
            "Работает в центре ментального здоровья «Эмпатия».\n\n"
            "<b>С чем помогает:</b>\n"
            "• тревожные и невротические расстройства\n"
            "• нарушения сна\n"
            "• фобии\n"
            "• панические атаки\n"
            "• ОКР\n"
            "• генерализованная тревога\n"
            "• ПТСР\n"
            "• пограничное расстройство личности\n"
            "• другие психические состояния\n\n"
            "Также ведёт <b>подростковый приём</b>.\n\n"
            "<b>Стоимость:</b> очный и дистанционный приём до 60 минут — <b>8000 ₽</b>.\n\n"
            "<b>Запись:</b> @yavalenti"
        ),
    },
    "tatyana_udovikina": {
        "name": "Татьяна Валерьевна Удовикина",
        "photo": "assets/psychiatrists/tatyana_udovikina.jpg",
        "booking_url": "https://empathycenter.ru/staff/psychiatrists/udovikina-tatyana-valerevna/",
        "booking_contact": "Сайт центра «Эмпатия»",
        "caption": (
            "<b>Татьяна Валерьевна Удовикина</b>\n"
            "<i>Врач-психиатр, психотерапевт, геронтопсихиатр, КПТ-терапевт</i>\n\n"
            "Практикующий российский специалист со стажем <b>более 15 лет</b> "
            "(в медицине с 2011 года).\n\n"
            "<b>Формат приёма:</b>\n"
            "• очно в Москве\n"
            "• дистанционные онлайн-консультации\n\n"
            "<b>Запись:</b> через сайт центра «Эмпатия»."
        ),
    },
    "polina_kassaeva": {
        "name": "Полина Андреевна Кассаева",
        "photo": "assets/psychiatrists/polina_kassaeva.jpg",
        "booking_url": "https://prodoctorov.ru/moskva/vrach/1176957-kassaeva/",
        "booking_contact": "Профиль на ПроДокторов",
        "caption": (
            "<b>Полина Андреевна Кассаева</b>\n"
            "<i>Врач-психиатр, психотерапевт</i>\n\n"
            "Принимает в Москве и специализируется на "
            "<b>доказательной психиатрии</b>.\n\n"
            "Ведёт приём в центре «Эмпатия».\n\n"
            "<b>Запись:</b> через профиль врача на ПроДокторов."
        ),
    },
}

PRICING_HEADER = (
    "<b>💎 Подписка CozyMind</b>\n\n"
    "Оплачивая подписку, ты получаешь:\n"
    "• Полный доступ ко всем функциям бота\n"
    "• Неограниченные сессии психотерапии с AI-ассистентом Cozy\n"
    "• Полная библиотека книг по самопомощи (КПТ, ACT, реальные истории)\n"
    "• Чат сообщества для обсуждения и поддержки\n"
    "• Приоритет в очереди вопросов к психиатру\n"
    "• Расширенные ежемесячные сводки прогресса\n"
    "• Поддержку проекта и его развитие 💚\n\n"
    "<b>Тарифы:</b>\n"
    "• 1 месяц — <b>800 ₽</b>\n"
    "• 3 месяца — <b>2 000 ₽</b> <i>(-17%)</i>\n"
    "• 6 месяцев — <b>3 500 ₽</b> <i>(-27%)</i>\n"
    "• 1 год — <b>6 000 ₽</b> <i>(-37%)</i>\n\n"
    "<i>Подписка продлевается автоматически. Отменить можно в любой момент в личном кабинете Lava.</i>"
)

# Display labels for each Lava periodicity.
TARIFF_LABELS = {
    "MONTHLY": ("1 месяц", 800),
    "PERIOD_90_DAYS": ("3 месяца", 2000),
    "PERIOD_180_DAYS": ("6 месяцев", 3500),
    "PERIOD_YEAR": ("1 год", 6000),
}

SUPPORT_TEXT = (
    "<b>🛠 Тех.поддержка</b>\n\n"
    "Если что-то сломалось, не работает или хочется улучшить CozyMind — "
    "выбери нужный вариант ниже, и мы разберёмся 💚\n\n"
    "<b>Отправить обращение</b> — если есть проблема с ботом, оплатой, доступом или любым разделом.\n"
    "<b>Отправить предложение</b> — если хочешь поделиться идеей, улучшением или обратной связью.\n\n"
    "<b>Время ответа:</b> обычно в течение 24 часов.\n\n"
    "<i>⚠️ Важно: тех.поддержка не оказывает психологическую помощь. "
    "Если тебе сейчас тяжело — нажми «🆘 Кризис» в главном меню, "
    "там специалисты на связи.</i>"
)

INSTRUCTION_PAGES = [
    {
        "image": "assets/instructions/13voprosov.png",
        "caption": (
            "<b>📝 Короткий опрос перед началом</b>\n\n"
            "После кнопки «Продолжить» бот предложит пройти короткий опросник, "
            "чтобы лучше понять твою ситуацию и точнее подстроить дальнейшую помощь."
        ),
    },
    {
        "image": "assets/instructions/nachalo.png",
        "caption": (
            "<b>📖 Инструкция CozyMind</b>\n\n"
            "Сейчас коротко покажу, как устроен бот и что находится в главном меню. "
            "Дальше можно будет спокойно пролистать основные разделы по порядку."
        ),
    },
    {
        "image": "assets/instructions/terapiya2.png",
        "caption": (
            "<b>🧠 Раздел «Терапия»</b>\n\n"
            "Здесь ты выбираешь направление сессии: тревога, депрессия, ДПДР, ОКР или ПРЛ. "
            "После этого Cozy ведёт диалог в формате самопомощи и подстраивает фокус под выбранный запрос."
        ),
    },
    {
        "image": "assets/instructions/farna.png",
        "caption": (
            "<b>💊 Раздел «Фарма»</b>\n\n"
            "Здесь можно записывать свои препараты, дозировки и наблюдения по эффекту. "
            "Также бот напомнит о приёме лекарств, чтобы было легче держать терапию без пропусков."
        ),
    },
    {
        "image": "assets/instructions/bibleoteka.png",
        "caption": (
            "<b>📚 Раздел «Библиотека»</b>\n\n"
            "В библиотеке собраны переведённые книги, схемы и материалы по самопомощи "
            "при разных расстройствах. Там можно читать техники, разбирать симптомы и "
            "спокойно изучать полезные материалы в своём темпе."
        ),
    },
    {
        "image": "assets/instructions/zapiskosich.png",
        "caption": (
            "<b>📝 Раздел «Запись к психиатру»</b>\n\n"
            "Здесь можно выбрать очный или онлайн-приём и оставить заявку на запись "
            "к проверенным психиатрам. Это подойдёт, если уже нужен полноценный приём, "
            "а не только короткий ответ на вопрос."
        ),
    },
    {
        "image": "assets/instructions/voprospsihiatru.png",
        "caption": (
            "<b>🩺 Раздел «Задать вопрос психиатру»</b>\n\n"
            "Здесь можно бесплатно оставить свой вопрос для психиатра и получить ответ, "
            "когда специалист его посмотрит. Это удобно, если хочешь уточнить что-то по "
            "состоянию, препаратам, побочным эффектам или дальнейшим шагам."
        ),
    },
    {
        "image": "assets/instructions/tech_support.png",
        "caption": (
            "<b>🛠 Раздел «Тех.поддержка»</b>\n\n"
            "Если что-то не работает, не приходит или вызывает вопросы, "
            "нажимай «Отправить обращение». А если хочешь предложить новую идею "
            "или улучшение для CozyMind, используй кнопку «Отправить предложение». "
            "За сильные идеи администрация может выдать промокод на 1 месяц подписки."
        ),
    },
]

MENU_HEADER = "<b>Главное меню</b>\nВыбери раздел:"

SURVEY_DONE_TEXT = (
    "<b>✅ Спасибо!</b>\n\n"
    "Опросник пройден. Теперь Cozy будет учитывать твою историю при "
    "общении.\n\n"
    "Открываю главное меню."
)

INTRO_IMAGE = "assets/survey/intro.png"
INTRO_TEXT_TEMPLATE = (
    "<b>📝 Опросник CozyMind</b>\n\n"
    "Чтобы Cozy подбирал подход под твою ситуацию, ответь, пожалуйста, "
    "на {total} вопросов. Это займёт 3–5 минут. Все данные строго "
    "конфиденциальны.\n\n"
    "Нажми кнопку, чтобы начать."
)

# ===== Survey definition =====

QUESTIONS: list[dict] = [
    {
        "key": "birth_date",
        "image": "assets/survey/birth_date.png",
        "body": "Твоя дата рождения (ДД.ММ.ГГГГ):",
        "type": "text",
        "validator": "date",
    },
    {
        "key": "gender",
        "image": "assets/survey/gender.png",
        "body": "Твой пол:",
        "type": "buttons",
        "options": [("Мужской", "Мужской"), ("Женский", "Женский")],
    },
    {
        "key": "city",
        "image": "assets/survey/city.png",
        "body": "В каком городе ты живёшь?",
        "type": "text",
    },
    {
        "key": "height_weight",
        "image": "assets/survey/height_weight.png",
        "body": "Твой рост и вес (например: 175 см, 70 кг):",
        "type": "text",
    },
    {
        "key": "chronic_conditions",
        "image": "assets/survey/chronic_conditions.png",
        "body": (
            "Есть ли у тебя хронические заболевания? Если да — кратко "
            "перечисли. Если нет — напиши «Нет»."
        ),
        "type": "text",
    },
    {
        "key": "family_mental_history",
        "image": "assets/survey/family_mental_history.png",
        "body": (
            "Были ли у твоих родственников психические заболевания? "
            "Если да — опиши. Если нет — напиши «Нет»."
        ),
        "type": "text",
    },
    {
        "key": "symptoms",
        "image": "assets/survey/symptoms.png",
        "body": "Постарайся в одном сообщении описать свои симптомы.",
        "type": "text",
    },
    {
        "key": "symptoms_duration",
        "image": "assets/survey/symptoms_duration.png",
        "body": "Какова длительность твоих симптомов?",
        "type": "text",
    },
    {
        "key": "symptoms_cause",
        "image": "assets/survey/symptoms_cause.png",
        "body": "Какая, по твоему мнению, причина возникновения симптомов?",
        "type": "text",
    },
    {
        "key": "examinations",
        "image": "assets/survey/examinations.png",
        "body": (
            "Проходил(а) ли ты какие-то обследования? Опиши их заключения "
            "в одном сообщении. Если не проходил(а) — напиши «Нет»."
        ),
        "type": "text",
    },
    {
        "key": "diagnosis",
        "image": "assets/survey/diagnosis.png",
        "body": (
            "Какие психические расстройства у тебя диагностированы? "
            "Если ничего — напиши «Нет»."
        ),
        "type": "text",
    },
    {
        "key": "substance_use",
        "image": "assets/survey/substance_use.png",
        "body": (
            "Употреблял(а) ли ты психоактивные вещества? Если да — "
            "укажи какие. Если нет — напиши «Нет»."
        ),
        "type": "text",
    },
    {
        "key": "data_consent",
        "image": "assets/survey/data_consent.png",
        "body": (
            "Даёшь ли ты разрешение на обработку персональных данных?\n\n"
            "<i>Твоя информация будет предоставлена врачам, которые "
            "специализируются на лечении психических и невротических "
            "расстройств, для оценки твоего состояния и возможной "
            "необходимости обратиться к специалисту.</i>"
        ),
        "type": "buttons",
        "options": [
            ("✅ Да, согласен(на)", "yes"),
            ("❌ Нет", "no"),
        ],
    },
]


def question_text(idx: int) -> str:
    q = QUESTIONS[idx]
    total = len(QUESTIONS)
    return f"<b>Вопрос {idx + 1}/{total}</b>\n{q['body']}"


def intro_text() -> str:
    return INTRO_TEXT_TEMPLATE.format(total=len(QUESTIONS))


def intro_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Начать опросник", callback_data="start_survey")],
        ]
    )


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Рассылка", callback_data="adm_broadcast")],
            [InlineKeyboardButton(text="📊 Статистика", callback_data="adm_stats")],
        ]
    )


def admin_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Отправить", callback_data="adm_send"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="adm_cancel"),
            ],
        ]
    )


def admin_panel_text() -> str:
    return (
        "<b>👨‍💼 Админ-панель</b>\n\n"
        f"Юзеров всего: <b>{count_users()}</b>\n"
        f"Прошли опросник: <b>{count_completed()}</b>"
    )


# ===== Pharma helpers =====


def pharma_main_text(user_id: int) -> str:
    meds = get_meds(user_id)
    tz_label = timezone_label(get_user_timezone(user_id))
    if not meds:
        return (
            f"{PHARMA_HEADER}\n\n"
            "Здесь ты можешь записывать препараты, которые принимаешь, "
            "и отслеживать их эффект.\n\n"
            f"Часовой пояс напоминаний: <b>{tz_label}</b>\n\n"
            "<i>Пока пусто. Нажми «Добавить препарат», чтобы начать.</i>"
        )
    lines = [PHARMA_HEADER, "", f"Часовой пояс напоминаний: <b>{tz_label}</b>", "", "<b>Твои препараты:</b>"]
    for m in meds:
        dose = m.get("dose") or "—"
        lines.append(f"• {m['name']} ({dose})")
    lines.append("")
    lines.append("<i>Нажми на препарат, чтобы посмотреть детали или изменить.</i>")
    return "\n".join(lines)


def pharma_main_kb(user_id: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for m in get_meds(user_id):
        dose = m.get("dose") or "—"
        label = f"💊 {m['name']} ({dose})"
        # Telegram button label limit is ~64 chars
        if len(label) > 60:
            label = label[:57] + "…"
        rows.append([
            InlineKeyboardButton(text=label, callback_data=f"ph_view:{m['id']}")
        ])
    rows.append([InlineKeyboardButton(text="➕ Добавить препарат", callback_data="ph_add")])
    rows.append([InlineKeyboardButton(text="🕒 Часовой пояс", callback_data="ph_timezone")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def med_view_text(med: dict) -> str:
    text = (
        f"<b>💊 {med['name']}</b>\n\n"
        f"Дозировка: {med.get('dose') or '—'}\n"
        f"Начало приёма: {med.get('start_date') or '—'}\n"
        f"Оценка эффекта: {med.get('effect') or '—'}\n"
        f"Напоминания: {format_reminder_times(med.get('reminder_times'))}"
    )
    return text + render_recent_med_events(med["id"])


def med_view_kb(med_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Редактировать", callback_data=f"ph_edit:{med_id}")],
            [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"ph_del:{med_id}")],
            [InlineKeyboardButton(text="⬅️ К списку", callback_data="ph_back_to_list")],
        ]
    )


def med_edit_kb(med: dict) -> InlineKeyboardMarkup:
    mid = med["id"]
    rows = []
    for field in ("name", "dose", "start_date", "effect", "reminder_times"):
        if field == "reminder_times":
            cur = format_reminder_times(med.get(field))
        else:
            cur = med.get(field) or "—"
        cur_short = cur if len(cur) <= 25 else cur[:22] + "…"
        rows.append([
            InlineKeyboardButton(
                text=f"{PHARMA_FIELD_LABELS[field]}: {cur_short}",
                callback_data=f"ph_field:{mid}:{field}",
            )
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"ph_view:{mid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def med_delete_confirm_kb(med_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"ph_del_yes:{med_id}"),
                InlineKeyboardButton(text="❌ Отмена", callback_data=f"ph_view:{med_id}"),
            ],
        ]
    )


def pharma_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="ph_cancel")],
        ]
    )


def pharma_reminders_kb() -> InlineKeyboardMarkup:
    """Skip reminders or cancel during add-med flow."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🙅 Без напоминаний", callback_data="ph_skip_reminders")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="ph_cancel")],
        ]
    )


def pharma_timezone_kb(selected_timezone: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for label, key in TIMEZONE_OPTIONS:
        prefix = "✅ " if key == selected_timezone else ""
        rows.append([
            InlineKeyboardButton(
                text=f"{prefix}{label}",
                callback_data=f"ph_tz:{key}",
            )
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в Фарму", callback_data="ph_back_to_list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pill_reminder_kb(event_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Принял", callback_data=f"pill_take:{event_id}"),
                InlineKeyboardButton(text="⏭ Пропустил", callback_data=f"pill_skip:{event_id}"),
            ],
        ]
    )


def build_pill_reminder_text(med: dict, scheduled_for: str) -> str:
    text = (
        "<b>💊 Пора принять препарат</b>\n\n"
        f"<b>{med.get('name') or '—'}</b>"
    )
    if med.get("dose"):
        text += f"\nДозировка: <b>{med['dose']}</b>"
    text += f"\nВремя: <b>{format_reminder_event_time(scheduled_for)}</b>"
    text += (
        "\n\nОтметь ниже, получилось ли принять препарат."
        "\n\n<i>После приёма можешь зафиксировать ощущения в разделе 💊 Фарма.</i>"
    )
    return text


def build_pill_reminder_result_text(med: dict, event: dict) -> str:
    status = event.get("status") or "pending"
    status_text = REMINDER_STATUS_LABELS.get(status, "—")
    text = (
        f"<b>💊 {med.get('name') or 'Препарат'}</b>\n\n"
        f"Время напоминания: <b>{format_reminder_event_time(event.get('scheduled_for') or '')}</b>\n"
        f"Статус: <b>{status_text}</b>"
    )
    if med.get("dose"):
        text += f"\nДозировка: <b>{med['dose']}</b>"
    if status == "taken":
        text += "\n\n<i>Отлично. Если захочешь, позже отметь самочувствие в разделе 💊 Фарма.</i>"
    elif status == "skipped":
        text += "\n\n<i>Ничего страшного. Если это повторяется, можно потом скорректировать схему напоминаний.</i>"
    return text


async def send_pharma_main(bot: Bot, chat_id: int, user_id: int) -> None:
    photo = FSInputFile(BASE_DIR / PHARMA_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=pharma_main_text(user_id),
        reply_markup=pharma_main_kb(user_id),
    )


def emergency_initial_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Да", callback_data="em_yes"),
                InlineKeyboardButton(text="Нет", callback_data="em_no"),
            ],
        ]
    )


def emergency_can_follow_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Да", callback_data="em_can_yes"),
                InlineKeyboardButton(text="Нет", callback_data="em_can_no"),
            ],
        ]
    )


def crisis_session_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🆘 Показать номера", callback_data="crisis_hotlines")],
            [InlineKeyboardButton(text="✋ Завершить разговор", callback_data="crisis_end")],
        ]
    )


async def send_emergency(bot: Bot, chat_id: int) -> None:
    photo = FSInputFile(BASE_DIR / EMERGENCY_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=EMERGENCY_TEXT,
        reply_markup=emergency_initial_kb(),
    )


def get_long_term_memory_text(user_id: int) -> str:
    memory = get_therapy_memory(user_id)
    return (memory or {}).get("memory_text") or ""


def refresh_long_term_memory(user_id: int, crisis_event: bool = False) -> None:
    history = get_recent_therapy_messages(user_id, limit=THERAPY_MEMORY_FETCH_LIMIT)
    memory_text = ai.build_long_term_memory(history)
    upsert_therapy_memory(
        user_id=user_id,
        memory_text=memory_text,
        crisis_event=crisis_event,
    )


def mark_crisis_in_long_term_memory(user_id: int) -> None:
    upsert_therapy_memory(
        user_id=user_id,
        memory_text=get_long_term_memory_text(user_id),
        crisis_event=True,
    )


def format_subscription_until(iso: Optional[str]) -> str:
    """Convert '2026-06-12 14:30:00' → '12.06.2026'."""
    if not iso:
        return ""
    try:
        # SQLite datetime format
        dt = datetime.fromisoformat(iso.replace("T", " ").split(".")[0])
        return dt.strftime("%d.%m.%Y")
    except (ValueError, AttributeError):
        return iso


def pricing_text(user_id: int) -> str:
    if is_subscribed(user_id):
        until_pretty = format_subscription_until(get_subscription_until(user_id))
        sub_line = f"\n\n✅ <b>Подписка активна до:</b> {until_pretty}"
    else:
        sub_line = "\n\n<b>Статус:</b> <i>подписка не активна</i>"
    return PRICING_HEADER + sub_line


def pricing_kb(user_id: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if not is_subscribed(user_id):
        if lava.is_configured():
            rows.append([InlineKeyboardButton(
                text="💳 1 месяц — 800 ₽",
                callback_data="buy:MONTHLY",
            )])
            rows.append([InlineKeyboardButton(
                text="💳 3 месяца — 2 000 ₽ (-17%)",
                callback_data="buy:PERIOD_90_DAYS",
            )])
            rows.append([InlineKeyboardButton(
                text="💳 6 месяцев — 3 500 ₽ (-27%)",
                callback_data="buy:PERIOD_180_DAYS",
            )])
            rows.append([InlineKeyboardButton(
                text="💳 1 год — 6 000 ₽ (-37%)",
                callback_data="buy:PERIOD_YEAR",
            )])
        else:
            rows.append([InlineKeyboardButton(
                text="💳 Купить (свяжись с поддержкой)",
                url="https://t.me/cozymind_support",
            )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def payment_pending_kb(payment_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 Перейти к оплате", url=payment_url)],
            [InlineKeyboardButton(text="✅ Я оплатил — проверить", callback_data="check_payment")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def payment_success_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 В главное меню", callback_data="back_to_menu")],
        ]
    )


async def send_pricing(bot: Bot, chat_id: int, user_id: int) -> None:
    photo = FSInputFile(BASE_DIR / PRICING_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=pricing_text(user_id),
        reply_markup=pricing_kb(user_id),
    )


async def send_paywall(
    bot: Bot, chat_id: int, user_id: int, section_label: str
) -> None:
    """Show subscription pitch when user hits a paid feature without subscription."""
    photo = FSInputFile(BASE_DIR / PRICING_IMAGE)
    intro = (
        f"<b>🔒 «{section_label}» — только для подписчиков</b>\n\n"
        f"Оформи подписку чтобы получить полный доступ:\n\n"
    )
    text = intro + PRICING_HEADER.replace("<b>💎 Подписка CozyMind</b>\n\n", "")
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=text,
        reply_markup=pricing_kb(user_id),
    )


async def trigger_referral_bonus(bot: Bot, payer_id: int) -> None:
    """If `payer_id` was referred and bonus not yet paid → extend referrer +7 days.

    Idempotent: bonus pays out exactly once per referred user (on their first payment).
    Notifies referrer.
    """
    referrer_id = get_referrer_id(payer_id)
    if not referrer_id:
        return
    if is_referral_bonus_paid(payer_id):
        return  # already paid out
    try:
        new_until_iso = extend_subscription(referrer_id, days=REFERRAL_BONUS_DAYS)
        new_count = increment_referral_count(referrer_id)
        mark_referral_bonus_paid(payer_id)
    except Exception as exc:
        logging.exception("Referral bonus apply failed (referrer=%s, payer=%s): %s",
                          referrer_id, payer_id, exc)
        return
    until_pretty = format_subscription_until(new_until_iso)
    try:
        await bot.send_message(
            referrer_id,
            f"<b>🎉 Друг оформил подписку!</b>\n\n"
            f"Тебе начислено <b>+{REFERRAL_BONUS_DAYS} дней</b> подписки.\n"
            f"Подписка активна до: <b>{until_pretty}</b>\n\n"
            f"Всего друзей приглашено: <b>{new_count}</b>",
        )
    except Exception as exc:
        logging.warning("Referral notify referrer %s failed: %s", referrer_id, exc)
    await notify_admin(
        f"<b>🎉 Реферальная оплата</b>\n\n"
        f"Реферрер: <code>{referrer_id}</code> получил +{REFERRAL_BONUS_DAYS} дней\n"
        f"От: <code>{payer_id}</code>\n"
        f"Всего рефералов у реферрера: {new_count}",
        kind="referral",
        user_id=referrer_id,
    )


async def gate_paid(
    query: CallbackQuery, bot: Bot, section_label: str
) -> bool:
    """Returns True if user can access. If not, deletes message + shows paywall.

    Usage at top of paid section handlers:
        if not await gate_paid(query, bot, "AI Терапия"):
            return
    """
    user_id = query.from_user.id
    if is_admin(user_id) or is_subscribed(user_id):
        return True
    await query.answer()
    try:
        await query.message.delete()
    except TelegramBadRequest:
        pass
    await send_paywall(bot, query.message.chat.id, user_id, section_label)
    return False


async def gate_paid_message(message: Message, bot: Bot, section_label: str) -> bool:
    user_id = message.from_user.id
    if is_admin(user_id) or is_subscribed(user_id):
        return True
    await send_paywall(bot, message.chat.id, user_id, section_label)
    return False


def ask_psychiatrist_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Написать вопрос", callback_data="ask_psy_start")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def book_psychiatrist_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💻 Онлайн приём", callback_data="bp_online")],
            [InlineKeyboardButton(text="🏥 Очный приём", callback_data="bp_offline")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def bp_online_list_kb() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=doctor["name"],
                callback_data=f"bp_doctor:{doctor_key}",
            )
        ]
        for doctor_key, doctor in BOOK_PSY_DOCTORS.items()
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="book_psychiatrist")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def bp_doctor_kb(doctor_key: str) -> InlineKeyboardMarkup:
    doctor = BOOK_PSY_DOCTORS[doctor_key]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✉️ Записаться", url=doctor["booking_url"])],
            [InlineKeyboardButton(text="⬅️ К списку врачей", callback_data="bp_online")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def bp_offline_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="bp_cancel")],
        ]
    )


async def send_book_psychiatrist(bot: Bot, chat_id: int) -> None:
    photo = FSInputFile(BASE_DIR / BOOK_PSY_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=BOOK_PSYCHIATRIST_TEXT,
        reply_markup=book_psychiatrist_kb(),
    )


async def send_book_psychiatrist_online(bot: Bot, chat_id: int) -> None:
    photo = FSInputFile(BASE_DIR / BOOK_PSY_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=BOOK_PSY_ONLINE_TEXT,
        reply_markup=bp_online_list_kb(),
    )


async def send_book_psychiatrist_doctor(
    bot: Bot, chat_id: int, doctor_key: str
) -> None:
    doctor = BOOK_PSY_DOCTORS.get(doctor_key)
    if not doctor:
        await bot.send_message(chat_id, "⚠️ Такой карточки врача пока нет.")
        return
    photo = FSInputFile(BASE_DIR / doctor["photo"])
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=doctor["caption"],
        reply_markup=bp_doctor_kb(doctor_key),
    )


def ask_psy_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="ask_psy_cancel")],
        ]
    )


async def send_ask_psychiatrist(bot: Bot, chat_id: int) -> None:
    photo = FSInputFile(BASE_DIR / ASK_PSY_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=ASK_PSYCHIATRIST_TEXT,
        reply_markup=ask_psychiatrist_kb(),
    )


def support_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Отправить обращение", callback_data="support_ticket")],
            [InlineKeyboardButton(text="Отправить предложение", callback_data="support_suggestion")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def library_post_url(message_id: int) -> str:
    return f"https://t.me/c/{BOOKS_CHAT_REF}/{message_id}"


async def get_books_join_link(bot: Bot) -> Optional[str]:
    global _books_join_link_cache
    if BOOKS_CHAT_JOIN_URL:
        return BOOKS_CHAT_JOIN_URL
    if BOOKS_CHAT_ID == 0:
        return None
    if _books_join_link_cache:
        return _books_join_link_cache
    try:
        invite = await bot.create_chat_invite_link(
            chat_id=BOOKS_CHAT_ID,
            name="CozyMind Library Access",
            creates_join_request=True,
        )
        _books_join_link_cache = invite.invite_link
        return _books_join_link_cache
    except Exception as exc:
        logging.warning("Failed to create books join-request link: %s", exc)
        return None


def library_kb(join_url: Optional[str] = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if join_url:
        rows.append([InlineKeyboardButton(text="🔐 Доступ в книжный чат", url=join_url)])
    rows.extend(
        [
            [InlineKeyboardButton(text="Соматофорные состояния", url=library_post_url(15))],
            [InlineKeyboardButton(text="Депрессия", url=library_post_url(14))],
            [InlineKeyboardButton(text="ПТСР/КПТСР", url=library_post_url(13))],
            [InlineKeyboardButton(text="Дереализация/деперсонализация", url=library_post_url(12))],
            [InlineKeyboardButton(text="ОКР", url=library_post_url(11))],
            [InlineKeyboardButton(text="Панические атаки", url=library_post_url(10))],
            [InlineKeyboardButton(text="Фобии", url=library_post_url(9))],
            [InlineKeyboardButton(text="Тревожные расстройства", url=library_post_url(8))],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_library(bot: Bot, chat_id: int) -> None:
    photo = FSInputFile(BASE_DIR / "assets/library.png")
    join_url = await get_books_join_link(bot)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=LIBRARY_TEXT,
        reply_markup=library_kb(join_url),
    )


def support_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="support_cancel")],
        ]
    )


async def send_support(bot: Bot, chat_id: int) -> None:
    photo = FSInputFile(BASE_DIR / "assets/support.png")
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=SUPPORT_TEXT,
        reply_markup=support_kb(),
    )


async def send_med_view(bot: Bot, chat_id: int, med_id: int) -> None:
    med = get_med(med_id)
    if not med:
        await bot.send_message(chat_id, "⚠️ Препарат не найден.")
        return
    photo = FSInputFile(BASE_DIR / PHARMA_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=med_view_text(med),
        reply_markup=med_view_kb(med_id),
    )


class SurveyState(StatesGroup):
    answering = State()


class AdminState(StatesGroup):
    waiting_broadcast_text = State()
    confirm_broadcast = State()


class PharmaState(StatesGroup):
    add_name = State()
    add_dose = State()
    add_start_date = State()
    add_effect = State()
    add_reminders = State()
    edit_field = State()


class AskPsyState(StatesGroup):
    waiting_question = State()


class BookPsyState(StatesGroup):
    city = State()
    age = State()
    description = State()


class AdminBotState(StatesGroup):
    waiting_broadcast_text = State()
    confirm_broadcast = State()


class SupportState(StatesGroup):
    waiting_message = State()


class TherapyState(StatesGroup):
    chatting = State()


class CrisisState(StatesGroup):
    chatting = State()


class HealthSymptomState(StatesGroup):
    waiting_text = State()


class HealthMedicationState(StatesGroup):
    add_name = State()
    add_dosage = State()


# ===== Keyboards =====


def gate_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Перейти в канал", url=CHANNEL_URL)],
            [InlineKeyboardButton(text="✅ Подписан", callback_data="check_sub")],
        ]
    )


def welcome_keyboard(show_continue: bool = True) -> InlineKeyboardMarkup:
    buttons = [[InlineKeyboardButton(text="📖 Инструкция", callback_data="instruction")]]
    if show_continue:
        buttons[0].append(
            InlineKeyboardButton(text="➡️ Продолжить", callback_data="continue")
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def start_disclaimer_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➡️ Продолжить", callback_data="accept_start_disclaimer")],
        ]
    )


def back_to_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def back_to_welcome_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_welcome")],
        ]
    )


def instruction_page_kb(idx: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    nav_row: list[InlineKeyboardButton] = []
    if idx > 0:
        nav_row.append(
            InlineKeyboardButton(text="⬅️ Назад", callback_data=f"instruction_page:{idx - 1}")
        )
    if idx + 1 < len(INSTRUCTION_PAGES):
        nav_row.append(
            InlineKeyboardButton(text="➡️ Продолжить", callback_data=f"instruction_page:{idx + 1}")
        )
    else:
        nav_row.append(
            InlineKeyboardButton(text="✅ Понятно", callback_data="back_to_welcome")
        )
    rows.append(nav_row)
    if idx + 1 < len(INSTRUCTION_PAGES):
        rows.append([InlineKeyboardButton(text="✋ Закрыть инструкцию", callback_data="back_to_welcome")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🧠 Терапия", callback_data="therapy")],
            [InlineKeyboardButton(text="💊 Фарма", callback_data="pharma")],
            [InlineKeyboardButton(text="📘 Дневник здоровья", callback_data="health_diary")],
            [InlineKeyboardButton(text="📚 Библиотека", callback_data="library")],
            [InlineKeyboardButton(text="🩺 Задать вопрос психиатру", callback_data="ask_psychiatrist")],
            [InlineKeyboardButton(text="📝 Запись к психиатру", callback_data="book_psychiatrist")],
            [InlineKeyboardButton(
                text=f"👥 Пригласить друга — +{REFERRAL_BONUS_DAYS} дней",
                callback_data="referral",
            )],
            [
                InlineKeyboardButton(text="👤 Профиль", callback_data="profile"),
                InlineKeyboardButton(text="💎 Тарифы", callback_data="pricing"),
            ],
            [InlineKeyboardButton(text="🛠 Тех.поддержка", callback_data="support")],
            [InlineKeyboardButton(text="🆘 СРОЧНАЯ ПОМОЩЬ", callback_data="emergency")],
        ]
    )


def health_consent_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Согласен", callback_data="health_consent:yes"),
                InlineKeyboardButton(text="❌ Не согласен", callback_data="health_consent:no"),
            ],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def health_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🧠 Уровень тревоги", callback_data="health_anxiety")],
            [InlineKeyboardButton(text="🩺 Дневник симптомов", callback_data="health_symptoms")],
            [InlineKeyboardButton(text="💊 Препараты", callback_data="health_meds")],
            [InlineKeyboardButton(text="📄 Сводка недели", callback_data="health_weekly")],
            [InlineKeyboardButton(text="🗑 Удалить мои данные", callback_data="health_delete")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_to_menu")],
        ]
    )


def health_scale_kb(callback_prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=str(n), callback_data=f"{callback_prefix}:{n}")
                for n in range(0, 6)
            ],
            [
                InlineKeyboardButton(text=str(n), callback_data=f"{callback_prefix}:{n}")
                for n in range(6, 11)
            ],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="health_diary")],
        ]
    )


def health_meds_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить препарат", callback_data="health_med_add")],
            [InlineKeyboardButton(text="✅ Отметить приём", callback_data="health_med_taken")],
            [InlineKeyboardButton(text="❌ Отметить пропуск", callback_data="health_med_missed")],
            [InlineKeyboardButton(text="📋 Мои препараты", callback_data="health_med_list")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="health_diary")],
        ]
    )


def health_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="health_meds")],
        ]
    )


def health_medication_select_kb(
    medications: list[dict],
    action: str,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for med in medications:
        label = f"💊 {med.get('medication_name') or 'Препарат'}"
        dosage = med.get("dosage") or ""
        if dosage:
            label += f" — {dosage}"
        if len(label) > 60:
            label = label[:57] + "…"
        rows.append([
            InlineKeyboardButton(
                text=label,
                callback_data=f"health_medlog:{action}:{med['id']}",
            )
        ])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="health_meds")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def health_delete_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Да, удалить", callback_data="health_delete_yes"),
                InlineKeyboardButton(text="Отмена", callback_data="health_delete_cancel"),
            ],
        ]
    )


def therapy_disorder_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🌿 Тревога", callback_data="therapy_focus:anxiety")],
            [InlineKeyboardButton(text="🌧 Депрессия", callback_data="therapy_focus:depression")],
            [InlineKeyboardButton(text="🫥 ДПДР", callback_data="therapy_focus:dpdr")],
            [InlineKeyboardButton(text="🔁 ОКР", callback_data="therapy_focus:ocd")],
            [InlineKeyboardButton(text="🌊 ПРЛ", callback_data="therapy_focus:bpd")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def anxiety_daily_keyboard() -> InlineKeyboardMarkup:
    """Used for the daily 21:00 broadcast — no back button, just 1-10."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=str(n), callback_data=f"anx_{n}") for n in range(1, 6)],
            [InlineKeyboardButton(text=str(n), callback_data=f"anx_{n}") for n in range(6, 11)],
        ]
    )


def survey_kb_for_question(idx: int) -> InlineKeyboardMarkup | None:
    q = QUESTIONS[idx]
    if q["type"] != "buttons":
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"sv:{q['key']}:{value}")]
            for label, value in q["options"]
        ]
    )


SECTION_CONTENT = {
}

# Sections that should be shown with a photo above the caption.
# Path is relative to BASE_DIR.
SECTION_IMAGES = {
}

ASK_PSY_IMAGE = "assets/ask_psychiatrist.png"
EMERGENCY_IMAGE = "assets/emergency.png"
PRICING_IMAGE = "assets/pricing.png"
PROFILE_IMAGE = "assets/profile.png"
BOOK_PSY_IMAGE = "assets/book_psychiatrist.png"
REFERRAL_IMAGE = "assets/referral.png"
ANXIETY_DAILY_IMAGE = "assets/anxiety_daily.png"
PILL_REMINDER_IMAGE = "assets/pill_reminder.png"
THERAPY_IMAGE = "assets/therapy.png"
THERAPY_HISTORY_FETCH_LIMIT = 80
THERAPY_MEMORY_FETCH_LIMIT = 160

THERAPY_FOCUS_LABELS = {
    "anxiety": "тревога",
    "depression": "депрессия",
    "dpdr": "ДПДР",
    "ocd": "ОКР",
    "bpd": "ПРЛ",
}

TIMEZONE_OPTIONS = [
    ("Калининград (UTC+2)", "Europe/Kaliningrad"),
    ("Москва (UTC+3)", "Europe/Moscow"),
    ("Самара (UTC+4)", "Europe/Samara"),
    ("Екатеринбург (UTC+5)", "Asia/Yekaterinburg"),
    ("Омск (UTC+6)", "Asia/Omsk"),
    ("Красноярск (UTC+7)", "Asia/Krasnoyarsk"),
    ("Иркутск (UTC+8)", "Asia/Irkutsk"),
    ("Якутск (UTC+9)", "Asia/Yakutsk"),
    ("Владивосток (UTC+10)", "Asia/Vladivostok"),
    ("Магадан (UTC+11)", "Asia/Magadan"),
    ("Камчатка (UTC+12)", "Asia/Kamchatka"),
]

TIMEZONE_LABELS = {key: label for label, key in TIMEZONE_OPTIONS}


DAILY_ANXIETY_TEXT = (
    "<b>🌙 Ежедневный замер тревоги</b>\n\n"
    "Оцени свой уровень тревоги по 10-балльной шкале:"
)


# ===== Helpers =====


async def is_channel_subscribed(bot: Bot, user_id: int) -> bool:
    """Check if user is subscribed to the Telegram channel (gate at /start)."""
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_USERNAME, user_id=user_id)
        return member.status in {
            ChatMemberStatus.CREATOR,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.MEMBER,
        }
    except Exception as exc:
        logging.warning("Subscription check failed for user %s: %s", user_id, exc)
        return False


async def init_admin_id(bot: Bot) -> None:
    """Resolve ADMIN_ID from the channel's creator. ENV override wins if set."""
    global ADMIN_ID
    if ADMIN_ID_OVERRIDE > 0:
        ADMIN_ID = ADMIN_ID_OVERRIDE
        logging.info("Admin ID set from ADMIN_CHAT_ID env: %s", ADMIN_ID)
        return
    try:
        admins = await bot.get_chat_administrators(CHANNEL_USERNAME)
        for admin in admins:
            if admin.status == ChatMemberStatus.CREATOR:
                ADMIN_ID = admin.user.id
                logging.info(
                    "Admin ID resolved from %s creator: %s (%s)",
                    CHANNEL_USERNAME, ADMIN_ID, admin.user.full_name,
                )
                return
        logging.warning("No creator found among %s admins", CHANNEL_USERNAME)
    except Exception as exc:
        logging.warning("Failed to fetch channel creator: %s", exc)


async def send_welcome(message: Message, show_continue: bool = True) -> None:
    if not WELCOME_IMAGE.exists():
        await message.answer(
            "⚠️ Файл assets/welcome.png не найден. "
            "Сохрани картинку приветствия по этому пути и перезапусти бота."
        )
        return
    photo = FSInputFile(WELCOME_IMAGE)
    await message.answer_photo(
        photo=photo,
        caption=WELCOME_TEXT,
        reply_markup=welcome_keyboard(show_continue=show_continue),
    )


async def send_start_disclaimer(message: Message) -> None:
    await message.answer(
        START_DISCLAIMER_TEXT,
        reply_markup=start_disclaimer_keyboard(),
    )


async def send_main_menu(bot: Bot, chat_id: int) -> None:
    photo = FSInputFile(BASE_DIR / MENU_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=MENU_HEADER,
        reply_markup=main_menu_keyboard(),
    )


def local_today_for_user(user_id: int) -> str:
    zone = resolve_user_timezone(get_user_timezone(user_id))
    return datetime.now(ZoneInfo("UTC")).astimezone(zone).date().isoformat()


def weekly_period_for_user(user_id: int) -> tuple[str, str]:
    zone = resolve_user_timezone(get_user_timezone(user_id))
    end_date = datetime.now(ZoneInfo("UTC")).astimezone(zone).date()
    start_date = end_date - timedelta(days=6)
    return start_date.isoformat(), end_date.isoformat()


async def send_health_entrypoint(bot: Bot, chat_id: int, user_id: int) -> None:
    upsert_user(user_id)
    if not has_health_consent(user_id):
        await bot.send_message(
            chat_id,
            HEALTH_CONSENT_TEXT,
            reply_markup=health_consent_kb(),
        )
        return
    await send_health_menu(bot, chat_id)


async def send_health_menu(bot: Bot, chat_id: int) -> None:
    await bot.send_message(
        chat_id,
        HEALTH_MENU_TEXT,
        reply_markup=health_menu_kb(),
    )


async def send_health_medications_menu(bot: Bot, chat_id: int) -> None:
    await bot.send_message(
        chat_id,
        HEALTH_MEDICATIONS_TEXT,
        reply_markup=health_meds_kb(),
    )


def render_health_medications_list(medications: list[dict]) -> str:
    if not medications:
        return (
            "<b>📋 Мои препараты</b>\n\n"
            "Пока препаратов нет. Нажми «➕ Добавить препарат», чтобы "
            "записать препарат для дневника."
        )
    lines = ["<b>📋 Мои препараты</b>", ""]
    for med in medications:
        name = html.escape(str(med.get("medication_name") or "Препарат"))
        dosage = html.escape(str(med.get("dosage") or "—"))
        lines.append(f"• <b>{name}</b> — {dosage}")
    lines.append("")
    lines.append(
        "<i>Это самозапись. Бот не оценивает правильность препарата или дозировки.</i>"
    )
    return "\n".join(lines)


async def send_weekly_health_report(
    bot: Bot,
    user_id: int,
    chat_id: Optional[int] = None,
    generated_by: str = "manual",
) -> bool:
    target_chat_id = chat_id or user_id
    period_start, period_end = weekly_period_for_user(user_id)
    if generated_by == "auto" and has_weekly_report_sent(
        user_id, period_start, period_end, generated_by="auto"
    ):
        return False

    data = get_weekly_health_report_data(user_id, period_start, period_end)
    if not weekly_data_has_entries(data):
        await bot.send_message(target_chat_id, HEALTH_WEEKLY_NO_DATA_TEXT)
        if generated_by == "auto":
            record_weekly_report(user_id, period_start, period_end, generated_by)
        return False

    try:
        pdf_path = build_weekly_pdf(user_id, period_start, period_end, data)
        await bot.send_document(
            chat_id=target_chat_id,
            document=FSInputFile(str(pdf_path)),
            caption=(
                "📄 Еженедельная сводка CozyMind\n\n"
                "Основана только на твоих самозаписях и не является "
                "медицинским заключением."
            ),
        )
        record_weekly_report(user_id, period_start, period_end, generated_by)
        return True
    except Exception as exc:
        logging.exception("Weekly health report failed for %s: %s", user_id, exc)
        await bot.send_message(
            target_chat_id,
            "⚠️ Не получилось собрать PDF-сводку. Попробуй позже или напиши в @cozymind_support.",
        )
        return False


async def ensure_health_message_access(
    message: Message,
    bot: Bot,
    *,
    require_consent: bool = True,
) -> bool:
    if not await gate_paid_message(message, bot, "📘 Дневник здоровья"):
        return False
    if require_consent and not has_health_consent(message.from_user.id):
        await send_health_entrypoint(bot, message.chat.id, message.from_user.id)
        return False
    return True


async def ensure_health_callback_access(
    query: CallbackQuery,
    bot: Bot,
    *,
    require_consent: bool = True,
) -> bool:
    if not await gate_paid(query, bot, "📘 Дневник здоровья"):
        return False
    if require_consent and not has_health_consent(query.from_user.id):
        await query.answer()
        with suppress(TelegramBadRequest):
            await query.message.delete()
        await send_health_entrypoint(bot, query.message.chat.id, query.from_user.id)
        return False
    return True


async def send_start_entrypoint(bot: Bot, message: Message, user_id: int) -> None:
    if is_questionnaire_completed(user_id):
        await send_main_menu(bot, message.chat.id)
    else:
        await send_welcome(message, show_continue=True)


def instruction_page_media(idx: int) -> InputMediaPhoto:
    page = INSTRUCTION_PAGES[idx]
    return InputMediaPhoto(
        media=FSInputFile(BASE_DIR / page["image"]),
        caption=page["caption"],
    )


async def send_instruction_page(message: Message, idx: int) -> None:
    page = INSTRUCTION_PAGES[idx]
    photo = FSInputFile(BASE_DIR / page["image"])
    await message.answer_photo(
        photo=photo,
        caption=page["caption"],
        reply_markup=instruction_page_kb(idx),
    )


async def send_therapy_disorder_picker(bot: Bot, chat_id: int) -> None:
    photo = FSInputFile(BASE_DIR / THERAPY_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=THERAPY_DISORDER_TEXT,
        reply_markup=therapy_disorder_kb(),
    )


def is_valid_birth_date(s: str) -> bool:
    s = s.strip()
    for fmt in ("%d.%m.%Y", "%d.%m.%y"):
        try:
            datetime.strptime(s, fmt)
            return True
        except ValueError:
            continue
    return False


def build_profile_text(user_id: int) -> str:
    u = get_user(user_id)
    if not u or not u.get("questionnaire_completed"):
        return (
            "<b>👤 Профиль</b>\n\n"
            "Опросник ещё не пройден. Перезапусти бота через /start, "
            "чтобы заполнить профиль."
        )
    sub_until = u.get("subscription_until")
    sub_line = (
        f"Подписка активна до: <b>{sub_until}</b>"
        if sub_until
        else "Подписка: <i>не активна</i>"
    )
    return (
        "<b>👤 Профиль</b>\n\n"
        f"Дата рождения: {u.get('birth_date') or '—'}\n"
        f"Пол: {u.get('gender') or '—'}\n"
        f"Город: {u.get('city') or '—'}\n"
        f"Рост/вес: {u.get('height_weight') or '—'}\n"
        f"Хронические заболевания: {u.get('chronic_conditions') or '—'}\n"
        f"Диагноз: {u.get('diagnosis') or '—'}\n\n"
        f"{sub_line}"
    )


async def render_survey_question(
    bot: Bot,
    state: FSMContext,
    chat_id: int,
    idx: int,
    extra_text: str = "",
) -> None:
    """Send (first time) or edit the single survey message for question `idx`.

    Handles transitions between text-only and photo-with-caption messages by
    editing in place when the type matches, or delete+resend when it changes.
    """
    q = QUESTIONS[idx]
    text = question_text(idx) + extra_text
    kb = survey_kb_for_question(idx)
    image_rel = q.get("image")
    new_has_photo = bool(image_rel)

    data = await state.get_data()
    cur_msg_id = data.get("msg_id")
    cur_has_photo = data.get("has_photo")

    async def send_new() -> int:
        if new_has_photo:
            photo = FSInputFile(BASE_DIR / image_rel)
            msg = await bot.send_photo(
                chat_id=chat_id, photo=photo, caption=text, reply_markup=kb
            )
        else:
            msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
        return msg.message_id

    # First send
    if cur_msg_id is None:
        new_id = await send_new()
        await state.update_data(msg_id=new_id, has_photo=new_has_photo, idx=idx)
        return

    # Same message type — edit in place
    if cur_has_photo == new_has_photo:
        try:
            if new_has_photo:
                media = InputMediaPhoto(
                    media=FSInputFile(BASE_DIR / image_rel), caption=text
                )
                await bot.edit_message_media(
                    chat_id=chat_id, message_id=cur_msg_id, media=media, reply_markup=kb
                )
            else:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=cur_msg_id, text=text, reply_markup=kb
                )
            await state.update_data(idx=idx)
        except TelegramBadRequest as exc:
            logging.warning("Survey edit failed: %s", exc)
        return

    # Type changed — delete old, send new
    try:
        await bot.delete_message(chat_id=chat_id, message_id=cur_msg_id)
    except TelegramBadRequest:
        pass
    new_id = await send_new()
    await state.update_data(msg_id=new_id, has_photo=new_has_photo, idx=idx)


async def start_survey(chat_id: int, bot: Bot, state: FSMContext) -> None:
    await state.set_state(SurveyState.answering)
    await state.update_data(idx=0, answers={}, msg_id=None, has_photo=None)
    await render_survey_question(bot, state, chat_id, 0)


async def advance_survey(chat_id: int, bot: Bot, state: FSMContext) -> None:
    data = await state.get_data()
    next_idx = data["idx"] + 1
    if next_idx >= len(QUESTIONS):
        save_questionnaire(chat_id, data["answers"])
        cur_msg_id = data["msg_id"]
        cur_has_photo = data.get("has_photo")
        # Replace final question message with "done" text. Easiest path:
        # delete the (possibly-photo) message and send a fresh text one.
        try:
            await bot.delete_message(chat_id=chat_id, message_id=cur_msg_id)
        except TelegramBadRequest:
            pass
        await bot.send_message(chat_id=chat_id, text=SURVEY_DONE_TEXT)
        await state.clear()
        await send_main_menu(bot, chat_id)
        return

    await render_survey_question(bot, state, chat_id, next_idx)


# ===== Dispatchers =====

dp = Dispatcher(storage=MemoryStorage())

# Separate dispatcher for the admin-only bot. Handlers attached to it run only
# when the admin opens that bot. If ADMIN_BOT_TOKEN is unset, this dispatcher
# is registered but never started, so the main bot keeps the legacy /admin UX.
admin_dp = Dispatcher(storage=MemoryStorage())


# ===== Handlers =====


@dp.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, state: FSMContext) -> None:
    # Reset any in-progress survey when /start is used
    await state.clear()
    user_id = message.from_user.id
    upsert_user(user_id)

    # Parse /start ref_<id> deep link — capture referrer on first signup only.
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1:
        arg = parts[1].strip()
        if arg.startswith("ref_"):
            try:
                referrer_id = int(arg[4:])
            except (ValueError, OverflowError):
                referrer_id = 0
            if referrer_id and referrer_id != user_id:
                if set_referrer_if_unset(user_id, referrer_id):
                    logging.info(
                        "Referral captured: user %s referred by %s",
                        user_id, referrer_id,
                    )

    if not await is_channel_subscribed(bot, user_id):
        log_audit_event(
            user_id,
            "start_blocked_not_subscribed",
            {
                "username": message.from_user.username or "",
                "full_name": message.from_user.full_name,
                "text": message.text or "",
            },
            actor="user",
            chat_id=message.chat.id,
            source_message_id=message.message_id,
        )
        await message.answer(GATE_TEXT, reply_markup=gate_keyboard())
        return
    log_audit_event(
        user_id,
        "start_entrypoint_opened",
        {
            "username": message.from_user.username or "",
            "full_name": message.from_user.full_name,
            "text": message.text or "",
        },
        actor="user",
        chat_id=message.chat.id,
        source_message_id=message.message_id,
    )
    await send_start_entrypoint(bot, message, user_id)


@dp.message(Command("health"))
async def cmd_health(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    if not await gate_paid_message(message, bot, "📘 Дневник здоровья"):
        return
    await send_health_entrypoint(bot, message.chat.id, message.from_user.id)


@dp.message(Command("symptoms"))
async def cmd_symptoms(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    if not await ensure_health_message_access(message, bot):
        return
    await message.answer(
        HEALTH_SYMPTOM_LEVEL_PROMPT,
        reply_markup=health_scale_kb("health_symptom_level"),
    )


@dp.message(Command("meds"))
async def cmd_meds(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    if not await ensure_health_message_access(message, bot):
        return
    await send_health_medications_menu(bot, message.chat.id)


@dp.message(Command("weekly"))
async def cmd_weekly(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    if not await ensure_health_message_access(message, bot):
        return
    await message.answer("Собираю PDF-сводку за последние 7 дней...")
    await send_weekly_health_report(
        bot,
        message.from_user.id,
        chat_id=message.chat.id,
        generated_by="manual",
    )


@dp.message(Command("delete_my_data"))
async def cmd_delete_my_data(message: Message, state: FSMContext) -> None:
    await state.clear()
    upsert_user(message.from_user.id)
    await message.answer(
        HEALTH_DELETE_CONFIRM_TEXT,
        reply_markup=health_delete_confirm_kb(),
    )


@dp.callback_query(F.data == "check_sub")
async def cb_check_sub(query: CallbackQuery, bot: Bot) -> None:
    if not await is_channel_subscribed(bot, query.from_user.id):
        await query.answer(NOT_SUBSCRIBED_ALERT, show_alert=True)
        return
    log_audit_event(
        query.from_user.id,
        "channel_gate_passed",
        {
            "username": query.from_user.username or "",
            "full_name": query.from_user.full_name,
        },
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    await query.answer("Спасибо!")
    await query.message.delete()
    await send_start_entrypoint(bot, query.message, query.from_user.id)


@dp.callback_query(F.data == "instruction")
async def cb_instruction(query: CallbackQuery) -> None:
    await query.answer()
    await query.message.delete()
    await send_instruction_page(query.message, 0)


@dp.callback_query(F.data.startswith("instruction_page:"))
async def cb_instruction_page(query: CallbackQuery, bot: Bot) -> None:
    await query.answer()
    try:
        idx = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось открыть этот шаг.", show_alert=True)
        return
    if idx < 0 or idx >= len(INSTRUCTION_PAGES):
        await query.answer("Этот шаг инструкции уже недоступен.", show_alert=True)
        return

    try:
        await bot.edit_message_media(
            chat_id=query.message.chat.id,
            message_id=query.message.message_id,
            media=instruction_page_media(idx),
            reply_markup=instruction_page_kb(idx),
        )
    except TelegramBadRequest as exc:
        logging.warning("Instruction page edit failed: %s", exc)
        try:
            await query.message.delete()
        except TelegramBadRequest:
            pass
        await send_instruction_page(query.message, idx)


@dp.callback_query(F.data == "continue")
async def cb_continue(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await query.answer()
    await query.message.delete()
    user_id = query.from_user.id
    upsert_user(user_id)
    if is_questionnaire_completed(user_id):
        await send_main_menu(bot, query.message.chat.id)
        return
    if not has_seen_start_disclaimer(user_id):
        await send_start_disclaimer(query.message)
        return
    photo = FSInputFile(BASE_DIR / INTRO_IMAGE)
    await bot.send_photo(
        chat_id=query.message.chat.id,
        photo=photo,
        caption=intro_text(),
        reply_markup=intro_keyboard(),
    )


@dp.callback_query(F.data == "accept_start_disclaimer")
async def cb_accept_start_disclaimer(
    query: CallbackQuery,
    bot: Bot,
    state: FSMContext,
) -> None:
    await query.answer()
    await query.message.delete()
    user_id = query.from_user.id
    upsert_user(user_id)
    mark_start_disclaimer_sent(user_id)
    log_audit_event(
        user_id,
        "start_disclaimer_accepted",
        {
            "username": query.from_user.username or "",
            "full_name": query.from_user.full_name,
            "disclaimer_text": START_DISCLAIMER_TEXT,
        },
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    if is_questionnaire_completed(user_id):
        await send_main_menu(bot, query.message.chat.id)
        return
    photo = FSInputFile(BASE_DIR / INTRO_IMAGE)
    await bot.send_photo(
        chat_id=query.message.chat.id,
        photo=photo,
        caption=intro_text(),
        reply_markup=intro_keyboard(),
    )


@dp.callback_query(F.data == "start_survey")
async def cb_start_survey(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await query.answer()
    await query.message.delete()
    await start_survey(query.message.chat.id, bot, state)


@dp.callback_query(F.data == "back_to_menu")
async def cb_back_to_menu(query: CallbackQuery, bot: Bot) -> None:
    await query.answer()
    await query.message.delete()
    await send_main_menu(bot, query.message.chat.id)


@dp.callback_query(F.data == "back_to_welcome")
async def cb_back_to_welcome(query: CallbackQuery) -> None:
    await query.answer()
    await query.message.delete()
    await send_welcome(query.message)


@dp.callback_query(F.data == "health_diary")
async def cb_health_diary(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await gate_paid(query, bot, "📘 Дневник здоровья"):
        return
    await state.clear()
    await query.answer()
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await send_health_entrypoint(bot, query.message.chat.id, query.from_user.id)


@dp.callback_query(F.data.startswith("health_consent:"))
async def cb_health_consent(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await gate_paid(query, bot, "📘 Дневник здоровья"):
        return
    await state.clear()
    choice = (query.data or "").split(":", 1)[1]
    accepted = choice == "yes"
    set_health_consent(query.from_user.id, accepted)
    await query.answer("Согласие сохранено" if accepted else "Ок, не открываю дневник")
    with suppress(TelegramBadRequest):
        await query.message.delete()
    if accepted:
        await send_health_menu(bot, query.message.chat.id)
        return
    await bot.send_message(
        query.message.chat.id,
        "Ок, дневник здоровья не открыт. Медицинские самозаписи сохраняться не будут.",
        reply_markup=back_to_menu_kb(),
    )


@dp.callback_query(F.data == "health_anxiety")
async def cb_health_anxiety(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    await state.clear()
    await query.answer()
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await bot.send_message(
        query.message.chat.id,
        HEALTH_ANXIETY_PROMPT,
        reply_markup=health_scale_kb("health_anxiety_level"),
    )


@dp.callback_query(F.data.startswith("health_anxiety_level:"))
async def cb_health_anxiety_level(query: CallbackQuery, bot: Bot) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    try:
        level = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось сохранить значение", show_alert=True)
        return
    if not (0 <= level <= 10):
        await query.answer("Выбери значение от 0 до 10", show_alert=True)
        return
    date_str = local_today_for_user(query.from_user.id)
    upsert_health_anxiety(query.from_user.id, date_str, level)
    await query.answer("Записано ✅")
    text = f"Записал уровень тревоги: <b>{level}/10</b>."
    try:
        await query.message.edit_text(text, reply_markup=health_menu_kb())
    except TelegramBadRequest:
        with suppress(TelegramBadRequest):
            await query.message.delete()
        await bot.send_message(query.message.chat.id, text, reply_markup=health_menu_kb())


@dp.callback_query(F.data == "health_symptoms")
async def cb_health_symptoms(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    await state.clear()
    await query.answer()
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await bot.send_message(
        query.message.chat.id,
        HEALTH_SYMPTOM_LEVEL_PROMPT,
        reply_markup=health_scale_kb("health_symptom_level"),
    )


@dp.callback_query(F.data.startswith("health_symptom_level:"))
async def cb_health_symptom_level(
    query: CallbackQuery,
    bot: Bot,
    state: FSMContext,
) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    try:
        level = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось сохранить значение", show_alert=True)
        return
    if not (0 <= level <= 10):
        await query.answer("Выбери значение от 0 до 10", show_alert=True)
        return
    await state.set_state(HealthSymptomState.waiting_text)
    await state.update_data(health_symptom_level=level)
    await query.answer("Уровень выбран")
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await bot.send_message(
        query.message.chat.id,
        HEALTH_SYMPTOM_TEXT_PROMPT,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="health_diary")]
            ]
        ),
    )


@dp.message(HealthSymptomState.waiting_text, F.text)
async def health_symptom_text_input(
    message: Message,
    bot: Bot,
    state: FSMContext,
) -> None:
    if message.text and message.text.startswith("/"):
        return
    if not has_health_consent(message.from_user.id):
        await state.clear()
        await send_health_entrypoint(bot, message.chat.id, message.from_user.id)
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("Описание не должно быть пустым. Опиши симптомы своими словами.")
        return
    data = await state.get_data()
    level = int(data.get("health_symptom_level", 0))
    date_str = local_today_for_user(message.from_user.id)
    upsert_symptom_log(message.from_user.id, date_str, level, text)
    await state.clear()
    await message.answer(
        "Симптомы записаны.\n\n"
        f"Уровень: <b>{level}/10</b>\n"
        f"Описание: {html.escape(text)}",
        reply_markup=health_menu_kb(),
    )


@dp.message(HealthSymptomState.waiting_text)
async def health_symptom_text_non_text(message: Message) -> None:
    await message.answer("Пока нужно текстовое описание симптомов.")


@dp.callback_query(F.data == "health_meds")
async def cb_health_meds(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    await state.clear()
    await query.answer()
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await send_health_medications_menu(bot, query.message.chat.id)


@dp.callback_query(F.data == "health_med_add")
async def cb_health_med_add(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    await state.set_state(HealthMedicationState.add_name)
    await query.answer()
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await bot.send_message(
        query.message.chat.id,
        HEALTH_MED_NAME_PROMPT,
        reply_markup=health_cancel_kb(),
    )


@dp.message(HealthMedicationState.add_name, F.text)
async def health_med_add_name(message: Message, state: FSMContext) -> None:
    if message.text and message.text.startswith("/"):
        return
    name = (message.text or "").strip()
    if not name:
        await message.answer("Название не должно быть пустым.")
        return
    await state.update_data(health_med_name=name)
    await state.set_state(HealthMedicationState.add_dosage)
    await message.answer(HEALTH_MED_DOSAGE_PROMPT, reply_markup=health_cancel_kb())


@dp.message(HealthMedicationState.add_dosage, F.text)
async def health_med_add_dosage(
    message: Message,
    bot: Bot,
    state: FSMContext,
) -> None:
    if message.text and message.text.startswith("/"):
        return
    if not has_health_consent(message.from_user.id):
        await state.clear()
        await send_health_entrypoint(bot, message.chat.id, message.from_user.id)
        return
    dosage = (message.text or "").strip()
    if not dosage:
        await message.answer("Дозировка не должна быть пустой.")
        return
    data = await state.get_data()
    name = str(data.get("health_med_name") or "").strip()
    if not name:
        await state.clear()
        await send_health_medications_menu(bot, message.chat.id)
        return
    add_health_medication(message.from_user.id, name, dosage)
    await state.clear()
    await message.answer(
        f"Препарат добавлен: <b>{html.escape(name)}</b>, {html.escape(dosage)}.",
        reply_markup=health_meds_kb(),
    )


@dp.message(HealthMedicationState.add_name)
@dp.message(HealthMedicationState.add_dosage)
async def health_med_non_text(message: Message) -> None:
    await message.answer("Пока нужно отправить текст.")


@dp.callback_query(F.data.in_({"health_med_taken", "health_med_missed"}))
async def cb_health_med_pick_status(query: CallbackQuery, bot: Bot) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    action = "taken" if query.data == "health_med_taken" else "missed"
    medications = get_active_health_medications(query.from_user.id)
    await query.answer()
    with suppress(TelegramBadRequest):
        await query.message.delete()
    if not medications:
        await bot.send_message(
            query.message.chat.id,
            "Сначала добавь препарат в дневник.",
            reply_markup=health_meds_kb(),
        )
        return
    prompt = (
        "Выбери препарат, приём которого хочешь отметить."
        if action == "taken"
        else "Выбери препарат, пропуск которого хочешь отметить."
    )
    await bot.send_message(
        query.message.chat.id,
        prompt,
        reply_markup=health_medication_select_kb(medications, action),
    )


@dp.callback_query(F.data.startswith("health_medlog:"))
async def cb_health_med_log(query: CallbackQuery, bot: Bot) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[1] not in {"taken", "missed"}:
        await query.answer("Не удалось отметить препарат", show_alert=True)
        return
    status = parts[1]
    try:
        medication_id = int(parts[2])
    except ValueError:
        await query.answer("Не удалось отметить препарат", show_alert=True)
        return
    date_str = local_today_for_user(query.from_user.id)
    if not upsert_health_medication_log(query.from_user.id, medication_id, date_str, status):
        await query.answer("Препарат не найден", show_alert=True)
        return
    await query.answer("Записано ✅")
    text = (
        "Отметил приём препарата."
        if status == "taken"
        else "Отметил пропуск препарата."
    )
    try:
        await query.message.edit_text(text, reply_markup=health_meds_kb())
    except TelegramBadRequest:
        with suppress(TelegramBadRequest):
            await query.message.delete()
        await bot.send_message(query.message.chat.id, text, reply_markup=health_meds_kb())


@dp.callback_query(F.data == "health_med_list")
async def cb_health_med_list(query: CallbackQuery, bot: Bot) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    medications = get_active_health_medications(query.from_user.id)
    await query.answer()
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await bot.send_message(
        query.message.chat.id,
        render_health_medications_list(medications),
        reply_markup=health_meds_kb(),
    )


@dp.callback_query(F.data == "health_weekly")
async def cb_health_weekly(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await ensure_health_callback_access(query, bot):
        return
    await state.clear()
    await query.answer()
    await query.message.answer("Собираю PDF-сводку за последние 7 дней...")
    await send_weekly_health_report(
        bot,
        query.from_user.id,
        chat_id=query.message.chat.id,
        generated_by="manual",
    )


@dp.callback_query(F.data == "health_delete")
async def cb_health_delete(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await query.answer()
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await query.message.answer(
        HEALTH_DELETE_CONFIRM_TEXT,
        reply_markup=health_delete_confirm_kb(),
    )


@dp.callback_query(F.data == "health_delete_yes")
async def cb_health_delete_yes(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    delete_health_diary_data(query.from_user.id)
    await query.answer("Удалено")
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await bot.send_message(
        query.message.chat.id,
        "Ваши данные дневника здоровья удалены.",
        reply_markup=back_to_menu_kb(),
    )


@dp.callback_query(F.data == "health_delete_cancel")
async def cb_health_delete_cancel(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer("Отмена")
    with suppress(TelegramBadRequest):
        await query.message.delete()
    await send_health_entrypoint(bot, query.message.chat.id, query.from_user.id)


@dp.callback_query(F.data.startswith("anx_"))
async def cb_anxiety_daily(query: CallbackQuery, bot: Bot) -> None:
    """Handler for the daily 21:00 broadcast buttons."""
    value = int(query.data.removeprefix("anx_"))
    user_id = query.from_user.id
    add_anxiety_log(user_id, value)
    await query.answer("Записано ✅")
    try:
        await query.message.edit_text(
            f"✅ Записал: <b>{value}/10</b>\n\nДо встречи завтра в 21:00 🌙"
        )
    except TelegramBadRequest:
        pass
    await maybe_send_30d_summary(bot, user_id)


async def maybe_send_30d_summary(bot: Bot, user_id: int) -> None:
    """Send 30-day anxiety summary if user has been logging for ≥30 days."""
    if is_30d_summary_sent(user_id):
        return
    first_log = get_first_anxiety_log_date(user_id)
    if not first_log:
        return
    try:
        first_dt = datetime.strptime(first_log, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        logging.warning("Could not parse first log date: %s", first_log)
        return
    if (datetime.utcnow() - first_dt).days < 30:
        return
    stats = get_anxiety_stats(user_id, days=30)
    if stats["count"] == 0:
        return
    avg = stats["avg"]
    text = (
        "<b>📊 Твоя 30-дневная сводка</b>\n\n"
        f"За последние 30 дней ты сделал(а) <b>{stats['count']}</b> замеров.\n\n"
        f"Средний уровень тревоги: <b>{avg:.1f}/10</b>\n"
        f"Минимум: <b>{stats['min']}/10</b>\n"
        f"Максимум: <b>{stats['max']}/10</b>\n\n"
        "Продолжай отслеживать — это помогает увидеть динамику и даёт "
        "ощущение контроля над своим состоянием."
    )
    try:
        await bot.send_message(user_id, text)
        mark_30d_summary_sent(user_id)
    except Exception as exc:
        logging.warning("Failed to send 30d summary to %s: %s", user_id, exc)


@dp.callback_query(F.data == "profile")
async def cb_profile(query: CallbackQuery, bot: Bot) -> None:
    await query.answer()
    await query.message.delete()
    text = build_profile_text(query.from_user.id)
    photo = FSInputFile(BASE_DIR / PROFILE_IMAGE)
    await bot.send_photo(
        chat_id=query.message.chat.id,
        photo=photo,
        caption=text,
        reply_markup=back_to_menu_kb(),
    )


# ===== Referrals =====


def referral_kb(share_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Поделиться ссылкой", url=share_url)],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")],
        ]
    )


def build_referral_text(user_id: int, link: str) -> str:
    stats = get_referral_stats(user_id, bonus_days_per_referral=REFERRAL_BONUS_DAYS)
    count = stats["count"]
    days = stats["bonus_days_total"]
    return (
        f"<b>👥 Пригласи друга — получи {REFERRAL_BONUS_DAYS} дней подписки</b>\n\n"
        f"За каждого друга, который перейдёт по твоей ссылке "
        f"и оформит подписку — ты получишь "
        f"<b>+{REFERRAL_BONUS_DAYS} дней</b> к своей подписке.\n\n"
        f"<b>🔗 Твоя ссылка:</b>\n"
        f"<code>{link}</code>\n\n"
        f"📊 Приглашено друзей: <b>{count}</b>\n"
        f"🎁 Бонусом получено: <b>{days} дней</b>"
    )


@dp.callback_query(F.data == "referral")
async def cb_referral(query: CallbackQuery, bot: Bot) -> None:
    await query.answer()
    user_id = query.from_user.id
    username = await get_bot_username(bot)
    if not username:
        await query.answer(
            "Не удалось сформировать ссылку. Напиши в @cozymind_support",
            show_alert=True,
        )
        return
    link = f"https://t.me/{username}?start=ref_{user_id}"
    share_text = (
        "Я тут залип в боте CozyMind — психотерапевтическая поддержка "
        "по подписке (КПТ/ACT, AI-ассистент, помощь при тревоге). Заценишь?"
    )
    share_url = (
        "https://t.me/share/url?"
        f"url={quote(link)}&text={quote(share_text)}"
    )
    text = build_referral_text(user_id, link)
    try:
        await query.message.delete()
    except TelegramBadRequest:
        pass
    photo = FSInputFile(BASE_DIR / REFERRAL_IMAGE)
    await bot.send_photo(
        chat_id=query.message.chat.id,
        photo=photo,
        caption=text,
        reply_markup=referral_kb(share_url),
    )


# ===== Therapy (AI chat with Cozy) =====


def therapy_intro_kb(has_history: bool, has_homework: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_history:
        rows.append([InlineKeyboardButton(text="✨ Продолжить сессию", callback_data="therapy_start")])
        rows.append([InlineKeyboardButton(text="🆕 Очистить историю", callback_data="therapy_reset")])
    else:
        rows.append([InlineKeyboardButton(text="✨ Начать сессию", callback_data="therapy_start")])
    if has_homework:
        rows.append([InlineKeyboardButton(text="📌 Моя домашка", callback_data="therapy_homework_view")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back_to_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def therapy_session_kb(assistant_message_id: Optional[int] = None) -> InlineKeyboardMarkup:
    """Buttons attached to each AI reply during the session."""
    rows: list[list[InlineKeyboardButton]] = []
    if assistant_message_id:
        rows.append(
            [
                InlineKeyboardButton(
                    text="👍 Помогло",
                    callback_data=f"therapy_fb:helped:{assistant_message_id}",
                ),
                InlineKeyboardButton(
                    text="😕 Не помогло",
                    callback_data=f"therapy_fb:not_helped:{assistant_message_id}",
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔄 По-другому",
                    callback_data=f"therapy_fb:rephrase:{assistant_message_id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="✋ Завершить сессию", callback_data="therapy_end")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def therapy_homework_suggestion_kb(homework_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Сохранить домашку",
                    callback_data=f"therapy_hw_save:{homework_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Не сейчас",
                    callback_data=f"therapy_hw_dismiss:{homework_id}",
                )
            ],
        ]
    )


def therapy_homework_active_kb(homework_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Выполнил",
                    callback_data=f"therapy_hw_done:{homework_id}",
                ),
                InlineKeyboardButton(
                    text="⏭ Пропустить",
                    callback_data=f"therapy_hw_skip:{homework_id}",
                ),
            ],
            [InlineKeyboardButton(text="⬅️ Назад в терапию", callback_data="therapy")],
        ]
    )


def therapy_homework_followup_kb(homework_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Получилось",
                    callback_data=f"therapy_hw_fu_done:{homework_id}",
                ),
                InlineKeyboardButton(
                    text="😕 Не вышло",
                    callback_data=f"therapy_hw_fu_notyet:{homework_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🪶 Хочу шаг проще",
                    callback_data=f"therapy_hw_fu_easier:{homework_id}",
                )
            ],
        ]
    )


def therapy_homework_retry_kb(homework_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🪶 Хочу шаг проще",
                    callback_data=f"therapy_hw_fu_easier:{homework_id}",
                )
            ],
            [InlineKeyboardButton(text="⬅️ В терапию", callback_data="therapy")],
        ]
    )


def extract_homework_step(text: str) -> str:
    match = THERAPY_HOMEWORK_STEP_RE.search(text or "")
    if not match:
        return ""
    step = re.sub(r"<[^>]+>", "", match.group(1) or "")
    step = re.sub(r"\s+", " ", step).strip(" \n\r\t-—")
    return step


def render_therapy_homework(homework: dict[str, object], *, saved: bool = False) -> str:
    focus_key = str(homework.get("focus_key") or "")
    focus_label = THERAPY_FOCUS_LABELS.get(focus_key, "")
    status = str(homework.get("status") or "")
    lines = ["<b>📌 Домашка от Cozy</b>", "", str(homework.get("task_text") or "").strip()]
    if focus_label:
        lines.append("")
        lines.append(f"<i>Фокус: {focus_label}</i>")
    if saved or status == "active":
        lines.append("")
        lines.append("<i>Сохранил это как маленький шаг до следующего раза.</i>")
    elif status == "done":
        lines.append("")
        lines.append("<i>✅ Отмечено как выполненное.</i>")
    elif status == "skipped":
        lines.append("")
        lines.append("<i>⏭ Домашка пропущена. Ничего страшного, можно взять новую позже.</i>")
    return "\n".join(lines)


def build_therapy_homework_followup_text(homework: dict[str, object]) -> str:
    return (
        "<b>🌱 Как у тебя с домашкой?</b>\n\n"
        "В прошлый раз ты сохранил(а) себе маленький шаг:\n\n"
        f"{str(homework.get('task_text') or '').strip()}\n\n"
        "Как с ним получилось?"
    )


async def typing_indicator(bot: Bot, chat_id: int, action: str = "typing") -> None:
    while True:
        try:
            await bot.send_chat_action(chat_id=chat_id, action=action)
        except Exception:
            pass
        await asyncio.sleep(TYPING_ACTION_INTERVAL)


async def stop_background_task(task: Optional[asyncio.Task]) -> None:
    if not task:
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


def typing_delay_for_text(text: str) -> float:
    plain = HTML_TAG_RE.sub("", text or "").strip()
    if not plain:
        return 0.8
    return max(0.8, min(3.2, len(plain) / 70.0))


def typing_frames_for_text(text: str) -> list[str]:
    plain = HTML_TAG_RE.sub("", text or "").strip()
    if not plain:
        return ["..."]

    frames = [".", "..", "..."]
    length = len(plain)
    target_steps = max(8, min(24, math.ceil(length / 10)))
    positions: list[int] = []
    for index in range(1, target_steps + 1):
        pos = max(1, round(length * index / target_steps))
        if pos > length:
            pos = length
        if not positions or pos != positions[-1]:
            positions.append(pos)

    for pos in positions:
        frames.append(plain[:pos])
    return frames


async def send_streamed_text(
    bot: Bot,
    chat_id: int,
    final_html: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> Message:
    frames = typing_frames_for_text(final_html)
    total_duration = max(1.4, min(5.2, typing_delay_for_text(final_html) + 0.6))

    sent = await bot.send_message(chat_id, frames[0])
    if len(frames) == 1:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=sent.message_id,
            text=final_html,
            reply_markup=reply_markup,
        )
        return sent

    frame_delay = total_duration / max(1, len(frames) - 1)
    for frame in frames[1:]:
        await asyncio.sleep(frame_delay)
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=sent.message_id,
                text=frame,
            )
        except TelegramBadRequest:
            pass

    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=sent.message_id,
            text=final_html,
            reply_markup=reply_markup,
        )
    except TelegramBadRequest:
        await bot.send_message(chat_id, final_html, reply_markup=reply_markup)
    return sent


async def send_therapy_intro(
    bot: Bot,
    chat_id: int,
    user_id: int,
    focus_label: str = "",
) -> None:
    has_history = count_therapy_messages(user_id) > 0
    active_homework = get_active_therapy_homework(user_id)
    text = THERAPY_INTRO + (THERAPY_HISTORY_HINT if has_history else "")
    if active_homework:
        text += THERAPY_HOMEWORK_HINT
    if focus_label:
        text += f"\n\n<i>Сейчас выбрано: {focus_label}.</i>"
    photo = FSInputFile(BASE_DIR / THERAPY_IMAGE)
    await bot.send_photo(
        chat_id=chat_id,
        photo=photo,
        caption=text,
        reply_markup=therapy_intro_kb(has_history, has_homework=bool(active_homework)),
    )


@dp.callback_query(F.data == "therapy")
async def cb_therapy(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await gate_paid(query, bot, "🧠 Терапия"):
        return
    await state.clear()
    await query.answer()
    await query.message.delete()
    await send_therapy_disorder_picker(bot, query.message.chat.id)


@dp.callback_query(F.data.startswith("therapy_focus:"))
async def cb_therapy_focus(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await gate_paid(query, bot, "🧠 Терапия"):
        return
    await query.answer()
    focus_key = query.data.split(":", 1)[1]
    focus_label = THERAPY_FOCUS_LABELS.get(focus_key)
    if not focus_label:
        await query.answer("Не удалось выбрать фокус сессии", show_alert=True)
        return
    await state.update_data(therapy_focus=focus_key)
    try:
        await query.message.delete()
    except TelegramBadRequest:
        pass
    await send_therapy_intro(
        bot,
        query.message.chat.id,
        query.from_user.id,
        focus_label=focus_label,
    )


@dp.callback_query(F.data == "therapy_homework_view")
async def cb_therapy_homework_view(query: CallbackQuery, bot: Bot) -> None:
    if not await gate_paid(query, bot, "🧠 Терапия"):
        return
    await query.answer()
    homework = get_active_therapy_homework(query.from_user.id)
    if not homework:
        await query.answer("Сохранённой домашки сейчас нет.", show_alert=True)
        return
    try:
        await query.message.delete()
    except TelegramBadRequest:
        pass
    await bot.send_message(
        query.message.chat.id,
        render_therapy_homework(homework, saved=True),
        reply_markup=therapy_homework_active_kb(int(homework["id"])),
    )


@dp.callback_query(F.data == "therapy_reset")
async def cb_therapy_reset(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    user_id = query.from_user.id
    if not await gate_paid(query, bot, "🧠 Терапия"):
        return
    data = await state.get_data()
    therapy_focus = data.get("therapy_focus")
    await state.clear()
    if therapy_focus:
        await state.update_data(therapy_focus=therapy_focus)
    deleted = clear_therapy_history(user_id)
    clear_therapy_memory(user_id)
    await query.answer(f"История и память очищены ({deleted} сообщений) ✓", show_alert=True)
    try:
        await query.message.delete()
    except TelegramBadRequest:
        pass
    await send_therapy_intro(
        bot,
        query.message.chat.id,
        user_id,
        focus_label=THERAPY_FOCUS_LABELS.get(therapy_focus, ""),
    )


@dp.callback_query(F.data == "therapy_start")
async def cb_therapy_start(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    user_id = query.from_user.id
    if not await gate_paid(query, bot, "🧠 Терапия"):
        return
    await query.answer()
    if not ai.is_configured():
        try:
            await query.message.edit_caption(
                caption=THERAPY_NOT_CONFIGURED,
                reply_markup=back_to_menu_kb(),
            )
        except TelegramBadRequest:
            await query.message.answer(THERAPY_NOT_CONFIGURED, reply_markup=back_to_menu_kb())
        return

    await state.set_state(TherapyState.chatting)
    data = await state.get_data()
    focus_key = data.get("therapy_focus")
    focus_label = THERAPY_FOCUS_LABELS.get(focus_key, "")
    await state.update_data(session_transcript=[], session_had_crisis=False)
    has_history = count_therapy_messages(user_id) > 0
    if has_history:
        opening = (
            "<b>✨ Продолжаем</b>\n\n"
            "Я помню наш предыдущий разговор. С чего начнём сегодня? "
            "Что сейчас чувствуешь?"
        )
    else:
        opening = (
            "<b>✨ Сессия началась</b>\n\n"
            "Я слушаю. Опиши что сейчас тревожит, какие мысли крутятся, "
            "что произошло. Не торопись — пиши как удобно. 💚"
        )
    if focus_label:
        opening += f"\n\n<i>Фокус этой сессии: {focus_label}.</i>"
    log_audit_event(
        user_id,
        "therapy_session_started",
        {
            "focus_key": focus_key or "",
            "focus_label": focus_label,
            "has_history": bool(has_history),
        },
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    try:
        await query.message.delete()
    except TelegramBadRequest:
        pass
    await bot.send_message(
        query.message.chat.id,
        opening,
        reply_markup=therapy_session_kb(),
    )


@dp.callback_query(F.data == "therapy_end")
async def cb_therapy_end(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    user_id = query.from_user.id
    state_data = await state.get_data()
    session_transcript = list(state_data.get("session_transcript") or [])
    focus_key = state_data.get("therapy_focus")
    focus_label = THERAPY_FOCUS_LABELS.get(focus_key, "")
    session_had_crisis = bool(state_data.get("session_had_crisis"))
    await state.clear()
    await query.answer("Сессия завершена ✓")
    try:
        await query.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass

    wrapup_text = ""
    if session_transcript and ai.is_configured():
        profile = build_profile_summary(user_id)
        if focus_label:
            if profile:
                profile += "\n"
            profile += f"Текущий фокус завершённой сессии: {focus_label}"
        long_term_memory = get_long_term_memory_text(user_id)
        typing_task = asyncio.create_task(
            typing_indicator(bot, query.message.chat.id)
        )

        wrapup_result = await ai.get_therapy_wrapup(
            session_history=session_transcript,
            profile_summary=profile,
            long_term_memory=long_term_memory,
        )
        wrapup_text = (wrapup_result.get("reply") or "").strip()
        if wrapup_result.get("error"):
            logging.warning(
                "Therapy wrapup AI error for user %s: %s",
                user_id,
                wrapup_result["error"],
            )
            wrapup_text = ""

        await stop_background_task(typing_task)

    closing = "<b>👋 Сессия завершена</b>\n\n"
    if wrapup_text:
        closing += wrapup_text + "\n\n<i>Когда захочешь, можешь вернуться в терапию снова.</i>"
    else:
        closing += "Я тут, когда снова понадоблюсь. Береги себя 💚"

    await send_streamed_text(
        bot,
        query.message.chat.id,
        closing,
        reply_markup=back_to_menu_kb(),
    )
    log_audit_event(
        user_id,
        "therapy_session_ended",
        {
            "focus_key": focus_key or "",
            "focus_label": focus_label,
            "session_had_crisis": bool(session_had_crisis),
            "transcript_pairs": max(0, len(session_transcript) // 2),
            "wrapup_generated": bool(wrapup_text),
        },
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )

    homework_step = ""
    if not session_had_crisis and wrapup_text:
        homework_step = extract_homework_step(wrapup_text)
    if homework_step:
        homework_id = create_therapy_homework(
            user_id=user_id,
            task_text=homework_step,
            focus_key=focus_key or "",
        )
        if homework_id:
            homework = get_therapy_homework(homework_id)
            if homework:
                await bot.send_message(
                    query.message.chat.id,
                    render_therapy_homework(homework),
                    reply_markup=therapy_homework_suggestion_kb(homework_id),
                )


@dp.message(TherapyState.chatting, F.text)
async def cb_therapy_message(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    user_id = message.from_user.id
    user_text = (message.text or "").strip()
    if not user_text:
        return
    if user_text.startswith("/"):
        # Allow /menu, /start to escape session
        await state.clear()
        return

    if not ai.is_configured():
        await message.answer(THERAPY_NOT_CONFIGURED, reply_markup=back_to_menu_kb())
        await state.clear()
        return

    # Fetch history BEFORE we add the new user message
    history = get_recent_therapy_messages(user_id, limit=THERAPY_HISTORY_FETCH_LIMIT)
    profile = build_profile_summary(user_id)
    state_data = await state.get_data()
    focus_key = state_data.get("therapy_focus")
    focus_label = THERAPY_FOCUS_LABELS.get(focus_key)
    session_transcript = list(state_data.get("session_transcript") or [])
    session_had_crisis = bool(state_data.get("session_had_crisis"))
    if focus_label:
        if profile:
            profile += "\n"
        profile += f"Текущий фокус сессии: {focus_label}"
    long_term_memory = get_long_term_memory_text(user_id)

    # Persist user message
    add_therapy_message(user_id, "user", user_text[:4000])

    typing_task = asyncio.create_task(
        typing_indicator(bot, message.chat.id)
    )

    result = await ai.get_therapy_reply(
        user_message=user_text,
        profile_summary=profile,
        history=history,
        long_term_memory=long_term_memory,
    )

    if result.get("error"):
        logging.warning("AI error for user %s: %s", user_id, result["error"])
        await stop_background_task(typing_task)
        await message.answer(THERAPY_AI_DOWN)
        return

    reply = result.get("reply", "").strip()
    is_crisis = bool(result.get("crisis"))
    await stop_background_task(typing_task)

    # Persist AI reply
    assistant_message_id = add_therapy_message(
        user_id, "assistant", reply, is_crisis=is_crisis
    )
    refresh_long_term_memory(user_id, crisis_event=is_crisis)
    session_transcript.extend(
        [
            {"role": "user", "content": user_text[:4000]},
            {"role": "assistant", "content": reply[:4000]},
        ]
    )
    await state.update_data(
        session_transcript=session_transcript[-12:],
        session_had_crisis=session_had_crisis or is_crisis,
    )

    await send_streamed_text(
        bot,
        message.chat.id,
        reply,
        reply_markup=therapy_session_kb(assistant_message_id=assistant_message_id),
    )

    # Crisis routing — alert managers + show emergency screen
    if is_crisis:
        mark_crisis_in_long_term_memory(user_id)
        username = f" (@{message.from_user.username})" if message.from_user.username else ""
        await notify_admin(
            f"<b>🆘 КРИЗИС в Терапии (AI зафиксировал)</b>\n\n"
            f"От: <a href=\"tg://user?id={user_id}\">{message.from_user.full_name}</a>{username}\n"
            f"ID: <code>{user_id}</code>\n\n"
            f"<b>Сообщение юзера:</b>\n{user_text[:1000]}\n\n"
            f"<b>Ответ Cozy:</b>\n{reply[:1500]}\n\n"
            f"⚠️ Свяжись с человеком как можно скорее.",
            kind="ai_crisis",
            user_id=user_id,
        )
        # Surface the crisis flow with hotlines + claim
        await send_emergency(bot, message.chat.id)


@dp.message(TherapyState.chatting)
async def cb_therapy_non_text(message: Message) -> None:
    """Catch non-text messages (photo, voice, sticker) during chat."""
    if message.text and message.text.startswith("/"):
        return
    await message.answer(THERAPY_NOT_TEXT)


@dp.callback_query(F.data.startswith("therapy_hw_save:"))
async def cb_therapy_homework_save(query: CallbackQuery, bot: Bot) -> None:
    await query.answer()
    try:
        homework_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось сохранить домашку.", show_alert=True)
        return
    if not save_therapy_homework(homework_id):
        await query.answer("Эта домашка уже недоступна.", show_alert=True)
        return
    homework = get_therapy_homework(homework_id)
    if not homework:
        await query.answer("Не удалось открыть домашку.", show_alert=True)
        return
    try:
        await query.message.edit_text(
            render_therapy_homework(homework, saved=True),
            reply_markup=therapy_homework_active_kb(homework_id),
        )
    except TelegramBadRequest:
        await bot.send_message(
            query.message.chat.id,
            render_therapy_homework(homework, saved=True),
            reply_markup=therapy_homework_active_kb(homework_id),
        )


@dp.callback_query(F.data.startswith("therapy_hw_dismiss:"))
async def cb_therapy_homework_dismiss(query: CallbackQuery) -> None:
    await query.answer()
    try:
        homework_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось скрыть домашку.", show_alert=True)
        return
    dismiss_therapy_homework(homework_id)
    try:
        await query.message.edit_text(
            "<b>🤍 Без проблем</b>\n\n"
            "Домашку сейчас не сохраняю. Если захочешь, в следующей сессии Cozy предложит новую.",
            reply_markup=back_to_menu_kb(),
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("therapy_hw_done:"))
async def cb_therapy_homework_done(query: CallbackQuery) -> None:
    await query.answer("Отлично ✓")
    try:
        homework_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось отметить домашку.", show_alert=True)
        return
    if not complete_therapy_homework(homework_id):
        await query.answer("Эта домашка уже недоступна.", show_alert=True)
        return
    homework = get_therapy_homework(homework_id)
    if not homework:
        return
    try:
        await query.message.edit_text(
            render_therapy_homework(homework),
            reply_markup=back_to_menu_kb(),
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("therapy_hw_skip:"))
async def cb_therapy_homework_skip(query: CallbackQuery) -> None:
    await query.answer()
    try:
        homework_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось пропустить домашку.", show_alert=True)
        return
    if not skip_therapy_homework(homework_id):
        await query.answer("Эта домашка уже недоступна.", show_alert=True)
        return
    homework = get_therapy_homework(homework_id)
    if not homework:
        return
    try:
        await query.message.edit_text(
            render_therapy_homework(homework),
            reply_markup=back_to_menu_kb(),
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("therapy_fb:"))
async def cb_therapy_feedback(query: CallbackQuery, bot: Bot) -> None:
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer("Не удалось сохранить оценку.", show_alert=True)
        return
    _, feedback, assistant_id_raw = parts
    try:
        assistant_message_id = int(assistant_id_raw)
    except ValueError:
        await query.answer("Не удалось сохранить оценку.", show_alert=True)
        return
    if feedback not in {"helped", "not_helped", "rephrase"}:
        await query.answer("Неизвестная оценка.", show_alert=True)
        return

    save_therapy_feedback(
        user_id=query.from_user.id,
        assistant_message_id=assistant_message_id,
        feedback=feedback,
    )

    try:
        await query.message.edit_reply_markup(reply_markup=therapy_session_kb())
    except TelegramBadRequest:
        pass

    if feedback == "helped":
        await query.answer("Супер, спасибо 💚")
        return

    if feedback == "not_helped":
        await query.answer("Спасибо, это полезно")
        await bot.send_message(
            query.message.chat.id,
            "<i>Понял. Если хочешь, напиши одним сообщением, что именно не попало: "
            "слишком общо, не по теме, слишком длинно или слишком мягко — я подстроюсь.</i>",
            reply_markup=therapy_session_kb(),
        )
        return

    await query.answer("Окей, давай по-другому")
    await bot.send_message(
        query.message.chat.id,
        "<i>Напиши одним сообщением, как тебе было бы полезнее: короче, мягче, "
        "конкретнее или попроще — и я отвечу иначе.</i>",
        reply_markup=therapy_session_kb(),
    )


@dp.callback_query(F.data.startswith("therapy_hw_fu_done:"))
async def cb_therapy_homework_followup_done(query: CallbackQuery) -> None:
    try:
        homework_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось отметить домашку.", show_alert=True)
        return
    if not complete_therapy_homework(homework_id):
        await query.answer("Эта домашка уже недоступна.", show_alert=True)
        return
    await query.answer("Класс ✓")
    homework = get_therapy_homework(homework_id)
    if not homework:
        return
    try:
        await query.message.edit_text(
            "<b>🌟 Отлично</b>\n\n"
            "Ты сделал(а) этот шаг — это уже движение вперёд.\n\n"
            + render_therapy_homework(homework),
            reply_markup=back_to_menu_kb(),
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("therapy_hw_fu_notyet:"))
async def cb_therapy_homework_followup_notyet(query: CallbackQuery) -> None:
    try:
        homework_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось обработать ответ.", show_alert=True)
        return
    await query.answer("Ничего страшного")
    try:
        await query.message.edit_text(
            "<b>🤍 Ничего страшного</b>\n\n"
            "Домашки не всегда получаются с первого раза. Можно вернуться к этому шагу позже "
            "или попросить у Cozy более мягкий вариант.",
            reply_markup=therapy_homework_retry_kb(homework_id),
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("therapy_hw_fu_easier:"))
async def cb_therapy_homework_followup_easier(query: CallbackQuery) -> None:
    try:
        homework_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer("Не удалось обработать ответ.", show_alert=True)
        return
    await query.answer("Сделаем мягче")
    skip_therapy_homework(homework_id)
    try:
        await query.message.edit_text(
            "<b>🪶 Окей</b>\n\n"
            "Эту домашку убрал. Вернись в терапию, и Cozy подберёт шаг попроще под твоё состояние сейчас.",
            reply_markup=back_to_menu_kb(),
        )
    except TelegramBadRequest:
        pass


# ===== Pricing & payments =====


@dp.callback_query(F.data == "pricing")
async def cb_pricing(query: CallbackQuery, bot: Bot) -> None:
    await query.answer()
    await query.message.delete()
    await send_pricing(bot, query.message.chat.id, query.from_user.id)


@dp.callback_query(F.data.startswith("buy:"))
async def cb_buy(query: CallbackQuery, bot: Bot) -> None:
    """User clicked 'Купить' — create Lava invoice and show payment URL."""
    user_id = query.from_user.id
    periodicity = query.data.split(":", 1)[1] if query.data else "MONTHLY"
    if periodicity not in lava.VALID_PERIODICITIES:
        periodicity = "MONTHLY"

    tariff_label, _expected_amount = TARIFF_LABELS.get(periodicity, ("подписка", 0))

    if is_subscribed(user_id):
        await query.answer("У тебя уже активна подписка ✅", show_alert=True)
        return

    if not lava.is_configured():
        await query.answer(
            "Платёжка временно недоступна. Напиши в @cozymind_support",
            show_alert=True,
        )
        return

    # Reuse existing pending invoice with same periodicity if recent (within last hour)
    existing = get_user_pending_payment(user_id)
    if (
        existing
        and existing.get("payment_url")
        and existing.get("periodicity") == periodicity
    ):
        try:
            created_at = datetime.fromisoformat(
                str(existing["created_at"]).replace("T", " ").split(".")[0]
            )
            age_seconds = (datetime.utcnow() - created_at).total_seconds()
        except (ValueError, AttributeError):
            age_seconds = 999999
        if age_seconds < 3600:  # < 1 hour old
            await query.answer()
            try:
                await query.message.edit_caption(
                    caption=(
                        f"<b>💳 Оплата подписки — {tariff_label}</b>\n\n"
                        "У тебя уже есть незавершённый счёт. "
                        "Перейди по ссылке ниже для оплаты, "
                        "после оплаты нажми «Я оплатил».\n\n"
                        f"<i>Сумма: {int(existing.get('amount') or 0)} {existing.get('currency') or 'RUB'}</i>"
                    ),
                    reply_markup=payment_pending_kb(existing["payment_url"]),
                )
            except TelegramBadRequest:
                pass
            return

    await query.answer("Создаю счёт...", show_alert=False)

    try:
        invoice = await lava.create_invoice(user_id=user_id, periodicity=periodicity)
    except Exception as exc:
        logging.exception("Lava create_invoice failed")
        await query.answer(
            f"Ошибка платёжки. Напиши в @cozymind_support\n{type(exc).__name__}",
            show_alert=True,
        )
        return

    invoice_id = invoice.get("id")
    payment_url = invoice.get("paymentUrl")
    status = invoice.get("status", "new")
    amount_total = invoice.get("amountTotal") or {}
    amount = float(amount_total.get("amount") or 0)
    currency = str(amount_total.get("currency") or "RUB")

    if not invoice_id or not payment_url:
        logging.error("Lava invoice missing id/url: %s", invoice)
        await query.answer(
            "Платёжка вернула странный ответ. Напиши в @cozymind_support",
            show_alert=True,
        )
        return

    create_payment(
        user_id=user_id,
        invoice_id=invoice_id,
        offer_id=lava.LAVA_OFFER_ID,
        amount=amount,
        currency=currency,
        periodicity=periodicity,
        status=status,
        payment_url=payment_url,
    )

    try:
        await query.message.edit_caption(
            caption=(
                f"<b>💳 Оплата подписки — {tariff_label}</b>\n\n"
                "1. Нажми <b>«Перейти к оплате»</b> — откроется страница Lava\n"
                "2. Оплати картой / СБП\n"
                "3. Вернись и нажми <b>«Я оплатил»</b>\n\n"
                f"<b>Сумма:</b> {int(amount)} {currency}\n"
                "<i>Подписка продлевается автоматически. "
                "Отменить можно в любой момент в личном кабинете Lava.</i>"
            ),
            reply_markup=payment_pending_kb(payment_url),
        )
    except TelegramBadRequest as exc:
        logging.warning("edit_caption failed: %s", exc)
        # Fallback — send new message
        await bot.send_message(
            chat_id=query.message.chat.id,
            text=(
                f"<b>💳 Оплата подписки — {tariff_label}</b>\n\n"
                f"Сумма: {int(amount)} {currency}\n"
                "Перейди по ссылке для оплаты:"
            ),
            reply_markup=payment_pending_kb(payment_url),
        )


@dp.callback_query(F.data == "check_payment")
async def cb_check_payment(query: CallbackQuery, bot: Bot) -> None:
    """User clicked 'Я оплатил — проверить' — poll Lava and activate if paid."""
    user_id = query.from_user.id

    pending = get_user_pending_payment(user_id)
    if not pending:
        # Maybe already activated by background poller
        if is_subscribed(user_id):
            await query.answer("Подписка уже активна ✅", show_alert=True)
            until = format_subscription_until(get_subscription_until(user_id))
            try:
                await query.message.edit_caption(
                    caption=(
                        f"<b>✅ Подписка активна</b>\n\n"
                        f"Действует до: <b>{until}</b>\n\n"
                        f"Спасибо что с нами 💚"
                    ),
                    reply_markup=payment_success_kb(),
                )
            except TelegramBadRequest:
                pass
            return
        await query.answer("Не нашли счёт. Сначала нажми «Купить»", show_alert=True)
        return

    invoice_id = pending["invoice_id"]

    try:
        invoice = await lava.check_invoice(invoice_id)
    except Exception as exc:
        logging.exception("Lava check_invoice failed")
        await query.answer(
            f"Не удалось проверить оплату. Попробуй ещё раз через минуту.\n{type(exc).__name__}",
            show_alert=True,
        )
        return

    status = str(invoice.get("status", "unknown"))

    if lava.is_paid(status):
        update_payment_status(invoice_id, status, mark_paid=True)
        days = lava.days_for_periodicity(pending.get("periodicity") or "MONTHLY")
        new_until_iso = extend_subscription(user_id, days=days)
        until_pretty = format_subscription_until(new_until_iso)
        await notify_admin(
            f"<b>💰 Новая оплата</b>\n\n"
            f"Юзер: <a href=\"tg://user?id={user_id}\">{query.from_user.full_name}</a>\n"
            f"ID: <code>{user_id}</code>\n"
            f"Тариф: {pending.get('periodicity')}\n"
            f"Сумма: {int(pending.get('amount') or 0)} {pending.get('currency') or 'RUB'}\n"
            f"Подписка активна до: {until_pretty}",
            kind="payment",
            user_id=user_id,
        )
        await trigger_referral_bonus(bot, user_id)
        await query.answer("✅ Оплата прошла! Подписка активна.", show_alert=True)
        try:
            await query.message.edit_caption(
                caption=(
                    f"<b>✅ Оплата прошла!</b>\n\n"
                    f"Подписка активна до: <b>{until_pretty}</b>\n\n"
                    f"Спасибо что с нами 💚\n"
                    f"Теперь у тебя полный доступ ко всем функциям бота."
                ),
                reply_markup=payment_success_kb(),
            )
        except TelegramBadRequest:
            pass
        return

    if lava.is_failed(status):
        update_payment_status(invoice_id, status, mark_paid=False)
        await query.answer(
            "Оплата не прошла или была отменена. Попробуй заново.",
            show_alert=True,
        )
        return

    # Still pending — update status and tell user to wait
    update_payment_status(invoice_id, status, mark_paid=False)
    await query.answer(
        "Оплата ещё не дошла 🕐\n\n"
        "Если только что оплатил — подожди 30 секунд и нажми ещё раз.\n"
        "Если ещё не оплачивал — нажми «💳 Перейти к оплате».",
        show_alert=True,
    )


# ===== Emergency handlers =====


@dp.callback_query(F.data == "emergency")
async def cb_emergency(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer()
    log_audit_event(
        query.from_user.id,
        "emergency_screen_opened",
        {
            "username": query.from_user.username or "",
            "full_name": query.from_user.full_name,
        },
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    await query.message.delete()
    await send_emergency(bot, query.message.chat.id)


@dp.callback_query(F.data == "em_yes")
async def cb_em_yes(query: CallbackQuery, bot: Bot) -> None:
    """User confirmed intent to harm self — alert admin and show recommendations."""
    user = query.from_user
    username = f" (@{user.username})" if user.username else ""
    mark_crisis_in_long_term_memory(user.id)
    await notify_admin(
        "<b>🚨 СРОЧНО: КРИЗИС</b>\n\n"
        "Пользователь нажал «Да» в разделе «Срочная помощь» — "
        "подтвердил намерение причинить себе вред.\n\n"
        f"От: <a href=\"tg://user?id={user.id}\">{user.full_name}</a>{username}\n"
        f"ID: <code>{user.id}</code>\n\n"
        "Свяжись с ним как можно скорее.",
        kind="crisis_yes",
        user_id=user.id,
    )
    log_audit_event(
        user.id,
        "emergency_intent_confirmed",
        {
            "username": user.username or "",
            "full_name": user.full_name,
        },
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    await query.answer()
    await query.message.delete()
    photo = FSInputFile(BASE_DIR / EMERGENCY_IMAGE)
    await bot.send_photo(
        chat_id=query.message.chat.id,
        photo=photo,
        caption=EMERGENCY_RECOMMENDATIONS_TEXT,
        reply_markup=emergency_can_follow_kb(),
    )


@dp.callback_query(F.data == "em_no")
async def cb_em_no(query: CallbackQuery, bot: Bot) -> None:
    """User said no — return to main menu."""
    await query.answer()
    log_audit_event(
        query.from_user.id,
        "emergency_intent_denied",
        {},
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    await query.message.delete()
    await send_main_menu(bot, query.message.chat.id)


@dp.callback_query(F.data == "em_can_yes")
async def cb_em_can_yes(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    """User can follow recommendations — start AI support conversation."""
    mark_crisis_in_long_term_memory(query.from_user.id)
    log_audit_event(
        query.from_user.id,
        "emergency_can_follow_yes",
        {},
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    await query.answer()
    await query.message.delete()
    if not ai.is_configured():
        await query.message.answer(
            EMERGENCY_AI_PLACEHOLDER_TEXT,
            reply_markup=back_to_menu_kb(),
        )
        return
    await state.set_state(CrisisState.chatting)
    await query.message.answer(
        CRISIS_SESSION_INTRO,
        reply_markup=crisis_session_kb(),
    )


@dp.callback_query(F.data == "em_can_no")
async def cb_em_can_no(query: CallbackQuery, bot: Bot) -> None:
    """User cannot follow recommendations — re-emphasise hotlines."""
    user = query.from_user
    username = f" (@{user.username})" if user.username else ""
    mark_crisis_in_long_term_memory(user.id)
    await notify_admin(
        "<b>🚨 КРИЗИС: пользователь не в состоянии следовать рекомендациям</b>\n\n"
        f"От: <a href=\"tg://user?id={user.id}\">{user.full_name}</a>{username}\n"
        f"ID: <code>{user.id}</code>\n\n"
        "Срочно свяжись.",
        kind="crisis_cant_follow",
        user_id=user.id,
    )
    log_audit_event(
        user.id,
        "emergency_can_follow_no",
        {
            "username": user.username or "",
            "full_name": user.full_name,
        },
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    await query.answer()
    await query.message.delete()
    await query.message.answer(
        EMERGENCY_CANNOT_FOLLOW_TEXT,
        reply_markup=back_to_menu_kb(),
    )


@dp.callback_query(F.data == "crisis_hotlines")
async def cb_crisis_hotlines(query: CallbackQuery) -> None:
    await query.answer()
    log_audit_event(
        query.from_user.id,
        "crisis_hotlines_shown",
        {},
        actor="system",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    await query.message.answer(
        CRISIS_HOTLINES_TEXT,
        reply_markup=crisis_session_kb(),
    )


@dp.callback_query(F.data == "crisis_end")
async def cb_crisis_end(query: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    await state.clear()
    await query.answer("Разговор завершён")
    log_audit_event(
        query.from_user.id,
        "crisis_chat_ended",
        {},
        actor="user",
        chat_id=query.message.chat.id,
        source_message_id=query.message.message_id,
    )
    try:
        await query.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await bot.send_message(
        query.message.chat.id,
        "<b>🫂 Разговор завершён</b>\n\n"
        "Если состояние снова обострится — нажми «🆘 СРОЧНАЯ ПОМОЩЬ» или напиши сюда ещё раз.\n\n"
        "Если станет опасно — <b>сразу звони 112</b>.",
        reply_markup=back_to_menu_kb(),
    )


@dp.message(CrisisState.chatting, F.text)
async def cb_crisis_message(message: Message, state: FSMContext, bot: Bot) -> None:
    user_id = message.from_user.id
    user_text = (message.text or "").strip()
    if not user_text:
        return
    if user_text.startswith("/"):
        await state.clear()
        return

    if not ai.is_configured():
        await message.answer(CRISIS_AI_DOWN, reply_markup=back_to_menu_kb())
        await state.clear()
        return

    history = get_recent_therapy_messages(user_id, limit=THERAPY_HISTORY_FETCH_LIMIT)
    profile = build_profile_summary(user_id)
    long_term_memory = get_long_term_memory_text(user_id)

    add_therapy_message(user_id, "user", user_text[:4000], is_crisis=True)

    typing_task = asyncio.create_task(
        typing_indicator(bot, message.chat.id)
    )

    result = await ai.get_crisis_support_reply(
        user_message=user_text,
        profile_summary=profile,
        history=history,
        long_term_memory=long_term_memory,
    )

    if result.get("error"):
        logging.warning("Crisis AI error for user %s: %s", user_id, result["error"])
        await stop_background_task(typing_task)
        await message.answer(CRISIS_AI_DOWN)
        return

    reply = result.get("reply", "").strip()
    await stop_background_task(typing_task)
    add_therapy_message(user_id, "assistant", reply, is_crisis=True)
    refresh_long_term_memory(user_id, crisis_event=True)

    await send_streamed_text(
        bot,
        message.chat.id,
        reply,
        reply_markup=crisis_session_kb(),
    )
    log_audit_event(
        user_id,
        "crisis_ai_reply_sent",
        {
            "user_text_hash": build_audit_payload_hash({"text": user_text[:4000]}),
            "reply_hash": build_audit_payload_hash({"reply": reply[:4000]}),
            "reply_length": len(reply),
        },
        actor="assistant",
        chat_id=message.chat.id,
        source_message_id=message.message_id,
    )

    if ai.detect_imminent_risk_in_input(user_text):
        username = f" (@{message.from_user.username})" if message.from_user.username else ""
        await notify_admin(
            f"<b>🚨 ЭСКАЛАЦИЯ КРИЗИСА В ЧАТЕ</b>\n\n"
            f"От: <a href=\"tg://user?id={user_id}\">{message.from_user.full_name}</a>{username}\n"
            f"ID: <code>{user_id}</code>\n\n"
            f"<b>Сообщение:</b>\n{user_text[:1200]}\n\n"
            "⚠️ Похоже на немедленный риск. Нужна как можно более быстрая реакция.",
            kind="crisis_escalation",
            user_id=user_id,
        )
        log_audit_event(
            user_id,
            "crisis_imminent_risk_detected",
            {
                "username": message.from_user.username or "",
                "full_name": message.from_user.full_name,
                "message_excerpt": user_text[:1200],
            },
            actor="system",
            chat_id=message.chat.id,
            source_message_id=message.message_id,
        )


@dp.message(CrisisState.chatting)
async def cb_crisis_non_text(message: Message) -> None:
    if message.text and message.text.startswith("/"):
        return
    await message.answer(CRISIS_NOT_TEXT, reply_markup=crisis_session_kb())


# ===== Ask psychiatrist handlers =====


@dp.callback_query(F.data == "ask_psychiatrist")
async def cb_ask_psychiatrist(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await gate_paid(query, bot, "🩺 Вопрос психиатру"):
        return
    await state.clear()
    await query.answer()
    await query.message.delete()
    await send_ask_psychiatrist(bot, query.message.chat.id)


@dp.callback_query(F.data == "ask_psy_start")
async def cb_ask_psy_start(query: CallbackQuery, state: FSMContext) -> None:
    await query.answer()
    await state.set_state(AskPsyState.waiting_question)
    await query.message.delete()
    await query.message.answer(ASK_PSY_PROMPT, reply_markup=ask_psy_cancel_kb())


@dp.message(AskPsyState.waiting_question, F.text)
async def ask_psy_receive(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    user = message.from_user
    profile = get_user(user.id) or {}

    # Build info block from questionnaire data (if any)
    if profile.get("questionnaire_completed"):
        profile_block = (
            "\n\n<b>Из анкеты:</b>\n"
            f"• Возраст: {profile.get('birth_date') or '—'}\n"
            f"• Пол: {profile.get('gender') or '—'}\n"
            f"• Город: {profile.get('city') or '—'}\n"
            f"• Рост/вес: {profile.get('height_weight') or '—'}\n"
            f"• Хр. заболевания: {profile.get('chronic_conditions') or '—'}\n"
            f"• Диагноз: {profile.get('diagnosis') or '—'}"
        )
    else:
        profile_block = "\n\n<i>Юзер не заполнял анкету.</i>"

    # Forward to admin
    username = f" (@{user.username})" if user.username else ""
    await notify_admin(
        "<b>🩺 Новый вопрос психиатру</b>\n\n"
        f"От: <a href=\"tg://user?id={user.id}\">{user.full_name}</a>{username}\n"
        f"ID: <code>{user.id}</code>\n\n"
        f"<b>Вопрос:</b>\n{message.html_text}"
        f"{profile_block}",
        kind="ask_psychiatrist",
        user_id=user.id,
    )
    log_audit_event(
        user.id,
        "ask_psychiatrist_submitted",
        {
            "username": user.username or "",
            "full_name": user.full_name,
            "question_text": message.html_text,
            "question_length": len(message.text or ""),
        },
        actor="user",
        chat_id=message.chat.id,
        source_message_id=message.message_id,
    )

    await message.answer(ASK_PSY_SENT, reply_markup=back_to_menu_kb())


@dp.callback_query(F.data == "ask_psy_cancel")
async def cb_ask_psy_cancel(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer("Отменено")
    await query.message.delete()
    await send_ask_psychiatrist(bot, query.message.chat.id)


# ===== Book psychiatrist handlers =====


@dp.callback_query(F.data == "book_psychiatrist")
async def cb_book_psychiatrist(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not await gate_paid(query, bot, "📝 Запись к психиатру"):
        return
    await state.clear()
    await query.answer()
    await query.message.delete()
    await send_book_psychiatrist(bot, query.message.chat.id)


@dp.callback_query(F.data == "bp_online")
async def cb_bp_online(query: CallbackQuery, bot: Bot) -> None:
    if not await gate_paid(query, bot, "📝 Запись к психиатру"):
        return
    await query.answer()
    await query.message.delete()
    await send_book_psychiatrist_online(bot, query.message.chat.id)


@dp.callback_query(F.data.startswith("bp_doctor:"))
async def cb_bp_doctor(query: CallbackQuery, bot: Bot) -> None:
    if not await gate_paid(query, bot, "📝 Запись к психиатру"):
        return
    await query.answer()
    await query.message.delete()
    doctor_key = (query.data or "").split(":", 1)[1]
    await send_book_psychiatrist_doctor(bot, query.message.chat.id, doctor_key)


async def _edit_bp_prompt(bot: Bot, chat_id: int, msg_id: int, text: str) -> None:
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=msg_id,
            text=text,
            reply_markup=bp_offline_cancel_kb(),
        )
    except TelegramBadRequest as exc:
        logging.warning("BP prompt edit failed: %s", exc)


@dp.callback_query(F.data == "bp_offline")
async def cb_bp_offline(query: CallbackQuery, state: FSMContext) -> None:
    if not await gate_paid(query, query.bot, "📝 Запись к психиатру"):
        return
    await query.answer()
    await query.message.delete()
    msg = await query.message.answer(
        BOOK_PSY_OFFLINE_PROMPT_CITY, reply_markup=bp_offline_cancel_kb()
    )
    await state.set_state(BookPsyState.city)
    await state.update_data(bp_data={}, msg_id=msg.message_id)


@dp.message(BookPsyState.city, F.text)
async def bp_city(message: Message, state: FSMContext, bot: Bot) -> None:
    city = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not city:
        return
    data = await state.get_data()
    bp_data = data.get("bp_data", {})
    bp_data["city"] = city
    await state.update_data(bp_data=bp_data)
    await state.set_state(BookPsyState.age)
    await _edit_bp_prompt(
        bot, message.chat.id, data["msg_id"], BOOK_PSY_OFFLINE_PROMPT_AGE
    )


@dp.message(BookPsyState.age, F.text)
async def bp_age(message: Message, state: FSMContext, bot: Bot) -> None:
    age = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not age:
        return
    data = await state.get_data()
    bp_data = data.get("bp_data", {})
    bp_data["age"] = age
    await state.update_data(bp_data=bp_data)
    await state.set_state(BookPsyState.description)
    await _edit_bp_prompt(
        bot, message.chat.id, data["msg_id"], BOOK_PSY_OFFLINE_PROMPT_DESC
    )


@dp.message(BookPsyState.description, F.text)
async def bp_description(message: Message, state: FSMContext, bot: Bot) -> None:
    desc = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not desc:
        return
    data = await state.get_data()
    bp_data = data.get("bp_data", {})
    bp_data["description"] = desc
    await state.clear()

    user = message.from_user
    username = f" (@{user.username})" if user.username else ""
    await notify_admin(
        "<b>🏥 Заявка на ОЧНЫЙ приём к психиатру</b>\n\n"
        f"От: <a href=\"tg://user?id={user.id}\">{user.full_name}</a>{username}\n"
        f"ID: <code>{user.id}</code>\n\n"
        f"<b>Город:</b> {bp_data.get('city', '—')}\n"
        f"<b>Возраст:</b> {bp_data.get('age', '—')}\n"
        f"<b>Что беспокоит:</b>\n{desc}",
        kind="book_offline",
        user_id=user.id,
    )
    log_audit_event(
        user.id,
        "book_psychiatrist_offline_submitted",
        {
            "username": user.username or "",
            "full_name": user.full_name,
            "city": bp_data.get("city", ""),
            "age": bp_data.get("age", ""),
            "description": desc,
        },
        actor="user",
        chat_id=message.chat.id,
        source_message_id=message.message_id,
    )

    msg_id = data.get("msg_id")
    if msg_id:
        try:
            await bot.delete_message(message.chat.id, msg_id)
        except TelegramBadRequest:
            pass

    await message.answer(BOOK_PSY_OFFLINE_DONE, reply_markup=back_to_menu_kb())


@dp.callback_query(F.data == "bp_cancel")
async def cb_bp_cancel(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer("Отменено")
    await query.message.delete()
    await send_book_psychiatrist(bot, query.message.chat.id)


# ===== Support handlers =====


@dp.callback_query(F.data == "support")
async def cb_support(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer()
    await query.message.delete()
    await send_support(bot, query.message.chat.id)


@dp.callback_query(F.data == "library")
async def cb_library(query: CallbackQuery, bot: Bot) -> None:
    if not await gate_paid(query, bot, "📚 Библиотека"):
        return
    await query.answer()
    await query.message.delete()
    await send_library(bot, query.message.chat.id)


@dp.chat_join_request()
async def handle_books_chat_join_request(join_request: ChatJoinRequest, bot: Bot) -> None:
    if join_request.chat.id != BOOKS_CHAT_ID:
        return

    user_id = join_request.from_user.id
    allowed = is_admin(user_id) or is_subscribed(user_id)
    invite_link = getattr(join_request.invite_link, "invite_link", None)
    payload = {
        "chat_id": join_request.chat.id,
        "invite_link": invite_link,
        "approved": allowed,
    }

    if allowed:
        try:
            await bot.approve_chat_join_request(
                chat_id=join_request.chat.id,
                user_id=user_id,
            )
            mark_books_chat_member_joined(user_id, invite_link or "")
            log_audit_event(user_id, "books_chat_join_request_approved", payload)
            with suppress(Exception):
                await bot.send_message(
                    user_id,
                    "✅ Доступ в библиотечный чат открыт. Теперь можно читать категории и материалы внутри канала.",
                )
        except Exception as exc:
            logging.warning("Approve books join request failed for %s: %s", user_id, exc)
        return

    try:
        await bot.decline_chat_join_request(
            chat_id=join_request.chat.id,
            user_id=user_id,
        )
    except Exception as exc:
        logging.warning("Decline books join request failed for %s: %s", user_id, exc)

    log_audit_event(user_id, "books_chat_join_request_declined", payload)
    with suppress(Exception):
        await bot.send_message(
            user_id,
            "⛔️ Доступ в книжный чат открыт только при активной подписке CozyMind. Оформи подписку и подай заявку ещё раз.",
        )


async def books_chat_membership_tick(bot: Bot) -> None:
    """Remove users from the private books chat when subscription expires."""
    if BOOKS_CHAT_ID == 0:
        return

    user_ids = get_books_chat_members_to_remove()
    if not user_ids:
        return

    for user_id in user_ids:
        if is_admin(user_id):
            continue

        try:
            member = await bot.get_chat_member(BOOKS_CHAT_ID, user_id)
        except Exception as exc:
            logging.warning("Books chat member lookup failed for %s: %s", user_id, exc)
            continue

        if member.status in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR}:
            continue

        if member.status in {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}:
            mark_books_chat_member_removed(user_id, reason="already_absent")
            log_audit_event(
                user_id,
                "books_chat_membership_absent",
                {"chat_id": BOOKS_CHAT_ID, "status": member.status.value},
                actor="system",
            )
            continue

        try:
            await bot.ban_chat_member(
                chat_id=BOOKS_CHAT_ID,
                user_id=user_id,
                revoke_messages=False,
            )
            await bot.unban_chat_member(
                chat_id=BOOKS_CHAT_ID,
                user_id=user_id,
                only_if_banned=True,
            )
            mark_books_chat_member_removed(user_id, reason="subscription_expired")
            log_audit_event(
                user_id,
                "books_chat_membership_revoked",
                {"chat_id": BOOKS_CHAT_ID, "status": member.status.value},
                actor="system",
            )
            with suppress(Exception):
                await bot.send_message(
                    user_id,
                    "📚 Доступ в библиотечный чат остановлен, потому что подписка закончилась. Когда продлишь подписку, сможешь снова подать заявку и вернуться.",
                )
        except Exception as exc:
            logging.warning("Books chat revoke failed for %s: %s", user_id, exc)
        await asyncio.sleep(0.05)


@dp.callback_query(F.data.in_({"support_ticket", "support_suggestion"}))
async def cb_support_start(query: CallbackQuery, state: FSMContext) -> None:
    await query.answer()
    await query.message.delete()
    kind = "suggestion" if query.data == "support_suggestion" else "ticket"
    prompt = (
        "💡 Напиши одним сообщением своё предложение или идею для CozyMind."
        if kind == "suggestion"
        else "✉️ Напиши одним сообщением своё обращение в техподдержку."
    )
    await state.set_state(SupportState.waiting_message)
    await state.update_data(support_kind=kind)
    await query.message.answer(prompt, reply_markup=support_cancel_kb())


@dp.message(SupportState.waiting_message, F.text)
async def support_receive(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.clear()
    user = message.from_user
    kind = data.get("support_kind") or "ticket"
    kind_label = "Предложение" if kind == "suggestion" else "Обращение"
    username = f" (@{user.username})" if user.username else ""
    timestamp = datetime.now(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M MSK")

    await notify_team(
        f"<b>🛠 Новое сообщение в техподдержку</b>\n\n"
        f"<b>Тип:</b> {kind_label}\n"
        f"От: <a href=\"tg://user?id={user.id}\">{user.full_name}</a>{username}\n"
        f"ID: <code>{user.id}</code>\n"
        f"Время: <code>{timestamp}</code>\n\n"
        f"<b>Текст:</b>\n{message.html_text}"
    )
    log_audit_event(
        user.id,
        "support_message_submitted",
        {
            "kind": kind,
            "kind_label": kind_label,
            "username": user.username or "",
            "full_name": user.full_name,
            "message_text": message.html_text,
            "message_length": len(message.text or ""),
        },
        actor="user",
        chat_id=message.chat.id,
        source_message_id=message.message_id,
    )

    done_text = (
        "✅ Предложение отправлено. Спасибо, что помогаешь делать CozyMind лучше."
        if kind == "suggestion"
        else "✅ Обращение отправлено. Мы постараемся ответить как можно скорее."
    )
    await message.answer(done_text, reply_markup=back_to_menu_kb())


@dp.message(SupportState.waiting_message)
async def support_receive_non_text(message: Message) -> None:
    await message.answer(
        "Пожалуйста, отправь обращение или предложение обычным текстовым сообщением.",
        reply_markup=support_cancel_kb(),
    )


@dp.callback_query(F.data == "support_cancel")
async def cb_support_cancel(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer("Отменено")
    await query.message.delete()
    await send_support(bot, query.message.chat.id)


# ===== Pharma handlers =====


@dp.callback_query(F.data == "pharma")
async def cb_pharma(query: CallbackQuery, bot: Bot) -> None:
    if not await gate_paid(query, bot, "💊 Фарма"):
        return
    await query.answer()
    await query.message.delete()
    await send_pharma_main(bot, query.message.chat.id, query.from_user.id)


@dp.callback_query(F.data == "ph_back_to_list")
async def cb_ph_back_to_list(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer()
    await query.message.delete()
    await send_pharma_main(bot, query.message.chat.id, query.from_user.id)


@dp.callback_query(F.data == "ph_timezone")
async def cb_ph_timezone(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer()
    await query.message.delete()
    selected = get_user_timezone(query.from_user.id)
    await bot.send_message(
        query.message.chat.id,
        pharma_timezone_text(query.from_user.id),
        reply_markup=pharma_timezone_kb(selected),
    )


@dp.callback_query(F.data.startswith("ph_tz:"))
async def cb_ph_tz_pick(query: CallbackQuery, bot: Bot) -> None:
    await query.answer("Часовой пояс сохранён ✓")
    timezone = query.data.split(":", 1)[1]
    if timezone not in TIMEZONE_LABELS:
        await query.answer("Неизвестный часовой пояс", show_alert=True)
        return
    set_user_timezone(query.from_user.id, timezone)
    try:
        await query.message.edit_text(
            pharma_timezone_text(query.from_user.id),
            reply_markup=pharma_timezone_kb(timezone),
        )
    except TelegramBadRequest:
        await query.message.delete()
        await bot.send_message(
            query.message.chat.id,
            pharma_timezone_text(query.from_user.id),
            reply_markup=pharma_timezone_kb(timezone),
        )


async def _edit_pharma_prompt(
    bot: Bot, chat_id: int, msg_id: int, text: str
) -> None:
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=msg_id,
            text=text,
            reply_markup=pharma_cancel_kb(),
        )
    except TelegramBadRequest as exc:
        logging.warning("Pharma prompt edit failed: %s", exc)


@dp.callback_query(F.data == "ph_add")
async def cb_ph_add(query: CallbackQuery, state: FSMContext) -> None:
    await query.answer()
    await query.message.delete()
    msg = await query.message.answer(PHARMA_PROMPT_NAME, reply_markup=pharma_cancel_kb())
    await state.set_state(PharmaState.add_name)
    await state.update_data(new_med={}, msg_id=msg.message_id)


@dp.message(PharmaState.add_name, F.text)
async def pharma_add_name(message: Message, state: FSMContext, bot: Bot) -> None:
    name = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not name:
        return
    data = await state.get_data()
    new_med = data.get("new_med", {})
    new_med["name"] = name
    await state.update_data(new_med=new_med)
    await state.set_state(PharmaState.add_dose)
    await _edit_pharma_prompt(
        bot, message.chat.id, data["msg_id"], PHARMA_PROMPT_DOSE
    )


@dp.message(PharmaState.add_dose, F.text)
async def pharma_add_dose(message: Message, state: FSMContext, bot: Bot) -> None:
    dose = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not dose:
        return
    data = await state.get_data()
    new_med = data.get("new_med", {})
    new_med["dose"] = dose
    await state.update_data(new_med=new_med)
    await state.set_state(PharmaState.add_start_date)
    await _edit_pharma_prompt(
        bot, message.chat.id, data["msg_id"], PHARMA_PROMPT_START_DATE
    )


@dp.message(PharmaState.add_start_date, F.text)
async def pharma_add_start_date(message: Message, state: FSMContext, bot: Bot) -> None:
    date = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    data = await state.get_data()
    msg_id = data.get("msg_id")
    if not msg_id:
        await state.clear()
        return
    if not is_valid_birth_date(date):
        await _edit_pharma_prompt(
            bot,
            message.chat.id,
            msg_id,
            PHARMA_PROMPT_START_DATE
            + "\n\n<i>⚠️ Неверный формат. Пример: 01.04.2026</i>",
        )
        return
    new_med = data.get("new_med", {})
    new_med["start_date"] = date
    await state.update_data(new_med=new_med)
    await state.set_state(PharmaState.add_effect)
    await _edit_pharma_prompt(
        bot, message.chat.id, msg_id, PHARMA_PROMPT_EFFECT
    )


@dp.message(PharmaState.add_effect, F.text)
async def pharma_add_effect(message: Message, state: FSMContext, bot: Bot) -> None:
    effect = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not effect:
        return
    data = await state.get_data()
    new_med = data.get("new_med", {})
    new_med["effect"] = effect
    await state.update_data(new_med=new_med)
    await state.set_state(PharmaState.add_reminders)
    msg_id = data.get("msg_id")
    if msg_id:
        try:
            await bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=msg_id,
                text=PHARMA_PROMPT_REMINDERS,
                reply_markup=pharma_reminders_kb(),
            )
        except TelegramBadRequest:
            new_msg = await message.answer(
                PHARMA_PROMPT_REMINDERS,
                reply_markup=pharma_reminders_kb(),
            )
            await state.update_data(new_med=new_med, msg_id=new_msg.message_id)


async def _save_med_from_state(
    bot: Bot, chat_id: int, user_id: int, state: FSMContext
) -> None:
    """Persist the in-progress new med + clear state + re-render pharma list."""
    data = await state.get_data()
    new_med = data.get("new_med", {})
    add_med(
        user_id=user_id,
        name=new_med.get("name", ""),
        dose=new_med.get("dose", ""),
        start_date=new_med.get("start_date", ""),
        effect=new_med.get("effect", ""),
        reminder_times=new_med.get("reminder_times") or None,
    )
    await state.clear()
    msg_id = data.get("msg_id")
    if msg_id:
        try:
            await bot.delete_message(chat_id, msg_id)
        except TelegramBadRequest:
            pass
    await send_pharma_main(bot, chat_id, user_id)


@dp.message(PharmaState.add_reminders, F.text)
async def pharma_add_reminders_input(
    message: Message, state: FSMContext, bot: Bot
) -> None:
    text = (message.text or "").strip()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    if not text:
        return
    data = await state.get_data()
    msg_id = data.get("msg_id")
    times = parse_reminder_times(text)
    if times is None:
        if msg_id:
            try:
                await bot.edit_message_text(
                    chat_id=message.chat.id,
                    message_id=msg_id,
                    text=(
                        PHARMA_PROMPT_REMINDERS
                        + "\n\n<i>⚠️ Неверный формат. Пример: 08:00 или 08:00, 20:00</i>"
                    ),
                    reply_markup=pharma_reminders_kb(),
                )
            except TelegramBadRequest:
                pass
        return
    new_med = data.get("new_med", {})
    new_med["reminder_times"] = ",".join(times)
    await state.update_data(new_med=new_med)
    await _save_med_from_state(bot, message.chat.id, message.from_user.id, state)


@dp.callback_query(F.data == "ph_skip_reminders")
async def cb_ph_skip_reminders(
    query: CallbackQuery, bot: Bot, state: FSMContext
) -> None:
    await query.answer("Без напоминаний")
    cur_state = await state.get_state()
    if cur_state != PharmaState.add_reminders.state:
        return
    data = await state.get_data()
    new_med = data.get("new_med", {})
    new_med["reminder_times"] = None
    await state.update_data(new_med=new_med)
    await _save_med_from_state(bot, query.message.chat.id, query.from_user.id, state)


@dp.callback_query(F.data.startswith("ph_view:"))
async def cb_ph_view(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer()
    try:
        med_id = int(query.data.split(":", 1)[1])
    except ValueError:
        return
    await query.message.delete()
    await send_med_view(bot, query.message.chat.id, med_id)


@dp.callback_query(F.data.startswith("ph_edit:"))
async def cb_ph_edit(query: CallbackQuery) -> None:
    await query.answer()
    try:
        med_id = int(query.data.split(":", 1)[1])
    except ValueError:
        return
    med = get_med(med_id)
    if not med:
        await query.message.answer("⚠️ Препарат не найден.")
        return
    try:
        await query.message.edit_caption(
            caption=f"<b>✏️ Редактирование</b>\n\nЧто изменить у <b>{med['name']}</b>?",
            reply_markup=med_edit_kb(med),
        )
    except TelegramBadRequest:
        await query.message.delete()
        photo = FSInputFile(BASE_DIR / PHARMA_IMAGE)
        await query.bot.send_photo(
            chat_id=query.message.chat.id,
            photo=photo,
            caption=f"<b>✏️ Редактирование</b>\n\nЧто изменить у <b>{med['name']}</b>?",
            reply_markup=med_edit_kb(med),
        )


@dp.callback_query(F.data.startswith("ph_field:"))
async def cb_ph_field(query: CallbackQuery, state: FSMContext) -> None:
    await query.answer()
    parts = query.data.split(":")
    if len(parts) != 3:
        return
    _, mid_str, field = parts
    try:
        med_id = int(mid_str)
    except ValueError:
        return
    if field not in PHARMA_EDIT_PROMPTS:
        return
    await state.set_state(PharmaState.edit_field)
    await state.update_data(med_id=med_id, field=field)
    await query.message.delete()
    await query.message.answer(
        PHARMA_EDIT_PROMPTS[field],
        reply_markup=pharma_cancel_kb(),
    )


@dp.message(PharmaState.edit_field, F.text)
async def pharma_edit_field_input(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    med_id = data.get("med_id")
    field = data.get("field")
    if not med_id or not field:
        await state.clear()
        return
    value = (message.text or "").strip()
    if not value:
        return
    if field == "start_date" and not is_valid_birth_date(value):
        try:
            await message.delete()
        except TelegramBadRequest:
            pass
        await message.answer(
            "⚠️ Неверный формат. Введи дату как <b>ДД.ММ.ГГГГ</b>:",
            reply_markup=pharma_cancel_kb(),
        )
        return
    if field == "reminder_times":
        # Allow disabling reminders with off/выкл/нет
        if value.lower() in {"off", "выкл", "нет", "none", "—"}:
            value = ""
        else:
            times = parse_reminder_times(value)
            if times is None:
                try:
                    await message.delete()
                except TelegramBadRequest:
                    pass
                await message.answer(
                    "⚠️ Неверный формат. Пример: <b>08:00</b> или <b>08:00, 20:00</b>\n"
                    "Чтобы убрать напоминания — введи <b>off</b>",
                    reply_markup=pharma_cancel_kb(),
                )
                return
            value = ",".join(times)
    update_med_field(med_id, field, value)
    await state.clear()
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    await message.answer("✅ Изменено.")
    await send_med_view(bot, message.chat.id, med_id)


@dp.callback_query(F.data.startswith("ph_del:"))
async def cb_ph_del(query: CallbackQuery) -> None:
    await query.answer()
    try:
        med_id = int(query.data.split(":", 1)[1])
    except ValueError:
        return
    med = get_med(med_id)
    if not med:
        return
    try:
        await query.message.edit_caption(
            caption=f"🗑 Удалить препарат <b>{med['name']}</b>?\n\n"
                    "<i>Это действие нельзя отменить.</i>",
            reply_markup=med_delete_confirm_kb(med_id),
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("ph_del_yes:"))
async def cb_ph_del_yes(query: CallbackQuery, bot: Bot) -> None:
    await query.answer("Удалено")
    try:
        med_id = int(query.data.split(":", 1)[1])
    except ValueError:
        return
    delete_med(med_id)
    await query.message.delete()
    await send_pharma_main(bot, query.message.chat.id, query.from_user.id)


@dp.callback_query(F.data == "ph_cancel")
async def cb_ph_cancel(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    await query.answer("Отменено")
    await query.message.delete()
    await send_pharma_main(bot, query.message.chat.id, query.from_user.id)


async def _handle_pill_reminder_action(
    query: CallbackQuery,
    status: str,
    answer_text: str,
) -> None:
    try:
        event_id = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.answer("Не удалось обработать напоминание", show_alert=True)
        return
    event = get_med_reminder_event(event_id)
    if not event:
        await query.answer("Напоминание не найдено", show_alert=True)
        return
    if int(event.get("user_id") or 0) != query.from_user.id:
        await query.answer("Это напоминание не для тебя", show_alert=True)
        return

    if event.get("status") != "pending":
        await query.answer("Это напоминание уже отмечено")
        med = get_med(int(event.get("med_id") or 0))
        if med:
            try:
                await query.message.edit_caption(
                    caption=build_pill_reminder_result_text(med, event),
                    reply_markup=None,
                )
            except TelegramBadRequest:
                pass
        return

    changed = mark_med_reminder_status(event_id, status)
    if not changed:
        await query.answer("Это напоминание уже было обработано")
        return

    updated = get_med_reminder_event(event_id)
    med = get_med(int((updated or {}).get("med_id") or 0))
    await query.answer(answer_text)
    if not updated or not med:
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
        return
    try:
        await query.message.edit_caption(
            caption=build_pill_reminder_result_text(med, updated),
            reply_markup=None,
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.startswith("pill_take:"))
async def cb_pill_take(query: CallbackQuery) -> None:
    await _handle_pill_reminder_action(query, "taken", "Отметил: принято ✅")


@dp.callback_query(F.data.startswith("pill_skip:"))
async def cb_pill_skip(query: CallbackQuery) -> None:
    await _handle_pill_reminder_action(query, "skipped", "Отметил: пропущено ⏭")


PAID_SECTION_LABELS = {
    "library": "📚 Библиотека",
}


@dp.callback_query(F.data.in_(SECTION_CONTENT.keys()))
async def cb_section(query: CallbackQuery, bot: Bot) -> None:
    section = query.data
    # Gate paid sections
    if section in PAID_SECTION_LABELS:
        if not await gate_paid(query, bot, PAID_SECTION_LABELS[section]):
            return
    await query.answer()
    await query.message.delete()
    text = SECTION_CONTENT[section]
    image_rel = SECTION_IMAGES.get(section)
    if image_rel:
        photo = FSInputFile(BASE_DIR / image_rel)
        await bot.send_photo(
            chat_id=query.message.chat.id,
            photo=photo,
            caption=text,
            reply_markup=back_to_menu_kb(),
        )
    else:
        await query.message.answer(text, reply_markup=back_to_menu_kb())


# ===== Admin handlers =====


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(admin_panel_text(), reply_markup=admin_keyboard())


@dp.callback_query(F.data == "adm_stats")
async def cb_adm_stats(query: CallbackQuery) -> None:
    if not is_admin(query.from_user.id):
        await query.answer()
        return
    await query.answer()
    try:
        await query.message.edit_text(admin_panel_text(), reply_markup=admin_keyboard())
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data == "adm_broadcast")
async def cb_adm_broadcast(query: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(query.from_user.id):
        await query.answer()
        return
    await query.answer()
    await state.set_state(AdminState.waiting_broadcast_text)
    await query.message.edit_text(
        "<b>📢 Рассылка</b>\n\n"
        "Отправь любое сообщение, которое нужно разослать всем юзерам:\n"
        "• Текст (с форматированием — жирный, курсив, ссылки)\n"
        "• 🖼 Фото (с подписью)\n"
        "• 🎥 Видео\n"
        "• 🎙 Голосовое\n"
        "• 🟣 Кружочек (видео-сообщение)\n"
        "• 🎞 GIF / стикер / документ\n\n"
        "Для отмены — /admin"
    )


@dp.message(AdminState.waiting_broadcast_text)
async def admin_receive_broadcast(message: Message, state: FSMContext) -> None:
    """Capture any message type for broadcast via copy_message."""
    if not is_admin(message.from_user.id):
        return
    # Don't intercept slash commands like /admin (they should cancel the flow)
    if message.text and message.text.startswith("/"):
        return
    await state.update_data(
        bcast_chat_id=message.chat.id,
        bcast_msg_id=message.message_id,
    )
    await state.set_state(AdminState.confirm_broadcast)
    await message.answer(
        f"<b>📢 Превью рассылки</b>\n\n"
        f"☝️ Это сообщение будет отправлено <b>{count_users()}</b> юзерам.\n\n"
        f"Подтвердить?",
        reply_markup=admin_confirm_kb(),
    )


@dp.callback_query(AdminState.confirm_broadcast, F.data == "adm_send")
async def cb_adm_send(query: CallbackQuery, bot: Bot, state: FSMContext) -> None:
    if not is_admin(query.from_user.id):
        await query.answer()
        return
    await query.answer()
    data = await state.get_data()
    src_chat = data.get("bcast_chat_id")
    src_msg = data.get("bcast_msg_id")
    await state.clear()
    if not src_chat or not src_msg:
        try:
            await query.message.edit_text("⚠️ Сообщение не найдено, рассылка отменена.")
        except TelegramBadRequest:
            pass
        return

    user_ids = get_all_user_ids()
    total = len(user_ids)
    sent = 0
    failed = 0

    try:
        status = await query.message.edit_text(f"📤 Отправляю... 0/{total}")
    except TelegramBadRequest:
        status = await bot.send_message(query.message.chat.id, f"📤 Отправляю... 0/{total}")

    for i, uid in enumerate(user_ids, start=1):
        try:
            await bot.copy_message(
                chat_id=uid,
                from_chat_id=src_chat,
                message_id=src_msg,
            )
            sent += 1
        except Exception as exc:
            failed += 1
            logging.warning("Broadcast to %s failed: %s", uid, exc)

        if i % 20 == 0 or i == total:
            try:
                await status.edit_text(
                    f"📤 Отправляю... {i}/{total} (✅ {sent} / ❌ {failed})"
                )
            except TelegramBadRequest:
                pass

        # Stay under Telegram's ~30 msg/sec global rate limit
        await asyncio.sleep(0.05)

    try:
        await status.edit_text(
            "<b>✅ Рассылка завершена</b>\n\n"
            f"Отправлено: <b>{sent}</b>\n"
            f"Ошибок (заблокировали бота / удалили аккаунт): <b>{failed}</b>",
            reply_markup=admin_keyboard(),
        )
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data == "adm_cancel")
async def cb_adm_cancel(query: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(query.from_user.id):
        await query.answer()
        return
    await query.answer("Отменено")
    await state.clear()
    try:
        await query.message.edit_text("Рассылка отменена.", reply_markup=admin_keyboard())
    except TelegramBadRequest:
        pass


# ===== Survey handlers =====


@dp.message(SurveyState.answering, F.text)
async def survey_text_answer(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    idx = data["idx"]
    q = QUESTIONS[idx]

    # Ignore text input on a button-typed question
    if q["type"] != "text":
        try:
            await message.delete()
        except TelegramBadRequest:
            pass
        return

    answer = (message.text or "").strip()

    # Validation
    if q.get("validator") == "date" and not is_valid_birth_date(answer):
        try:
            await message.delete()
        except TelegramBadRequest:
            pass
        await render_survey_question(
            bot,
            state,
            message.chat.id,
            idx,
            extra_text="\n\n<i>⚠️ Неверный формат. Пример: 15.03.1995</i>",
        )
        return

    answers = data.get("answers", {})
    answers[q["key"]] = answer
    await state.update_data(answers=answers)

    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    await advance_survey(message.chat.id, bot, state)


@dp.callback_query(SurveyState.answering, F.data.startswith("sv:"))
async def survey_button_answer(query: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    parts = query.data.split(":", 2)
    if len(parts) != 3:
        await query.answer()
        return
    _, key, value = parts

    data = await state.get_data()
    idx = data["idx"]
    q = QUESTIONS[idx]

    if q["type"] != "buttons" or q["key"] != key:
        await query.answer()
        return

    actual_value: object
    if key == "data_consent":
        actual_value = value == "yes"
    else:
        actual_value = value

    answers = data.get("answers", {})
    answers[key] = actual_value
    await state.update_data(answers=answers)

    await query.answer()
    await advance_survey(query.message.chat.id, bot, state)


# ===== Admin bot handlers (separate dispatcher / separate bot) =====


def admin_bot_panel_text() -> str:
    if MANAGERS_CHAT_ID:
        alerts_line = (
            f"\n<i>Алерты идут в группу <code>{MANAGERS_CHAT_ID}</code> "
            f"с кнопкой «🆘 Взять».</i>"
        )
    else:
        alerts_line = (
            "\n<i>Алерты идут сюда в личку. Чтобы перенаправить их в группу "
            "манагеров — добавь меня админом в группу и пришли там /chatid.</i>"
        )
    return (
        "<b>👨‍💼 CozyMind Admin</b>\n\n"
        f"Юзеров всего: <b>{count_users()}</b>\n"
        f"Прошли опросник: <b>{count_completed()}</b>\n\n"
        "Команды:\n"
        "/broadcast — рассылка всем юзерам основного бота\n"
        "/stats — обновить статистику\n"
        "/chatid — id текущего чата (для настройки группы манагеров)\n"
        + alerts_line
    )


@admin_dp.message(Command("chatid"))
async def admin_bot_chatid(message: Message) -> None:
    """Helper for getting chat id — works in private and groups."""
    chat = message.chat
    is_group = chat.type in {"group", "supergroup"}
    text = (
        f"<b>Chat ID:</b> <code>{chat.id}</code>\n"
        f"Type: {chat.type}\n"
        f"Title: {chat.title or '—'}\n"
    )
    if is_group:
        text += (
            f"\n<b>Чтобы сделать эту группу чатом для манагеров</b>:\n"
            f"1. Убедись что бот <b>админ</b> в этой группе\n"
            f"2. Добавь в .env основного проекта:\n"
            f"<code>MANAGERS_CHAT_ID={chat.id}</code>\n"
            f"3. Перезапусти основного бота"
        )
    await message.answer(text)


@admin_dp.callback_query(F.data.startswith("claim:"))
async def cb_claim(query: CallbackQuery, bot: Bot) -> None:
    """Manager claims an alert. Atomic — first click wins."""
    try:
        crisis_id = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await query.answer()
        return

    crisis = get_crisis(crisis_id)
    if not crisis:
        await query.answer("Алерт не найден", show_alert=True)
        return

    # Already claimed?
    if crisis.get("claimed_by_id"):
        await query.answer(
            f"Уже взял: {crisis.get('claimed_by_name')}",
            show_alert=True,
        )
        return

    user = query.from_user
    name = user.full_name
    if user.username:
        name += f" (@{user.username})"

    success = claim_crisis(crisis_id, user.id, name)
    if not success:
        # Race lost — re-fetch and tell who got it
        latest = get_crisis(crisis_id)
        await query.answer(
            f"Уже взял: {latest.get('claimed_by_name') if latest else 'другой манагер'}",
            show_alert=True,
        )
        return

    await query.answer("✅ Взято!")
    new_text = (
        crisis["payload"]
        + f"\n\n────────────\n✅ Взял: <b>{name}</b> "
        + f"в {datetime.now().strftime('%H:%M')}"
    )
    try:
        await bot.edit_message_text(
            chat_id=crisis["group_chat_id"],
            message_id=crisis["group_message_id"],
            text=new_text,
            reply_markup=None,
        )
    except TelegramBadRequest as exc:
        logging.warning("Failed to edit claimed alert: %s", exc)


@admin_dp.message(CommandStart())
async def admin_bot_start(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(
            "🛑 Это служебный бот. Доступ только для админов проекта."
        )
        return
    await state.clear()
    await message.answer(admin_bot_panel_text())


@admin_dp.message(Command("stats"))
async def admin_bot_stats(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return
    await message.answer(admin_bot_panel_text())


@admin_dp.message(Command("broadcast"))
async def admin_bot_broadcast_cmd(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return
    if main_bot is None:
        await message.answer("⚠️ Основной бот не подключён, рассылка невозможна.")
        return
    await state.set_state(AdminBotState.waiting_broadcast_text)
    await message.answer(
        "<b>📢 Рассылка</b>\n\n"
        "Отправь любое сообщение, которое нужно разослать всем юзерам основного бота:\n"
        "• Текст (с форматированием)\n"
        "• 🖼 Фото (с подписью)\n"
        "• 🎥 Видео\n"
        "• 🎙 Голосовое\n"
        "• 🟣 Кружочек (видео-сообщение)\n"
        "• 🎞 GIF / стикер / документ\n\n"
        "Превью прилетит тебе в @CozyMindpsycho_bot — посмотришь как оно выглядит у юзеров.\n\n"
        "Для отмены — /start"
    )


async def _restage_for_main_bot(
    message: Message, target_chat_id: int
) -> Optional[Message]:
    """Re-upload admin's media via main_bot to admin's main_bot chat.

    Returns the Message object posted via main_bot (or None if type unsupported).
    Needed because main_bot can't directly access admin_bot's chats — file_ids
    are bot-specific.
    """
    if main_bot is None or admin_bot is None:
        return None

    caption = message.html_text if (message.caption or message.text) else None

    async def _download(file_id: str) -> bytes:
        f = await admin_bot.get_file(file_id)
        bio = await admin_bot.download_file(f.file_path)
        return bio.read()

    if message.text:
        return await main_bot.send_message(
            target_chat_id, message.html_text, disable_notification=True,
        )
    if message.photo:
        data = await _download(message.photo[-1].file_id)
        return await main_bot.send_photo(
            target_chat_id,
            BufferedInputFile(data, filename="photo.jpg"),
            caption=caption, disable_notification=True,
        )
    if message.voice:
        data = await _download(message.voice.file_id)
        return await main_bot.send_voice(
            target_chat_id,
            BufferedInputFile(data, filename="voice.ogg"),
            caption=caption, disable_notification=True,
        )
    if message.video_note:
        data = await _download(message.video_note.file_id)
        return await main_bot.send_video_note(
            target_chat_id,
            BufferedInputFile(data, filename="note.mp4"),
            disable_notification=True,
        )
    if message.video:
        data = await _download(message.video.file_id)
        return await main_bot.send_video(
            target_chat_id,
            BufferedInputFile(data, filename="video.mp4"),
            caption=caption, disable_notification=True,
        )
    if message.animation:
        data = await _download(message.animation.file_id)
        return await main_bot.send_animation(
            target_chat_id,
            BufferedInputFile(data, filename="animation.gif"),
            caption=caption, disable_notification=True,
        )
    if message.document:
        data = await _download(message.document.file_id)
        fname = message.document.file_name or "document"
        return await main_bot.send_document(
            target_chat_id,
            BufferedInputFile(data, filename=fname),
            caption=caption, disable_notification=True,
        )
    if message.audio:
        data = await _download(message.audio.file_id)
        return await main_bot.send_audio(
            target_chat_id,
            BufferedInputFile(data, filename="audio.mp3"),
            caption=caption, disable_notification=True,
        )
    if message.sticker:
        try:
            data = await _download(message.sticker.file_id)
            return await main_bot.send_sticker(
                target_chat_id,
                BufferedInputFile(data, filename="sticker.webp"),
                disable_notification=True,
            )
        except Exception as exc:
            logging.warning("Sticker restage failed: %s", exc)
            return None
    return None


@admin_dp.message(AdminBotState.waiting_broadcast_text)
async def admin_bot_broadcast_input(message: Message, state: FSMContext) -> None:
    """Accept any message type; re-upload via main_bot to make it copy-accessible."""
    if not is_admin(message.from_user.id):
        return
    if message.text and message.text.startswith("/"):
        return
    if main_bot is None:
        await message.answer("⚠️ Основной бот не подключён.")
        await state.clear()
        return

    admin_uid = message.from_user.id
    try:
        staged = await _restage_for_main_bot(message, admin_uid)
    except Exception as exc:
        logging.exception("Restage failed: %s", exc)
        await message.answer(
            f"⚠️ Не удалось подготовить сообщение: {type(exc).__name__}: {exc}\n"
            f"Убедись что ты нажимал /start у основного бота."
        )
        return

    if not staged:
        await message.answer(
            "⚠️ Этот тип сообщения не поддерживается. "
            "Используй текст / фото / видео / голос / кружок / гиф / стикер / документ."
        )
        return

    await state.update_data(
        bcast_chat_id=admin_uid,
        bcast_msg_id=staged.message_id,
    )
    await state.set_state(AdminBotState.confirm_broadcast)
    await message.answer(
        f"<b>📢 Превью</b>\n\n"
        f"Я отправил тебе превью в @CozyMindpsycho_bot — посмотри как оно выглядит у юзеров.\n\n"
        f"Будет отправлено: <b>{count_users()}</b> юзерам.\nПодтвердить?",
        reply_markup=admin_confirm_kb(),
    )


@admin_dp.callback_query(AdminBotState.confirm_broadcast, F.data == "adm_send")
async def admin_bot_send(query: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(query.from_user.id):
        await query.answer()
        return
    await query.answer()
    data = await state.get_data()
    src_chat = data.get("bcast_chat_id")
    src_msg = data.get("bcast_msg_id")
    await state.clear()
    if not src_chat or not src_msg or main_bot is None:
        try:
            await query.message.edit_text("⚠️ Сообщение не найдено или основной бот недоступен.")
        except TelegramBadRequest:
            pass
        return

    user_ids = get_all_user_ids()
    total = len(user_ids)
    sent = 0
    failed = 0

    try:
        status = await query.message.edit_text(f"📤 Отправляю... 0/{total}")
    except TelegramBadRequest:
        status = await query.message.answer(f"📤 Отправляю... 0/{total}")

    for i, uid in enumerate(user_ids, start=1):
        try:
            await main_bot.copy_message(
                chat_id=uid,
                from_chat_id=src_chat,
                message_id=src_msg,
            )
            sent += 1
        except Exception as exc:
            failed += 1
            logging.warning("Admin-bot broadcast to %s failed: %s", uid, exc)
        if i % 20 == 0 or i == total:
            try:
                await status.edit_text(
                    f"📤 Отправляю... {i}/{total} (✅ {sent} / ❌ {failed})"
                )
            except TelegramBadRequest:
                pass
        await asyncio.sleep(0.05)

    try:
        await status.edit_text(
            "<b>✅ Рассылка завершена</b>\n\n"
            f"Отправлено: <b>{sent}</b>\n"
            f"Ошибок: <b>{failed}</b>"
        )
    except TelegramBadRequest:
        pass


@admin_dp.callback_query(F.data == "adm_cancel")
async def admin_bot_cancel(query: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(query.from_user.id):
        await query.answer()
        return
    await query.answer("Отменено")
    await state.clear()
    try:
        await query.message.edit_text("Рассылка отменена.")
    except TelegramBadRequest:
        pass


# ===== Entry point =====


async def pill_reminders_tick(bot: Bot) -> None:
    """Fires every minute. Sends pill reminders in each user's local timezone."""
    now_utc = datetime.now(ZoneInfo("UTC"))
    meds = get_meds_with_reminders()
    if not meds:
        return
    photo_path = BASE_DIR / PILL_REMINDER_IMAGE
    for med in meds:
        user_id = med.get("user_id")
        if not user_id:
            continue
        timezone = get_user_timezone(int(user_id))
        zone = resolve_user_timezone(timezone)
        local_now = now_utc.astimezone(zone)
        hhmm = local_now.strftime("%H:%M")
        reminder_times = {
            item.strip()
            for item in (med.get("reminder_times") or "").split(",")
            if item.strip()
        }
        if hhmm not in reminder_times:
            continue
        med_id = int(med.get("id") or 0)
        if med_id <= 0:
            continue
        scheduled_for = local_now.strftime("%Y-%m-%d %H:%M")
        event_id = create_med_reminder_event(
            med_id=med_id,
            user_id=int(user_id),
            scheduled_for=scheduled_for,
        )
        if not event_id:
            continue
        text = build_pill_reminder_text(med, scheduled_for)
        try:
            if photo_path.exists():
                sent = await bot.send_photo(
                    chat_id=user_id,
                    photo=FSInputFile(photo_path),
                    caption=text,
                    reply_markup=pill_reminder_kb(event_id),
                )
            else:
                sent = await bot.send_message(
                    chat_id=user_id,
                    text=text,
                    reply_markup=pill_reminder_kb(event_id),
                )
            set_med_reminder_message(event_id, int(user_id), sent.message_id)
        except Exception as exc:
            logging.warning("Pill reminder to %s failed: %s", user_id, exc)
        await asyncio.sleep(0.05)


async def therapy_homework_followups_tick(bot: Bot) -> None:
    """Send one gentle follow-up for active saved homeworks on the next day."""
    now_utc = datetime.now(ZoneInfo("UTC"))
    for homework in get_pending_therapy_homework_followups():
        user_id = int(homework.get("user_id") or 0)
        homework_id = int(homework.get("id") or 0)
        if user_id <= 0 or homework_id <= 0:
            continue

        timezone = get_user_timezone(user_id)
        zone = resolve_user_timezone(timezone)
        local_now = now_utc.astimezone(zone)
        if not (10 <= local_now.hour <= 21):
            continue

        try:
            await bot.send_message(
                user_id,
                build_therapy_homework_followup_text(homework),
                reply_markup=therapy_homework_followup_kb(homework_id),
            )
            mark_therapy_homework_followup_sent(homework_id)
        except Exception as exc:
            logging.warning("Homework follow-up to %s failed: %s", user_id, exc)
        await asyncio.sleep(0.05)


async def poll_pending_payments(bot: Bot) -> None:
    """Background task: check Lava status of unpaid invoices, activate when paid.

    Runs every minute. Catches payments where user closed Telegram before clicking
    "Я оплатил", or webhooks aren't configured (local dev).
    """
    if not lava.is_configured():
        return
    pending = get_pending_payments(max_age_hours=48)
    if not pending:
        return
    logging.info("Polling %d pending Lava invoices", len(pending))
    for p in pending:
        invoice_id = p["invoice_id"]
        user_id = p["user_id"]
        try:
            invoice = await lava.check_invoice(invoice_id)
        except Exception as exc:
            logging.warning("Poll invoice %s failed: %s", invoice_id, exc)
            continue

        status = str(invoice.get("status", "unknown"))
        if status == p.get("status"):
            continue  # no change

        if lava.is_paid(status):
            update_payment_status(invoice_id, status, mark_paid=True)
            days = lava.days_for_periodicity(p.get("periodicity") or "MONTHLY")
            new_until = extend_subscription(user_id, days=days)
            until_pretty = format_subscription_until(new_until)
            try:
                await bot.send_message(
                    user_id,
                    f"<b>✅ Оплата подтверждена!</b>\n\n"
                    f"Подписка активна до: <b>{until_pretty}</b>\n\n"
                    f"Спасибо что с нами 💚",
                )
            except Exception as exc:
                logging.warning("Notify user %s about payment failed: %s", user_id, exc)
            await notify_admin(
                f"<b>💰 Новая оплата (фон)</b>\n\n"
                f"Юзер ID: <code>{user_id}</code>\n"
                f"Тариф: {p.get('periodicity')}\n"
                f"Сумма: {int(p.get('amount') or 0)} {p.get('currency') or 'RUB'}\n"
                f"Подписка до: {until_pretty}",
                kind="payment",
                user_id=user_id,
            )
            await trigger_referral_bonus(bot, user_id)
        elif lava.is_failed(status):
            update_payment_status(invoice_id, status, mark_paid=False)
        else:
            update_payment_status(invoice_id, status, mark_paid=False)
        await asyncio.sleep(0.1)


# ===== Lava Top webhook server =====
#
# Setup after deploy (when bot has public HTTPS URL):
# 1. In Lava cabinet: Settings → Webhooks → add URL: https://your-domain.com/lava/webhook
# 2. Set secret to value of LAVA_WEBHOOK_SECRET in .env (any random string)
# 3. Subscribe to events: payment.success, payment.failed,
#    subscription.recurring.payment.success, subscription.recurring.payment.failed,
#    subscription.cancelled
#
# The server runs alongside bot polling via asyncio.gather in main().

WEBHOOK_PATH = "/lava/webhook"
WEBHOOK_PORT = int(os.getenv("WEBHOOK_PORT") or "8080")

_EMAIL_USER_RE = re.compile(r"^u(\d+)@cozymind\.bot$", re.IGNORECASE)


def _user_id_from_email(email: str) -> Optional[int]:
    """Our synthetic emails are u<user_id>@cozymind.bot — extract user_id back."""
    if not email:
        return None
    m = _EMAIL_USER_RE.match(email.strip())
    return int(m.group(1)) if m else None


def _webhook_secret() -> str:
    return os.getenv("LAVA_WEBHOOK_SECRET", "") or ""


async def _on_payment_success(
    bot: Bot, payload: dict, user_id: int, contract_id: str
) -> None:
    """First/one-time payment confirmed (faster than 60s poller)."""
    payment = get_payment_by_invoice(contract_id)
    if payment and payment.get("status") in lava.PAID_STATUSES:
        return  # already processed via polling
    periodicity = (
        (payment.get("periodicity") if payment else None) or "MONTHLY"
    )
    days = lava.days_for_periodicity(periodicity)
    new_until = extend_subscription(user_id, days=days)
    if payment:
        update_payment_status(contract_id, "completed", mark_paid=True)
    until_pretty = format_subscription_until(new_until)
    amount = payload.get("amount") or 0
    currency = payload.get("currency") or "RUB"
    try:
        await bot.send_message(
            user_id,
            f"<b>✅ Оплата подтверждена!</b>\n\n"
            f"Подписка активна до: <b>{until_pretty}</b>\n\n"
            f"Спасибо что с нами 💚",
        )
    except Exception as exc:
        logging.warning("Webhook notify user %s failed: %s", user_id, exc)
    await notify_admin(
        f"<b>💰 Оплата (webhook)</b>\n\n"
        f"Юзер ID: <code>{user_id}</code>\n"
        f"Сумма: {amount} {currency}\n"
        f"Подписка до: {until_pretty}",
        kind="payment",
        user_id=user_id,
    )
    await trigger_referral_bonus(bot, user_id)


async def _on_payment_failed(
    bot: Bot, payload: dict, user_id: int, contract_id: str
) -> None:
    err = payload.get("errorMessage") or "—"
    if contract_id:
        update_payment_status(contract_id, "failed", mark_paid=False)
    try:
        await bot.send_message(
            user_id,
            f"<b>⚠️ Оплата не прошла</b>\n\n"
            f"Причина: <i>{err}</i>\n\n"
            f"Попробуй ещё раз через 💎 Тарифы или напиши в @cozymind_support.",
        )
    except Exception as exc:
        logging.warning("Webhook notify user %s failed: %s", user_id, exc)


async def _on_recurring_success(
    bot: Bot, payload: dict, user_id: int, contract_id: str
) -> None:
    """Auto-renewal: Lava charged the user again. Extend subscription."""
    parent_id = payload.get("parentContractId") or ""
    original = get_payment_by_invoice(parent_id) if parent_id else None
    periodicity = (
        (original.get("periodicity") if original else None) or "MONTHLY"
    )
    days = lava.days_for_periodicity(periodicity)
    new_until = extend_subscription(user_id, days=days)
    until_pretty = format_subscription_until(new_until)
    amount = payload.get("amount") or 0
    currency = payload.get("currency") or "RUB"
    # Save the renewal as its own payment row for accounting (best-effort).
    if contract_id:
        try:
            create_payment(
                user_id=user_id,
                invoice_id=contract_id,
                offer_id=lava.LAVA_OFFER_ID,
                amount=float(amount),
                currency=str(currency),
                periodicity=periodicity,
                status="subscription-active",
                payment_url=None,
            )
            update_payment_status(contract_id, "subscription-active", mark_paid=True)
        except Exception as exc:
            logging.debug("Recurring payment record skipped: %s", exc)
    try:
        await bot.send_message(
            user_id,
            f"<b>♻️ Подписка автоматически продлена</b>\n\n"
            f"Списано: <b>{amount} {currency}</b>\n"
            f"Подписка активна до: <b>{until_pretty}</b>\n\n"
            f"Спасибо что с нами 💚",
        )
    except Exception as exc:
        logging.warning("Webhook notify user %s failed: %s", user_id, exc)
    await notify_admin(
        f"<b>♻️ Авто-продление</b>\n\n"
        f"Юзер ID: <code>{user_id}</code>\n"
        f"Сумма: {amount} {currency}\n"
        f"Подписка до: {until_pretty}",
        kind="payment",
        user_id=user_id,
    )


async def _on_recurring_failed(
    bot: Bot, payload: dict, user_id: int, contract_id: str
) -> None:
    err = payload.get("errorMessage") or "—"
    try:
        await bot.send_message(
            user_id,
            f"<b>⚠️ Не удалось продлить подписку</b>\n\n"
            f"Lava не смогла списать оплату. Возможные причины:\n"
            f"• На карте недостаточно средств\n"
            f"• Карта истекла или заблокирована\n"
            f"• Банк отклонил операцию\n\n"
            f"<i>Сообщение от платёжки: {err}</i>\n\n"
            f"Чтобы сохранить доступ — оформи подписку заново через 💎 Тарифы "
            f"или напиши в @cozymind_support.",
        )
    except Exception as exc:
        logging.warning("Webhook notify user %s failed: %s", user_id, exc)
    await notify_admin(
        f"<b>⚠️ Авто-продление не прошло</b>\n\n"
        f"Юзер ID: <code>{user_id}</code>\n"
        f"Причина: {err}",
        kind="payment_failed",
        user_id=user_id,
    )


async def _on_subscription_cancelled(
    bot: Bot, payload: dict, user_id: int, contract_id: str
) -> None:
    until = format_subscription_until(get_subscription_until(user_id))
    try:
        await bot.send_message(
            user_id,
            f"<b>❌ Подписка отменена</b>\n\n"
            f"Доступ сохраняется до конца оплаченного периода: <b>{until}</b>.\n\n"
            f"Когда захочешь вернуться — нажми 💎 Тарифы в меню. "
            f"Будем тебя ждать 💚",
        )
    except Exception as exc:
        logging.warning("Webhook notify user %s failed: %s", user_id, exc)


async def handle_lava_webhook(request: web.Request) -> web.Response:
    """Lava Top webhook entry point."""
    secret = _webhook_secret()
    if not secret:
        logging.warning("Lava webhook hit but LAVA_WEBHOOK_SECRET not set")
        return web.Response(status=503, text="not configured")

    received = request.headers.get("X-Api-Key", "")
    if received != secret:
        logging.warning(
            "Lava webhook: bad secret (got prefix %r)",
            (received[:6] + "...") if received else "EMPTY",
        )
        return web.Response(status=401, text="unauthorized")

    try:
        raw = await request.text()
        payload = json.loads(raw) if raw else {}
    except Exception as exc:
        logging.warning("Lava webhook: bad JSON: %s", exc)
        return web.Response(status=400, text="bad json")

    event_type = str(payload.get("eventType") or "")
    contract_id = str(payload.get("contractId") or "")
    buyer = payload.get("buyer") or {}
    email = str(buyer.get("email") or "")
    user_id = _user_id_from_email(email)

    logging.info(
        "Lava webhook %s contract=%s user=%s",
        event_type, contract_id, user_id,
    )

    # Dedup by (event_type, contract_id) to handle retries.
    if contract_id:
        if not save_webhook_event(event_type, contract_id, user_id, payload=raw[:8000]):
            logging.info("Webhook duplicate: %s/%s", event_type, contract_id)
            return web.Response(status=200, text="duplicate")

    if not user_id:
        logging.warning("Webhook %s: cannot resolve user from email %r", event_type, email)
        return web.Response(status=200, text="ok")  # 2xx → Lava stops retrying

    bot: Bot = request.app["bot"]
    handlers = {
        "payment.success": _on_payment_success,
        "payment.failed": _on_payment_failed,
        "subscription.recurring.payment.success": _on_recurring_success,
        "subscription.recurring.payment.failed": _on_recurring_failed,
        "subscription.cancelled": _on_subscription_cancelled,
    }
    handler = handlers.get(event_type)
    if not handler:
        logging.info("Webhook: unhandled event %s", event_type)
        return web.Response(status=200, text="ok")

    try:
        await handler(bot, payload, user_id, contract_id)
    except Exception:
        logging.exception("Webhook %s handler crashed", event_type)
        # Still return 200 — Lava would retry forever otherwise. We have logs.

    return web.Response(status=200, text="ok")


async def health_check(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "service": "cozymind-bot"})


async def run_webhook_server(bot: Bot, port: int) -> None:
    """Start aiohttp server. Runs forever."""
    app = web.Application()
    app["bot"] = bot
    app.router.add_post(WEBHOOK_PATH, handle_lava_webhook)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info("Webhook server listening on 0.0.0.0:%d %s", port, WEBHOOK_PATH)
    # Keep alive forever
    while True:
        await asyncio.sleep(3600)


async def daily_anxiety_broadcast(bot: Bot) -> None:
    """Sent every day at 21:00 МСК to users who finished the questionnaire."""
    user_ids = get_completed_user_ids()
    logging.info("Daily anxiety broadcast: %d recipients", len(user_ids))
    sent = 0
    failed = 0
    photo_path = BASE_DIR / ANXIETY_DAILY_IMAGE
    for uid in user_ids:
        try:
            await bot.send_photo(
                chat_id=uid,
                photo=FSInputFile(photo_path),
                caption=DAILY_ANXIETY_TEXT,
                reply_markup=anxiety_daily_keyboard(),
            )
            sent += 1
        except Exception as exc:
            failed += 1
            logging.warning("Daily anxiety to %s failed: %s", uid, exc)
        await asyncio.sleep(0.05)
    logging.info("Daily anxiety broadcast done: %d sent, %d failed", sent, failed)


async def weekly_health_reports_tick(bot: Bot) -> None:
    """Send weekly health PDF every Sunday at 20:00 in each user's timezone."""
    now_utc = datetime.now(ZoneInfo("UTC"))
    user_ids = get_health_weekly_summary_users()
    sent = 0
    skipped = 0
    failed = 0
    for user_id in user_ids:
        zone = resolve_user_timezone(get_user_timezone(user_id))
        local_now = now_utc.astimezone(zone)
        if local_now.weekday() != 6 or local_now.hour != 20:
            skipped += 1
            continue
        period_end = local_now.date()
        period_start = period_end - timedelta(days=6)
        if has_weekly_report_sent(
            user_id,
            period_start.isoformat(),
            period_end.isoformat(),
            generated_by="auto",
        ):
            skipped += 1
            continue
        try:
            if await send_weekly_health_report(
                bot,
                user_id,
                chat_id=user_id,
                generated_by="auto",
            ):
                sent += 1
            else:
                skipped += 1
        except Exception as exc:
            failed += 1
            logging.warning("Weekly health report to %s failed: %s", user_id, exc)
        await asyncio.sleep(0.05)
    if user_ids:
        logging.info(
            "Weekly health reports tick: %d sent, %d skipped, %d failed",
            sent,
            skipped,
            failed,
        )


async def main() -> None:
    global main_bot, admin_bot

    init_db()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    main_bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    await main_bot.set_my_commands([
        BotCommand(command="start", description="Запустить меню"),
        BotCommand(command="health", description="Открыть дневник здоровья"),
        BotCommand(command="symptoms", description="Записать симптомы"),
        BotCommand(command="meds", description="Открыть препараты"),
        BotCommand(command="weekly", description="PDF-сводка за неделю"),
        BotCommand(command="delete_my_data", description="Удалить данные дневника"),
    ])
    await init_admin_id(main_bot)

    if ADMIN_BOT_TOKEN:
        admin_bot = Bot(
            token=ADMIN_BOT_TOKEN,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        try:
            await admin_bot.set_my_commands([
                BotCommand(command="start", description="Админ-панель"),
                BotCommand(command="broadcast", description="Рассылка всем"),
                BotCommand(command="stats", description="Статистика"),
            ])
            me = await admin_bot.get_me()
            logging.info("Admin bot started: @%s", me.username)
        except Exception as exc:
            logging.error("Failed to init admin bot: %s", exc)
            admin_bot = None

    scheduler = AsyncIOScheduler(timezone=ZoneInfo("Europe/Moscow"))
    scheduler.add_job(
        daily_anxiety_broadcast,
        CronTrigger(hour=21, minute=0),
        args=[main_bot],
        id="daily_anxiety",
        replace_existing=True,
    )
    scheduler.add_job(
        pill_reminders_tick,
        CronTrigger(second=0),  # every minute at :00
        args=[main_bot],
        id="pill_reminders",
        replace_existing=True,
    )
    logging.info("Pill reminders scheduled (every minute)")
    scheduler.add_job(
        therapy_homework_followups_tick,
        CronTrigger(minute="*/30", second=15),
        args=[main_bot],
        id="therapy_homework_followups",
        replace_existing=True,
    )
    logging.info("Therapy homework follow-ups scheduled (every 30 minutes)")
    scheduler.add_job(
        books_chat_membership_tick,
        CronTrigger(minute="*/30", second=45),
        args=[main_bot],
        id="books_chat_membership",
        replace_existing=True,
    )
    logging.info("Books chat membership sync scheduled (every 30 minutes)")
    scheduler.add_job(
        weekly_health_reports_tick,
        CronTrigger(minute="*/30", second=30),
        args=[main_bot],
        id="weekly_health_reports",
        replace_existing=True,
    )
    logging.info("Weekly health reports scheduled (every 30 minutes; sends Sunday 20:00 local)")
    if lava.is_configured():
        scheduler.add_job(
            poll_pending_payments,
            "interval",
            seconds=60,
            args=[main_bot],
            id="lava_poller",
            replace_existing=True,
        )
        logging.info("Lava payment poller scheduled (every 60s)")
    else:
        logging.warning("Lava not configured (LAVA_API_KEY/LAVA_OFFER_ID missing) — payments disabled")
    scheduler.start()
    logging.info("Scheduler started; daily anxiety broadcast at 21:00 МСК")

    logging.info("CozyMind main bot started")

    coros: list = [dp.start_polling(main_bot)]
    if admin_bot is not None:
        coros.append(admin_dp.start_polling(admin_bot))

    if _webhook_secret():
        coros.append(run_webhook_server(main_bot, WEBHOOK_PORT))
        logging.info(
            "Lava webhook server enabled (port %d, path %s)",
            WEBHOOK_PORT, WEBHOOK_PATH,
        )
    else:
        logging.info(
            "LAVA_WEBHOOK_SECRET not set — webhook server disabled "
            "(set the secret + Lava cabinet URL after deploy)"
        )

    try:
        await asyncio.gather(*coros)
    finally:
        scheduler.shutdown(wait=False)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("CozyMind bot stopped")
