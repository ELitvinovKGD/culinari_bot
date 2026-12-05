"""
Заказ в админке: просмотр, «доставлен», отмена шефом, позиции от шефа (А6),
меню «👤 Клиент» — связь с клиентом и исправление его данных (решение от 05.12).

Зачем меню «Клиент»: у части людей в Telegram нет ника и скрыт телефон,
шеф не может их найти. Но каждый, кто заказывал, нажимал «Старт» в боте,
значит бот может написать ему всегда. Поэтому кроме прямой ссылки на чат
(которая работает не у всех) есть два пути «через бота»:
    ✉️ Написать через бота — шеф пишет текст, бот пересылает клиенту; клиент
       отвечает в личку шефу («Написать шефу» с готовым текстом), а если ник
       шефа не указан — через бота (bot/handlers/client_relay.py);
    📞 Попросить связаться — готовая просьба клиенту написать шефу самому.
"""

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import keyboards, publisher
from culinary_bot.bot.callbacks import AOrderCb
from culinary_bot.bot.ui import replace_message
from culinary_bot.db.models import IssueKind, IssueStatus, Order
from culinary_bot.services import ServiceError
from culinary_bot.services import issues as issue_service
from culinary_bot.services import orders as order_service
from culinary_bot.services import settings as settings_service
from culinary_bot.services.money import parse_price

router = Router(name="admin_orders")


class ChefContact(StatesGroup):
    """
    Ввод шефа в меню «Клиент»: текст сообщения клиенту или новое значение поля.

    Номер заказа (и поле) ждут в данных FSM: order_id, field.
    """

    message = State()
    fix_value = State()


class ExtraItem(StatesGroup):
    """Добавление позиции от шефа: название → количество → цена."""

    name = State()
    quantity = State()
    price = State()


async def send_order(message: Message, order: Order) -> None:
    await message.answer(texts.order_for_admin(order), reply_markup=keyboards.admin_order(order))


@router.callback_query(AOrderCb.filter())
async def cb_order(callback: CallbackQuery, callback_data: AOrderCb, state: FSMContext, session: AsyncSession, bot: Bot) -> None:
    try:
        order = await order_service.get_order(session, callback_data.order_id)
        action = callback_data.action

        if action == "view":
            await send_order(callback.message, order)

        elif action == "back":
            await replace_message(callback, texts.order_for_admin(order), reply_markup=keyboards.admin_order(order))

        elif action == "client":
            await show_client_menu(callback, order)

        elif action == "msg":
            await state.set_state(ChefContact.message)
            await state.update_data(order_id=order.id)
            await callback.message.answer(texts.ASK_CHEF_MESSAGE)

        elif action == "ask_contact":
            summary = await order_service.order_summary(session, order)
            chef_url = await settings_service.get_chef_contact_url(session)
            draft = texts.chef_draft(order, summary, asked=True, lavka_title=await lavka_title_if_needed(session, order))
            sent = await publisher.send_safe(
                bot,
                order.customer.tg_id,
                texts.contact_request(summary),
                keyboards.client_reply_to_chef(order.id, chef_url, draft),
            )
            # show_alert — всплывающее окно: шеф точно увидит, ушло или нет.
            await callback.answer(texts.MESSAGE_SENT if sent else texts.MESSAGE_NOT_SENT, show_alert=True)
            return

        elif action == "fix":
            await callback.message.edit_reply_markup(reply_markup=keyboards.admin_fix_fields(order))

        elif action == "fix_field":
            field = callback_data.field
            if field not in order_service.CONTACT_FIELDS:
                raise ServiceError("Неизвестное поле.")
            await state.set_state(ChefContact.fix_value)
            await state.update_data(order_id=order.id, field=field)
            current = getattr(order, field)
            await callback.message.answer(
                texts.ask_fix_field(field) + texts.current_value_hint(current),
                reply_markup=keyboards.with_copy(current),
            )

        elif action == "delivered":
            order_service.mark_delivered(order)
            await replace_message(callback, texts.order_for_admin(order), reply_markup=keyboards.admin_order(order))

        elif action == "cancel":
            await callback.message.edit_reply_markup(
                reply_markup=keyboards.confirm(
                    "❌ Да, отменить заказ",
                    AOrderCb(action="cancel_yes", order_id=order.id),
                    AOrderCb(action="view", order_id=order.id),
                )
            )

        elif action == "cancel_yes":
            await order_service.cancel_order(session, order, by="admin")
            await replace_message(callback, texts.order_for_admin(order), reply_markup=keyboards.admin_order(order))
            await publisher.send_safe(bot, order.customer.tg_id, texts.cancelled_by_admin(order))
            await publisher.delete_order_post(bot, session, order)
            # Лавка закрыта — шеф уже готовит, отменённые порции стали лишними
            # (решение от 28.11). Пока приём открыт, порции не ограничены.
            issue = order.issue
            if issue.kind == IssueKind.LAVKA and issue.status == IssueStatus.CLOSED:
                lines = [(i.name, i.quantity) for i in order.items if i.issue_item_id is not None and not i.is_extra]
                if lines:
                    await callback.message.answer(
                        texts.freed_portions(lines), reply_markup=keyboards.cancel_notification(order.id, issue.id)
                    )

        elif action == "extra":
            await state.set_state(ExtraItem.name)
            await state.update_data(order_id=order.id)
            await callback.message.answer(
                f"Позиция от шефа в заказ №{order.id}.\nНазвание (например «Наливка»):\n\n<i>/cancel — отменить</i>"
            )

        elif action == "del_extra":
            await order_service.remove_extra_item(session, order, callback_data.extra_id)
            await replace_message(callback, texts.order_for_admin(order), reply_markup=keyboards.admin_order(order))

    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer()


async def lavka_title_if_needed(session: AsyncSession, order: Order) -> str | None:
    """
    Название лавки для черновика шефу — только если без него можно запутаться:
    открыто несколько лавок или заказ в особой. Иначе None (лавка и так одна).
    """
    issue = order.issue
    if issue.kind != IssueKind.LAVKA:
        return None
    if issue.is_special or len(await issue_service.list_open_lavkas(session)) > 1:
        return issue.title
    return None


async def show_client_menu(callback: CallbackQuery, order: Order) -> None:
    """
    Показать меню «👤 Клиент» на месте карточки заказа.

    Ссылка без ника (tg://user?id=…) работает не у всех: если клиент
    запретил это в настройках приватности, Telegram отказывается даже
    отправлять сообщение с такой кнопкой (ошибка BUTTON_USER_PRIVACY_RESTRICTED).
    Поэтому пробуем с кнопкой, а при отказе — показываем меню без неё.
    Шеф ошибки не видит: просто кнопки «💬» нет, а текст подсказывает,
    что писать надо через бота.
    """
    url = keyboards.client_chat_url(order)
    try:
        await replace_message(
            callback, texts.admin_client_text(order, has_link=True), reply_markup=keyboards.admin_client(order, url)
        )
    except TelegramBadRequest:
        await replace_message(
            callback, texts.admin_client_text(order, has_link=False), reply_markup=keyboards.admin_client(order, None)
        )


@router.message(F.text == "/cancel", ChefContact.message)
@router.message(F.text == "/cancel", ChefContact.fix_value)
@router.message(F.text == "/cancel", ExtraItem.name)
@router.message(F.text == "/cancel", ExtraItem.quantity)
@router.message(F.text == "/cancel", ExtraItem.price)
async def on_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Отменено.")


@router.message(ChefContact.message, F.text)
async def on_chef_message(message: Message, state: FSMContext, session: AsyncSession, bot: Bot) -> None:
    """Шеф написал сообщение клиенту — пересылаем от бота с кнопкой «Ответить»."""
    data = await state.get_data()
    await state.clear()
    try:
        order = await order_service.get_order(session, data["order_id"])
    except ServiceError as error:
        await message.answer(str(error))
        return
    summary = await order_service.order_summary(session, order)
    chef_url = await settings_service.get_chef_contact_url(session)
    # Текст шефа экранируется в texts.chef_message (esc): если в нём будут
    # символы < или &, они не сломают HTML-разметку сообщения.
    draft = texts.chef_draft(order, summary, asked=False, lavka_title=await lavka_title_if_needed(session, order))
    sent = await publisher.send_safe(
        bot,
        order.customer.tg_id,
        texts.chef_message(summary, message.text[:3500]),
        keyboards.client_reply_to_chef(order.id, chef_url, draft),
    )
    await message.answer(texts.MESSAGE_SENT if sent else texts.MESSAGE_NOT_SENT)


@router.message(ChefContact.fix_value, F.text)
async def on_fix_value(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """Шеф прислал исправленное имя/телефон/адрес — правим заказ и профиль."""
    data = await state.get_data()
    try:
        order = await order_service.get_order(session, data["order_id"])
        await order_service.update_contact(session, order, data["field"], message.text)
    except ServiceError as error:
        # Остаёмся на шаге — шеф может прислать другое значение или /cancel.
        await message.answer(str(error))
        return
    await state.clear()
    await message.answer(texts.FIX_SAVED)
    await send_order(message, order)


@router.message(ChefContact.message)
@router.message(ChefContact.fix_value)
async def on_not_text(message: Message) -> None:
    """Прислали фото, стикер и т.п. — переслать можно только текст."""
    await message.answer(texts.ONLY_TEXT)


@router.message(ExtraItem.name, F.text)
async def on_name(message: Message, state: FSMContext) -> None:
    await state.update_data(name=message.text.strip()[:200])
    await state.set_state(ExtraItem.quantity)
    await message.answer("Количество (число):")


@router.message(ExtraItem.quantity, F.text)
async def on_quantity(message: Message, state: FSMContext) -> None:
    # isdigit() — строка состоит только из цифр; защищает int() от ошибки.
    if not message.text.strip().isdigit():
        await message.answer("Введите количество числом, например 1.")
        return
    await state.update_data(quantity=int(message.text.strip()))
    await state.set_state(ExtraItem.price)
    await message.answer("Цена за штуку в евро:")


@router.message(ExtraItem.price, F.text)
async def on_price(message: Message, state: FSMContext, session: AsyncSession, bot: Bot) -> None:
    try:
        cents = parse_price(message.text)
        data = await state.get_data()
        order = await order_service.get_order(session, data["order_id"])
        await order_service.add_extra_item(session, order, name=data["name"], quantity=data["quantity"], price_cents=cents)
    except ServiceError as error:
        await message.answer(str(error))
        return
    await state.clear()
    await publisher.send_safe(bot, order.customer.tg_id, texts.extra_added(order, data["name"], data["quantity"], cents))
    await message.answer("Добавлено, клиент уведомлён ✅")
    await send_order(message, order)
