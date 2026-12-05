"""
Ответ клиента шефу через бота (решение от 05.12).

Как это работает:
    1. Шеф в заказе жмёт «👤 Клиент» → «✉️ Написать через бота» или
       «📞 Попросить связаться» (bot/handlers/admin_orders.py).
    2. Клиенту приходит сообщение с одной кнопкой: «✉️ Написать шефу» (обычный
       чат, если у шефа в настройках указан @ник) или, если ника нет,
       «↩️ Ответить через бота» — тогда работает этот модуль.
    3. Клиент жмёт кнопку и пишет текст — этот модуль пересылает его шефу
       (всем админам, которым приходят уведомления о заказах) с кнопкой
       «✉️ Ответить». Так переписка может идти сколько угодно кругов.

Зачем это нужно: у части клиентов нет ника, а телефон скрыт — шеф не может
найти их в Telegram. Боту же писать им можно всегда: они нажимали «Старт».

Роутер подключается ПОСЛЕДНИМ из клиентских (см. handlers/__init__.py):
если клиент, начав ответ, передумал и нажал «🍽 Меню» внизу, кнопку
перехватят обработчики меню раньше, и она не уйдёт шефу как «ответ».
"""

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import keyboards, publisher
from culinary_bot.bot.callbacks import ChefMsgCb
from culinary_bot.db.models import Customer
from culinary_bot.services import ServiceError
from culinary_bot.services import orders as order_service

router = Router(name="client_relay")


class ClientReply(StatesGroup):
    """Клиент пишет ответ шефу. Номер заказа — в данных FSM (order_id)."""

    text = State()


@router.callback_query(ChefMsgCb.filter(F.action == "reply"))
async def cb_reply(callback: CallbackQuery, callback_data: ChefMsgCb, state: FSMContext, session: AsyncSession, customer: Customer) -> None:
    """
    Клиент нажал «↩️ Ответить через бота».

    БЕЗОПАСНОСТЬ: номер заказа пришёл из кнопки, а данные кнопки можно
    подделать. Проверяем, что заказ принадлежит именно этому клиенту, —
    иначе можно было бы писать шефу «от имени» чужого заказа.
    """
    try:
        order = await order_service.get_order(session, callback_data.order_id)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    if order.customer_id != customer.id:
        await callback.answer("Это не ваш заказ.", show_alert=True)
        return
    await state.set_state(ClientReply.text)
    await state.update_data(order_id=order.id)
    await callback.message.answer(texts.ASK_CLIENT_REPLY)
    await callback.answer()


@router.message(F.text == "/cancel", ClientReply.text)
async def on_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")


@router.message(ClientReply.text, F.text)
async def on_reply(message: Message, state: FSMContext, session: AsyncSession, customer: Customer, bot: Bot) -> None:
    """Клиент написал ответ — пересылаем шефу с кнопками «Ответить» и «Открыть заказ»."""
    data = await state.get_data()
    await state.clear()
    try:
        order = await order_service.get_order(session, data["order_id"])
    except ServiceError as error:
        await message.answer(str(error))
        return
    if order.customer_id != customer.id:
        return
    # Обрезаем до 3500 символов: у Telegram предел 4096 на сообщение,
    # а к тексту клиента ещё добавляется заголовок «Ответ клиента …».
    await publisher.notify_admins(
        bot,
        session,
        texts.client_reply_for_admin(order, message.text[:3500]),
        keyboards.admin_client_reply(order.id),
        orders=True,
    )
    await message.answer(texts.REPLY_SENT)


@router.message(ClientReply.text)
async def on_not_text(message: Message) -> None:
    """Фото, голосовое и т.п. — бот пересылает только текст."""
    await message.answer(texts.ONLY_TEXT)
