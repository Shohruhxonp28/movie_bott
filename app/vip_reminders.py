"""
VIP obuna muddati tugashi haqida avtomatik eslatmalar.

Har 30 daqiqada tekshiriladi va har bir foydalanuvchiga bir martadan yuboriladi:
  * tugashiga 7 kun (yoki kamroq) qolganda,
  * 3 kun qolganda,
  * oxirgi kun (1 kun qolganda),
  * muddat tugaganda.
Har bir xabarda chegirmali (arzonroq) uzaytirish tugmalari bo'ladi.
"""
import asyncio
import datetime
import logging
import math

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramBadRequest

from app.database import (
    get_users_for_vip_reminder, set_vip_reminder_stage, set_user_inactive,
    get_vip_plans, get_setting,
)
from app.keyboards import get_vip_renew_keyboard

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 30 * 60


def _stage_for(vip_until: datetime.datetime, now: datetime.datetime) -> tuple[int, int]:
    """(bosqich, qolgan_kunlar). Bosqich: 7, 3, 1 yoki 0 (tugadi)."""
    seconds_left = (vip_until - now).total_seconds()
    if seconds_left <= 0:
        return 0, 0
    days_left = max(1, math.ceil(seconds_left / 86400))
    if days_left <= 1:
        return 1, days_left
    if days_left <= 3:
        return 3, days_left
    return 7, days_left


def _build_text(full_name: str, stage: int, days_left: int, vip_until: datetime.datetime, discount: int) -> str:
    # vip_until UTC da saqlanadi, Toshkent vaqti (UTC+5) da ko'rsatamiz
    until_str = (vip_until + datetime.timedelta(hours=5)).strftime("%d.%m.%Y %H:%M")
    discount_line = f"🎁 Siz uchun maxsus taklif: uzaytirishda **{discount}% chegirma**!\n\n" if discount > 0 else ""
    if stage == 0:
        return (
            f"Assalomu aleykum, {full_name}! 👋\n\n"
            "⏳ VIP obunangiz muddati tugadi.\n\n"
            f"{discount_line}"
            "VIP obunani arzonroq narxda qayta faollashtirishni xohlaysizmi? Quyidagi tarifni tanlang 👇"
        )
    if stage == 1:
        return (
            f"Assalomu aleykum, {full_name}! 👋\n\n"
            f"⚠️ VIP obunangiz tugashiga **1 kun** qoldi ({until_str} gacha).\n\n"
            f"{discount_line}"
            "Obunangizni uzaytirishni xohlaysizmi? Quyidagi tarifni tanlang 👇"
        )
    return (
        f"Assalomu aleykum, {full_name}! 👋\n\n"
        f"⭐ VIP obunangiz tugashiga **{days_left} kun** qoldi ({until_str} gacha).\n\n"
        f"{discount_line}"
        "Obunangizni uzaytirishni xohlaysizmi? Quyidagi tarifni tanlang 👇"
    )


async def send_vip_reminders(bot: Bot) -> int:
    users = await get_users_for_vip_reminder()
    if not users:
        return 0

    plans = await get_vip_plans()
    discount_str = await get_setting("vip_renew_discount", "20")
    discount = int(discount_str) if discount_str.strip().isdigit() else 20
    keyboard = get_vip_renew_keyboard(plans, discount) if plans else None

    now = datetime.datetime.utcnow()
    sent = 0
    for user in users:
        stage, days_left = _stage_for(user.vip_until, now)
        last = user.vip_reminder_stage
        # Shu yoki keyingi bosqich eslatmasi allaqachon yuborilgan bo'lsa, o'tkazib yuboramiz
        if last is not None and last <= stage:
            continue
        text = _build_text(user.full_name or "", stage, days_left, user.vip_until, discount)
        try:
            await bot.send_message(chat_id=user.id, text=text, reply_markup=keyboard)
            sent += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            continue  # keyingi tekshiruvda qayta urinadi
        except TelegramForbiddenError:
            await set_user_inactive(user.id)
        except TelegramBadRequest as e:
            logger.warning(f"VIP reminder to {user.id} failed: {e}")
        except Exception as e:
            logger.error(f"VIP reminder to {user.id} failed: {e}")
            continue
        await set_vip_reminder_stage(user.id, stage)
        await asyncio.sleep(0.05)
    return sent


async def vip_reminder_loop(bot: Bot):
    await asyncio.sleep(20)  # bot to'liq ishga tushishini kutamiz
    while True:
        try:
            sent = await send_vip_reminders(bot)
            if sent:
                logger.info(f"VIP reminders sent: {sent}")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("VIP reminder loop error")
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
