"""
«Мои заказы» и отмена заказа клиентом (docs/scenarios.md, К4 и К5).
"""

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import keyboards, publisher
from culinary_bot.bot.callbacks import MyOrderCb, OrderEditCb
from culinary_bot.bot.handlers import client_menu
from culinary_bot.bot.ui import replace_message
from culinary_bot.config import settings
from culinary_bot.db.models import Customer, IssueItem, IssueKind, IssueStatus, Order, OrderStatus
from culinary_bot.services import ServiceError
from culinary_bot.services import orders as order_service
from culinary_bot.services import settings as settings_service
from culinary_bot.services.money import format_price

router = Router(name="client_orders")


async def order_keyboard(session: AsyncSession, order: Order):
    """
    Кнопки под заказом клиента.

    «✏️ Изменить» — −/+ во всём заказе (основной + добавки), пока заказ не отдан.
    «❌ Отменить» отменяет заказ в выпуске целиком.
    """
    return keyboards.my_order(
        order,
        editable=order_service.is_editable(order),
        issue_open=order.issue.status == IssueStatus.OPEN,
        chef_url=await settings_service.get_chef_contact_url(session),
    )


@router.message(F.text == texts.BTN_MY_ORDERS)
@router.message(Command("orders"))
async def my_orders(message: Message, state: FSMContext, session: AsyncSession, customer: Customer) -> None:
    """
    «Мои заказы»: по каждому незавершённому выпуску — ОДНА карточка
    (основной заказ и все добавки вместе), ниже — история.
    """
    await state.clear()
    orders = await order_service.customer_orders(session, customer, limit=50)
    if not orders:
        await message.answer("Заказов пока нет. Загляните в «🍽 Меню».")
        return

    def is_current(order: Order) -> bool:
        # Лавка — пока её не развезли. Блюда вне лавки — пока заказ не отдан.
        if order.issue.kind == IssueKind.STOCK:
            return order.status == OrderStatus.ACCEPTED
        return order.issue.status != IssueStatus.FINISHED

    current = [o for o in orders if is_current(o)]
    past = [o for o in orders if not is_current(o)]

    # Группируем части: одна карточка на (выпуск, получатель) — заказ себе
    # и заказ для Маши показываются отдельно, добавки — внутри своего заказа.
    groups: dict[tuple[int, int | None], list[Order]] = {}
    for order in sorted(current, key=lambda o: o.id):
        groups.setdefault((order.issue_id, order.recipient_id), []).append(order)

    for parts in groups.values():
        issue = parts[0].issue
        active = [o for o in parts if o.status != OrderStatus.CANCELLED]
        if not active:
            who = f" получателю {texts.esc(parts[0].name)}" if parts[0].is_gift else ""
            await message.answer(f"Заказ{who} в «{texts.esc(issue.title)}» отменён.")
            continue
        summary = order_service.summarize_by_customer(active)[0]
        delivered = all(o.status == OrderStatus.DELIVERED for o in active)
        status = texts.ORDER_STATUS_LABEL[OrderStatus.DELIVERED if delivered else OrderStatus.ACCEPTED]
        await message.answer(
            texts.issue_order_card(issue, summary, status), reply_markup=await order_keyboard(session, active[-1])
        )

    if past:
        history = "\n\n".join(texts.order_for_customer(o) for o in past[:10])
        await message.answer(f"<b>История</b>\n\n{history}")


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    """/cancel — выйти из любого незаконченного диалога (например, оформления)."""
    await state.clear()
    await message.answer("Отменено.")


async def editor_screen(session: AsyncSession, order: Order, page: int = 0):
    """
    (текст, клавиатура) правки заказа: позиции лавки с количеством из ВСЕХ частей.

    Блюда вне лавки (🧺) и «от шефа» здесь не меняются — их показываем
    текстом: у первых своя бронь остатка, вторые добавил шеф.
    """
    parts = await order_service.group_parts(session, order)
    lines = order_service.group_lines(parts)
    lavka_ids = {i.id for i in order.issue.items}
    qty = {int(k): v[1] for k, v in lines.items() if int(k) in lavka_ids}
    # Снятое с продажи блюдо, которое уже в заказе, тоже показываем — чтобы его можно было убрать.
    items = [i for i in order.issue.items if i.is_active or i.id in qty]
    fixed = [
        f"• {texts.esc(it.name)} × {it.quantity}" + (" (от шефа)" if it.is_extra else " 🧺")
        for p in parts
        for it in p.items
        if it.is_extra or it.issue_item_id not in lavka_ids
    ]
    total = sum(p.total_cents for p in parts)
    text = texts.order_editor_text(order.issue, total, fixed)
    return text, keyboards.order_editor(parts[0].id, items, qty, format_price(total), page)


async def own_order(session: AsyncSession, customer: Customer, order_id: int) -> Order:
    """Заказ по номеру из кнопки — только СВОЙ (иначе подделанной кнопкой можно менять чужой)."""
    order = await order_service.get_order(session, order_id)
    if order.customer_id != customer.id:  # БЕЗОПАСНОСТЬ
        raise ServiceError("Заказ не найден.")
    return order


@router.callback_query(MyOrderCb.filter(F.action == "edit"))
async def cb_edit(callback: CallbackQuery, callback_data: MyOrderCb, session: AsyncSession, customer: Customer) -> None:
    """«✏️ Изменить»: −/+ прямо в заказе, до выдачи (решение от 29.11, ответ шефа №9)."""
    try:
        order = await own_order(session, customer, callback_data.order_id)
        if not order_service.is_editable(order):
            raise ServiceError("Заказ уже отдан — изменить его можно только через шефа.")
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    text, kb = await editor_screen(session, order)
    await callback.message.answer(text, reply_markup=kb)
    await callback.answer()


@router.callback_query(OrderEditCb.filter())
async def cb_editor(
    callback: CallbackQuery, callback_data: OrderEditCb, session: AsyncSession, customer: Customer, bot: Bot
) -> None:
    """−/+ / страницы / «Готово» на экране правки заказа."""
    action = callback_data.action
    if action == "noop":
        await callback.answer()
        return
    try:
        order = await own_order(session, customer, callback_data.order_id)
        if action in ("plus", "minus"):
            item = await session.get(IssueItem, callback_data.item_id)
            if item is None:
                raise ServiceError(texts.SOMETHING_WRONG)
            emptied = await order_service.edit_quantity(session, order, item, +1 if action == "plus" else -1)
            for part in emptied:
                # Добавка опустела и отменена — её анонимный пост в группе больше не нужен.
                await publisher.delete_order_post(bot, session, part)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    if action == "done":
        parts = await order_service.group_parts(session, order)
        summary = order_service.summarize_by_customer(parts)[0]
        await replace_message(
            callback,
            texts.issue_order_card(order.issue, summary, texts.ORDER_STATUS_LABEL[OrderStatus.ACCEPTED])
            + f"\n\n✅ Сохранено. Шеф увидит изменения через {settings.order_change_notify_minutes} мин.",
            await order_keyboard(session, parts[-1]),
        )
    else:
        text, kb = await editor_screen(session, order, callback_data.page)
        await replace_message(callback, text, kb)
    await callback.answer()


@router.callback_query(MyOrderCb.filter(F.action == "more"))
async def cb_more(callback: CallbackQuery, callback_data: MyOrderCb, session: AsyncSession, customer: Customer) -> None:
    """«➕ Дозаказать» — открыть меню лавки этого заказа (лавок может быть несколько)."""
    order = await session.get(Order, callback_data.order_id)
    issue_id = order.issue_id if order is not None and order.customer_id == customer.id else 0
    await client_menu.show_menu(callback.message, session, customer, issue_id)
    await callback.answer()


@router.callback_query(MyOrderCb.filter(F.action == "cancel"))
async def cb_cancel_ask(callback: CallbackQuery, callback_data: MyOrderCb) -> None:
    """Первое нажатие «Отменить» — спросить подтверждение (защита от случайного нажатия)."""
    await callback.message.edit_reply_markup(reply_markup=keyboards.confirm_cancel(callback_data.order_id))
    await callback.answer("Точно отменить?")


@router.callback_query(MyOrderCb.filter(F.action == "cancel_yes"))
async def cb_cancel_yes(
    callback: CallbackQuery, callback_data: MyOrderCb, session: AsyncSession, customer: Customer, bot: Bot
) -> None:
    """Подтверждённая отмена."""
    try:
        order = await order_service.get_order(session, callback_data.order_id)
        # БЕЗОПАСНОСТЬ: номер заказа пришёл из кнопки — проверяем, что заказ
        # принадлежит именно этому клиенту. Иначе подделанной кнопкой можно
        # было бы отменить чужой заказ.
        if order.customer_id != customer.id:
            raise ServiceError("Заказ не найден.")
        # Клиент видит один заказ на получателя — отменяем все его части
        # (основной + добавки) именно этого заказа: себе или для Маши.
        cancelled = await order_service.cancel_customer_issue(session, customer, order.issue, order.recipient_id)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return

    who = f" получателю {texts.esc(order.name)}" if order.is_gift else ""
    await replace_message(callback, f"Заказ{who} в «{texts.esc(order.issue.title)}» отменён.")
    await callback.answer("Заказ отменён")
    for part in cancelled:
        await publisher.delete_order_post(bot, session, part)
    # Одно сообщение шефу на весь заказ (основной + добавки), сразу.
    # Кнопка «Предложить как дополнительные блюда» — только при закрытой
    # лавке: пока приём открыт, порции не ограничены, предлагать нечего.
    head = cancelled[0]
    closed = head.issue.kind == IssueKind.LAVKA and head.issue.status == IssueStatus.CLOSED
    await publisher.notify_admins(
        bot,
        session,
        texts.group_cancel_notification(cancelled),
        keyboards.cancel_notification(head.id, head.issue_id) if closed else None,
        cancels=True,
    )
