"""
Фоновые задачи: то, что бот делает сам, без нажатия кнопки.

Задачи две:
1. Сводка изменений заказа шефу через 10 минут после последней правки.
2. Снятие брони «🧺 В наличии»: если корзину с блюдами вне лавки не трогали
   дольше часа (STOCK_HOLD_MINUTES), порции возвращаются в остаток.

С 29.11: новый заказ уходит шефу и в группу СРАЗУ (announce_order, вызывается
при оформлении). Клиент может менять заказ до закрытия приёма, а шефу
изменения приходят одной сводкой — чтобы не дёргать его каждой мелочью.

Почему не таймер на каждую правку (asyncio.sleep(600)): таймеры живут в памяти
и пропадут при перезапуске бота — сводка так и не дошла бы до шефа.
Вместо этого раз в 30 секунд смотрим в базу: «есть заказы с правкой старше
10 минут, о которой шеф не знает?». База переживает перезапуск, значит и задача
ничего не потеряет: после рестарта просто доделает пропущенное.
"""

import asyncio
import logging

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from culinary_bot import texts
from culinary_bot.bot import keyboards, publisher
from culinary_bot.config import settings
from culinary_bot.db.models import Order
from culinary_bot.services import cart as cart_service
from culinary_bot.services import orders as order_service

log = logging.getLogger(__name__)

CHECK_EVERY_SECONDS = 30


async def announce_order(bot: Bot, session: AsyncSession, order: Order) -> None:
    """
    Только что оформленный заказ (или добавка к нему): пост в группу — сразу.

    Новый заказ — шефу сразу «🆕 Новый заказ». Добавка к уже оформленному
    («➕ Дозаказать», «К моему заказу») — это изменение: копится и придёт
    шефу сводкой через 10 минут после последней правки (flush_changes).
    """
    order_service.mark_confirmed(order)
    await publisher.publish_order(bot, session, order)
    parts = await order_service.group_parts(session, order)
    head = parts[0]
    if head.id == order.id:
        excel_outdated = order.issue.excel_exported_at is not None
        text = texts.new_order_notification(order, excel_outdated=excel_outdated)
        await publisher.notify_admins(bot, session, text, keyboards.new_order_notification(order.id), orders=True)
        order_service.remember_notified(head, parts)
    else:
        order_service.mark_changed(head)


async def flush_changes(bot: Bot, session: AsyncSession, head: Order) -> None:
    """
    Отправить шефу сводку изменений заказа и запомнить новое «что видел шеф».

    Вызывается фоновой задачей (10 минут без правок) и при закрытии приёма
    (тогда ждать уже незачем — шефу нужна точная картина для готовки).
    """
    parts = await order_service.group_parts(session, head)
    if not parts:
        head.changes_since = None  # заказ отменён — об отмене шеф уже знает
        return
    lines = order_service.change_lines(head, parts)
    if lines:
        excel_outdated = head.issue.excel_exported_at is not None
        new_total = sum(p.total_cents for p in parts)
        text = texts.order_changes_notification(
            head, lines, head.notified_total or 0, new_total, excel_outdated=excel_outdated
        )
        await publisher.notify_admins(bot, session, text, keyboards.new_order_notification(parts[-1].id), orders=True)
    order_service.remember_notified(head, parts)


async def send_due_changes(bot: Bot, sessionmaker: async_sessionmaker[AsyncSession], minutes: int) -> int:
    """Один проход: отправить сводки, где последней правке больше N минут. Возвращает, сколько отправлено."""
    async with sessionmaker() as session:
        due = await order_service.heads_with_changes(session, older_than_minutes=minutes)
        for head in due:
            await flush_changes(bot, session, head)
            await session.commit()
        return len(due)


async def release_stock(sessionmaker: async_sessionmaker[AsyncSession], minutes: int) -> int:
    """Один проход: снять просроченную бронь блюд вне лавки."""
    async with sessionmaker() as session:
        released = await cart_service.release_expired(session, minutes)
        await session.commit()
        return released


async def run_confirmations(bot: Bot, sessionmaker: async_sessionmaker[AsyncSession], minutes: int) -> None:
    """Бесконечный цикл фоновых задач. Запускается из __main__.py."""
    while True:
        try:
            await send_due_changes(bot, sessionmaker, minutes)
            await release_stock(sessionmaker, settings.stock_hold_minutes)
        except Exception:
            # Любая ошибка не должна убить задачу навсегда: пишем в журнал
            # и пробуем снова через 30 секунд.
            log.exception("Ошибка фоновой задачи (сводки изменений / бронь)")
        await asyncio.sleep(CHECK_EVERY_SECONDS)
