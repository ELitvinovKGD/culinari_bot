"""
Выпуски в админке: создание, блюда, публикация, правки, закрытие приёма,
завершение, Excel, дополнительные блюда (docs/scenarios.md, А2–А3, А7–А10).
"""

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import jobs, keyboards, publisher
from culinary_bot.bot.callbacks import ExtraCb, IssueCb, ItemCb, LeftCb
from culinary_bot.bot.handlers import admin_catalog, admin_picker, admin_stock, client_orders
from culinary_bot.bot.ui import replace_message
from culinary_bot.db.models import DeliveryType, Issue, IssueItem, IssueKind, IssueStatus, OrderStatus, utcnow
from culinary_bot.services import ServiceError
from culinary_bot.services import cart as cart_service
from culinary_bot.services import catalog as catalog_service
from culinary_bot.services import export as export_service
from culinary_bot.services import issues as issue_service
from culinary_bot.services import orders as order_service
from culinary_bot.services import settings as settings_service
from culinary_bot.services.money import format_price, parse_price

router = Router(name="admin_issues")


class IssueInput(StatesGroup):
    """Текстовые ответы шефа в разделе выпусков."""

    title = State()  # название нового выпуска
    header = State()  # шапка — спрашиваем сразу после названия
    delivery_text = State()  # объявление выдачи для клиентов с доставкой
    pickup_text = State()  # объявление выдачи для клиентов с самовывозом
    dish_price = State()  # исправленная цена блюда перед добавлением в выпуск
    work_post = State()  # пост в группу «лавка ушла в работу» после закрытия приёма


class Leftovers(StatesGroup):
    """Выбор дополнительных блюд (количество хранится в данных FSM)."""

    choosing = State()


# ---------------------------------------------------------------------------
# Показ экранов (используются и из других модулей)
# ---------------------------------------------------------------------------


async def send_issue(message: Message, session: AsyncSession, issue: Issue) -> None:
    """Отправить экран выпуска с кнопками по его состоянию (для «вне лавки» — свой экран)."""
    if issue.kind == IssueKind.STOCK:
        await admin_stock.send_stock(message, session, issue)
        return
    orders = await order_service.issue_orders(session, issue, include_cancelled=False)
    total = sum(o.total_cents for o in orders)
    # Незавершённые заказы (брошенные корзины) — пока приём открыт (решение от 30.11).
    abandoned = len(await cart_service.abandoned_carts(session, issue)) if issue.status == IssueStatus.OPEN else 0
    await message.answer(
        texts.issue_for_admin(issue, len(orders), total, abandoned), reply_markup=keyboards.issue(issue)
    )


@router.callback_query(IssueCb.filter(F.action.in_({"carts", "carts_remind", "carts_remind_yes"})))
async def cb_carts(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession, bot: Bot) -> None:
    """
    «🛒 Незавершённые заказы»: кто собрал корзину, но не оформил; «✉️ Напомнить всем».

    Если кому-то напоминали меньше часа назад — сначала спросить, чтобы не
    завалить клиента одинаковыми сообщениями.
    """
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    carts = await cart_service.abandoned_carts(session, issue)
    if not carts:
        await callback.answer("Незавершённых заказов нет 👍", show_alert=True)
        return
    action = callback_data.action
    if action == "carts":
        await callback.message.answer(texts.abandoned_list(carts), reply_markup=keyboards.abandoned(issue.id))
    elif action == "carts_remind" and any(cart_service.reminded_recently(c) for c in carts):
        await callback.message.answer(
            "Некоторым из них напоминали меньше часа назад. Всё равно напомнить всем?",
            reply_markup=keyboards.confirm(
                "✉️ Да, напомнить",
                IssueCb(action="carts_remind_yes", issue_id=issue.id),
                IssueCb(action="carts", issue_id=issue.id),
            ),
        )
    else:
        sent = 0
        for cart in carts:
            sent += await jobs.send_cart_reminder(bot, session, cart, issue, by_chef=True)
        await callback.message.answer(f"✉️ Напомнили: {sent} из {len(carts)}.")
    await callback.answer()


async def send_item(message: Message, session: AsyncSession, item: IssueItem) -> None:
    """Отправить позицию выпуска (как её увидит клиент) с кнопками правки."""
    can_remove = not await issue_service.item_has_orders(session, item)
    status = "" if item.is_active else "\n\n⛔ <i>Снято с продажи</i>"
    composition = f"\n\n<i>Состав: {texts.esc(item.composition)}</i>" if item.composition else ""
    caption = texts.item_block(item) + composition + status
    kb = keyboards.item(item, can_remove)
    if item.photo_file_id:
        await message.answer_photo(item.photo_file_id, caption=caption, reply_markup=kb)
    else:
        await message.answer(caption, reply_markup=kb)


async def after_item_added(message: Message, session: AsyncSession, issue: Issue, bot: Bot | None = None) -> None:
    """
    После добавления блюда: в открытом выпуске уведомить клиентов с заказами (К8)
    и напомнить обновить пост; затем показать выпуск.
    """
    if issue.status == IssueStatus.OPEN:
        item = issue.items[-1]
        if bot is None:
            bot = message.bot
        orders = await order_service.issue_orders(session, issue, include_cancelled=False)
        notified: set[int] = set()
        for order in orders:
            if order.customer.tg_id in notified:
                continue  # у клиента несколько заказов — уведомляем один раз
            notified.add(order.customer.tg_id)
            await publisher.send_safe(bot, order.customer.tg_id, texts.item_added(item), photo=item.photo_file_id)
        in_group = await publisher.announce_new_item(bot, session, issue, item)
        note = "\nВ группе — ответ на пост с фото и «Заказать»." if in_group else ""
        await message.answer(
            f"Блюдо добавлено. Уведомлено клиентов: {len(notified)}.{note}\n"
            "Нажмите «🔄 Обновить пост в группе», чтобы блюдо появилось и в тексте поста."
        )
    await send_issue(message, session, issue)


async def load_issue(callback: CallbackQuery, session: AsyncSession, issue_id: int) -> Issue | None:
    """Загрузить выпуск; если не найден — сообщить и вернуть None."""
    try:
        return await issue_service.get_issue(session, issue_id)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return None


# ---------------------------------------------------------------------------
# Новый выпуск
# ---------------------------------------------------------------------------


@router.callback_query(IssueCb.filter(F.action == "new"))
async def cb_new(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(IssueInput.title)
    await callback.message.answer("Название выпуска (например «Тайная лавка шефа | GREAT HITS»):\n\n<i>/cancel — отменить</i>")
    await callback.answer()


@router.message(IssueInput.title, F.text)
async def on_title(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if message.text == "/cancel":
        await state.clear()
        await message.answer("Отменено.")
        return
    await state.clear()
    try:
        issue = await issue_service.create_draft(session, message.text)
    except ServiceError as error:
        await message.answer(str(error))
        return
    # Шапку спрашиваем сразу: шеф придумал название — тут же пишет шапку
    # (решение по итогам тестов). Текст после списка — потом, отдельной кнопкой.
    await state.set_state(IssueInput.header)
    await state.update_data(issue_id=issue.id)
    await message.answer(
        "Черновик создан ✅\n\nТеперь шапка поста — текст перед списком блюд.\n"
        "Например: <i>Last call, хомячки мои! Лечу в Цогимар за рыбой…</i>",
        reply_markup=keyboards.skip_header(issue.id),
    )


@router.message(IssueInput.header, F.text)
async def on_header(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """Шапка нового выпуска."""
    data = await state.get_data()
    await state.clear()
    issue = await issue_service.get_issue(session, data["issue_id"])
    if message.text != "/cancel":
        issue_service.update_issue_field(issue, "header", message.text.strip())
        await session.flush()
    await message.answer("Дальше — добавьте блюда: «➕ Блюдо».")
    await send_issue(message, session, issue)


# ---------------------------------------------------------------------------
# Просмотр выпуска и добавление блюд
# ---------------------------------------------------------------------------


@router.callback_query(IssueCb.filter(F.action == "view"))
async def cb_view(callback: CallbackQuery, callback_data: IssueCb, state: FSMContext, session: AsyncSession) -> None:
    await state.clear()
    issue = await load_issue(callback, session, callback_data.issue_id)
    if issue:
        await send_issue(callback.message, session, issue)
        await callback.answer()


@router.callback_query(IssueCb.filter(F.action == "repeat"))
async def cb_repeat(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """«🔁 Повторить лавку» — новый черновик с теми же блюдами (см. issues.repeat_issue)."""
    source = await load_issue(callback, session, callback_data.issue_id)
    if not source:
        return
    try:
        issue = await issue_service.repeat_issue(session, source)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer()
    await callback.message.answer(texts.REPEAT_DONE)
    await send_issue(callback.message, session, issue)


@router.callback_query(IssueCb.filter(F.action == "special"))
async def cb_special(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """
    «⭐ Особая лавка» — переключить пометку у черновика (решение от 05.12).

    Особая (например новогодняя) может быть на приёме одновременно
    с обычной недельной; блюда вне лавки к ней не прикрепляются.
    """
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    try:
        issue_service.set_special(issue, not issue.is_special)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer(texts.SPECIAL_ON if issue.is_special else texts.SPECIAL_OFF, show_alert=True)
    await send_issue(callback.message, session, issue)


@router.callback_query(IssueCb.filter(F.action == "add"))
async def cb_add(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """Выбор блюда для выпуска: недавние сверху, страницы, поиск (admin_picker.py)."""
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    await admin_picker.send_picker(callback.message, session, "lavka", issue.id)
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action == "pick_dish"))
async def cb_pick_dish(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """
    Шеф выбрал блюдо для выпуска — показать карточку и спросить «Цена верна?».

    Зачем: цены меняются (продукты подорожали), а в каталоге могла остаться
    старая. Проверка каждый раз — и карточка в каталоге всегда актуальна.
    """
    try:
        dish = await catalog_service.get_dish(session, callback_data.dish_id)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    caption = admin_catalog.dish_caption(dish) + f"\n\nЦена <b>{format_price(dish.price_cents)}</b> — верно?"
    kb = keyboards.price_check(callback_data.issue_id, dish.id)
    if dish.photo_file_id:
        await callback.message.answer_photo(dish.photo_file_id, caption=caption, reply_markup=kb)
    else:
        await callback.message.answer(caption, reply_markup=kb)
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action == "fix_price"))
async def cb_fix_price(callback: CallbackQuery, callback_data: IssueCb, state: FSMContext) -> None:
    await state.set_state(IssueInput.dish_price)
    await state.update_data(issue_id=callback_data.issue_id, dish_id=callback_data.dish_id)
    await callback.message.answer("Новая цена в евро (например 12 или 12.5):\n\n<i>/cancel — отменить</i>")
    await callback.answer()


@router.message(IssueInput.dish_price, F.text)
async def on_dish_price(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """Сохранить новую цену В КАТАЛОГЕ и сразу добавить блюдо в выпуск."""
    if message.text == "/cancel":
        await state.clear()
        await message.answer("Отменено.")
        return
    try:
        cents = parse_price(message.text)
    except ServiceError as error:
        # Состояние не сбрасываем — шеф просто напишет цену ещё раз.
        await message.answer(str(error))
        return
    data = await state.get_data()
    await state.clear()
    try:
        issue = await issue_service.get_issue(session, data["issue_id"])
        dish = await catalog_service.get_dish(session, data["dish_id"])
        catalog_service.update_dish_field(dish, "price_cents", cents)
        await issue_service.add_dish_to_issue(session, issue, dish)
    except ServiceError as error:
        await message.answer(str(error))
        return
    await message.answer(f"Цена в каталоге: {format_price(cents)} ✅")
    await after_item_added(message, session, issue)


@router.callback_query(IssueCb.filter(F.action == "add_dish"))
async def cb_add_dish(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession, bot: Bot) -> None:
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    try:
        dish = await catalog_service.get_dish(session, callback_data.dish_id)
        await issue_service.add_dish_to_issue(session, issue, dish)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer("Добавлено")
    await after_item_added(callback.message, session, issue, bot)


# ---------------------------------------------------------------------------
# Позиция выпуска
# ---------------------------------------------------------------------------


@router.callback_query(ItemCb.filter())
async def cb_item(callback: CallbackQuery, callback_data: ItemCb, session: AsyncSession, bot: Bot) -> None:
    """Все кнопки позиции: просмотр, порядок, снятие с продажи, удаление, цена."""
    try:
        item = await issue_service.get_item(session, callback_data.item_id)
        action = callback_data.action

        if action == "view":
            await send_item(callback.message, session, item)

        elif action in ("up", "down"):
            issue_service.move_item(item, -1 if action == "up" else +1)
            await session.flush()
            await send_issue(callback.message, session, item.issue)

        elif action in ("off", "on"):
            orders = await issue_service.set_item_active(session, item, action == "on")
            await session.flush()
            if action == "off" and item.issue.status == IssueStatus.OPEN:
                for order in orders:
                    if order.status == OrderStatus.ACCEPTED:
                        await publisher.send_safe(bot, order.customer.tg_id, texts.item_removed(item, order))
                await callback.message.answer(
                    f"Снято с продажи. Клиентов с этим блюдом уведомили: {len(orders)}.\n"
                    "Обновите пост в группе, чтобы блюдо пропало и там."
                )
            await send_item(callback.message, session, item)

        elif action == "remove":
            await callback.message.answer(
                f"Убрать «{texts.esc(item.name)}» из выпуска?",
                reply_markup=keyboards.confirm(
                    "Да, убрать", ItemCb(action="remove_yes", item_id=item.id), ItemCb(action="view", item_id=item.id)
                ),
            )

        elif action == "remove_yes":
            issue = item.issue
            await issue_service.remove_item(session, item)
            await session.flush()
            await send_issue(callback.message, session, issue)

        elif action in ("price_all", "price_new"):
            await apply_price(callback.message, session, bot, item, callback_data.value, action == "price_all")
            await callback.message.edit_reply_markup(reply_markup=None)

    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer()


async def handle_price_change(message: Message, session: AsyncSession, bot: Bot, item: IssueItem, cents: int) -> None:
    """
    Шеф ввёл новую цену позиции (вызывается из admin_fields).

    Если выпуск открыт и позицию уже заказывали — спросить, применять ли
    цену к оформленным заказам. Иначе — просто сохранить.
    """
    issue_service.ensure_editable(item.issue)
    orders = await issue_service.orders_with_item(session, item)
    active = [o for o in orders if o.status == OrderStatus.ACCEPTED]
    if item.issue.status == IssueStatus.OPEN and active:
        await message.answer(
            f"Новая цена {format_price(cents)}. Это блюдо уже в {len(active)} заказ(ах).\n"
            "Применить новую цену к оформленным заказам? Клиенты получат уведомление с новым итогом.",
            reply_markup=keyboards.price_apply(item.id, cents),
        )
        return
    await apply_price(message, session, bot, item, cents, apply_to_orders=False)


async def apply_price(message: Message, session: AsyncSession, bot: Bot, item: IssueItem, cents: int, apply_to_orders: bool) -> None:
    """Сохранить цену и, если применили к заказам, уведомить клиентов (К8)."""
    old = item.price_cents
    changed = await issue_service.change_item_price(session, item, cents, apply_to_orders=apply_to_orders)
    await session.flush()
    for order in changed:
        await publisher.send_safe(
            bot, order.customer.tg_id, texts.price_changed(item, old, order), await client_orders.order_keyboard(session, order)
        )
    note = f" Уведомлено заказов: {len(changed)}." if changed else ""
    extra = "\nНе забудьте «🔄 Обновить пост в группе»." if item.issue.status == IssueStatus.OPEN else ""
    await message.answer(f"Цена сохранена: {format_price(cents)}.{note}{extra}")
    await send_item(message, session, item)


# ---------------------------------------------------------------------------
# Предпросмотр и публикация
# ---------------------------------------------------------------------------


@router.callback_query(IssueCb.filter(F.action == "preview"))
async def cb_preview(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession, bot: Bot, bot_username: str) -> None:
    """Прислать пост ровно таким, каким он уйдёт в группу."""
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    if not issue_service.active_items(issue):
        await callback.answer("В выпуске нет блюд.", show_alert=True)
        return
    await callback.message.answer("👁 Так пост будет выглядеть в группе:")
    await publisher.send_menu_post(bot, callback.message.chat.id, issue, bot_username)
    # Кнопки сразу под предпросмотром — не нужно листать вверх к экрану выпуска.
    await callback.message.answer("Всё верно?", reply_markup=keyboards.preview_actions(issue))
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action == "publish"))
async def cb_publish(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """Спросить подтверждение публикации."""
    if await settings_service.get_group_chat_id(session) is None:
        await callback.answer(
            "Группа не подключена: добавьте бота в группу админом и напишите там /connect.", show_alert=True
        )
        return
    await callback.message.answer(
        "Опубликовать выпуск в группе и открыть приём заказов?",
        reply_markup=keyboards.confirm(
            "🚀 Да, опубликовать",
            IssueCb(action="publish_yes", issue_id=callback_data.issue_id),
            IssueCb(action="view", issue_id=callback_data.issue_id),
        ),
    )
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action == "publish_yes"))
async def cb_publish_yes(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession, bot: Bot, bot_username: str) -> None:
    """
    Открыть выпуск и опубликовать пост.

    Сначала проверяем правила (open_issue), потом шлём пост. Если Telegram
    не дал опубликовать — выпуск всё равно открыт (заказы через бота идут),
    а шеф получает предупреждение и может переслать предпросмотр вручную (Б3).
    """
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    try:
        await issue_service.open_issue(session, issue)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    chat_id = await settings_service.get_group_chat_id(session)
    try:
        ids, text_id, is_caption = await publisher.send_menu_post(bot, chat_id, issue, bot_username)
        issue.group_message_ids, issue.group_text_message_id, issue.group_text_is_caption = ids, text_id, is_caption
        await callback.message.answer("🚀 Выпуск опубликован, приём заказов открыт!")
    except TelegramAPIError as error:
        await callback.message.answer(
            f"⚠️ Приём открыт, но пост в группу не отправился ({error}).\n"
            "Проверьте права бота в группе. Можно нажать «👁 Предпросмотр» и переслать пост вручную."
        )
    await send_issue(callback.message, session, issue)
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action == "update_post"))
async def cb_update_post(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession, bot: Bot, bot_username: str) -> None:
    issue = await load_issue(callback, session, callback_data.issue_id)
    if issue:
        result = await publisher.update_menu_post(bot, session, issue, bot_username)
        await callback.answer(result, show_alert=True)


@router.callback_query(IssueCb.filter(F.action.in_({"delete", "delete_yes"})))
async def cb_delete(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """Удалить черновик (с подтверждением)."""
    if callback_data.action == "delete":
        await callback.message.answer(
            "Удалить черновик?",
            reply_markup=keyboards.confirm(
                "🗑 Да, удалить",
                IssueCb(action="delete_yes", issue_id=callback_data.issue_id),
                IssueCb(action="view", issue_id=callback_data.issue_id),
            ),
        )
        await callback.answer()
        return
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    try:
        await issue_service.delete_draft(session, issue)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await replace_message(callback, "Черновик удалён.")
    await callback.answer()


# ---------------------------------------------------------------------------
# Заказы и Excel
# ---------------------------------------------------------------------------


@router.callback_query(IssueCb.filter(F.action == "orders"))
async def cb_orders(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """
    Заказы выпуска: по умолчанию только неотданные, «Показать все» — с остальными.
    По 15 на странице (решение от 26.11).
    """
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    orders = await order_service.issue_orders(session, issue)
    show_all = bool(callback_data.show_all)
    shown = orders if show_all else [o for o in orders if o.status == OrderStatus.ACCEPTED]
    title = f"<b>Заказы — {texts.esc(issue.title)}</b>\n"
    title += f"Все: {len(shown)}" if show_all else f"Неотданные: {len(shown)} из {len(orders)}"
    # Незавершённые (брошенные корзины) — здесь, где шеф ищет «кто что заказал» (01.12).
    abandoned = len(await cart_service.abandoned_carts(session, issue)) if issue.status == IssueStatus.OPEN else 0
    if abandoned:
        title += f" · 🛒 не завершили: {abandoned}"
    kb = keyboards.orders_list(issue.id, shown, callback_data.page, show_all, abandoned)
    # Первое открытие — новым сообщением; листание и переключатель — на месте.
    if callback_data.page or callback.message.text and callback.message.text.startswith("Заказы"):
        await replace_message(callback, title, kb)
    else:
        await callback.message.answer(title, reply_markup=kb)
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action == "excel"))
async def cb_excel(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """Собрать Excel и отправить документом."""
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    orders = await order_service.issue_orders(session, issue)
    if issue.kind == IssueKind.STOCK:
        # Вне лавки «выпуск» постоянный — в таблицу только ещё не отданные заказы.
        orders = [o for o in orders if o.status == OrderStatus.ACCEPTED]
    content = export_service.build_issue_workbook(issue, orders)
    # Запоминаем время выгрузки: если потом придёт заказ, шеф получит
    # «⚠️ Таблица изменилась — пересоберите, если распечатали».
    issue.excel_exported_at = utcnow()
    # BufferedInputFile — файл из памяти (байты) с именем, под которым его увидит шеф.
    file = BufferedInputFile(content, filename=f"vypusk_{issue.id}.xlsx")
    await callback.message.answer_document(file, caption=f"📊 {texts.esc(issue.title)}: производство и доставка")
    await callback.answer()


# ---------------------------------------------------------------------------
# Закрытие приёма и завершение выпуска
# ---------------------------------------------------------------------------


@router.callback_query(IssueCb.filter(F.action == "close"))
async def cb_close(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """«🔒 Закрыть приём» — спросить подтверждение."""
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    await callback.message.answer(
        f"Закрыть приём заказов в «{texts.esc(issue.title)}»?\n\n"
        "Клиенты получат короткое сообщение «приём закрыт, заказ в работе».\n"
        "Когда всё будет готово — нажмите «📣 Объявить выдачу».",
        reply_markup=keyboards.confirm(
            "🔒 Да, закрыть", IssueCb(action="close_yes", issue_id=issue.id), IssueCb(action="view", issue_id=issue.id)
        ),
    )
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action == "close_yes"))
async def cb_close_yes(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession, bot: Bot) -> None:
    """
    Закрыть приём (А7, решение от 25.11 — без текста шефа).

    Накопленные изменения заказов отправляем шефу сразу: приём закрыт,
    клиенты больше ничего не поменяют, а шефу нужна точная картина.
    """
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    try:
        await issue_service.close_issue(session, issue)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    # Накопленные изменения заказов — шефу сразу, не дожидаясь 10 минут:
    # приём закрыт, дальше он готовит по точной картине.
    for head in await order_service.heads_with_changes(session, issue=issue):
        await jobs.flush_changes(bot, session, head)

    orders = await order_service.issue_orders(session, issue, include_cancelled=False)
    customer_tg_ids = {o.customer.tg_id for o in orders}
    for tg_id in customer_tg_ids:
        await publisher.send_safe(bot, tg_id, texts.issue_closed_message(issue))
    await callback.message.answer(
        f"🔒 Приём закрыт. Клиентов с заказами: {len(customer_tg_ids)} — им ушло «заказ принят в работу».\n"
        "Когда всё будет готово — «📣 Объявить выдачу»."
    )
    await send_issue(callback.message, session, issue)
    # Ответ шефа №12 (29.11): при закрытии — предложить написать в группу,
    # что лавка ушла в работу. Дальше шеф сам выкладывает процесс готовки.
    if await settings_service.get_group_chat_id(session) is not None:
        await callback.message.answer(
            "📣 Написать в группу, что лавка ушла в работу?\nНапример: <i>Приём закрыт, начинаю готовить! 🔥</i>",
            reply_markup=keyboards.work_post(issue.id),
        )
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action.in_({"work_post", "work_post_skip"})))
async def cb_work_post(callback: CallbackQuery, callback_data: IssueCb, state: FSMContext) -> None:
    """«✍️ Написать пост» — ждём текст; «Пропустить» — просто убрать кнопки."""
    await callback.message.edit_reply_markup(reply_markup=None)
    if callback_data.action == "work_post":
        await state.set_state(IssueInput.work_post)
        await callback.message.answer("Напишите текст поста для группы:\n\n<i>/cancel — отменить</i>")
    await callback.answer()


@router.message(IssueInput.work_post, F.text)
async def on_work_post(message: Message, state: FSMContext, session: AsyncSession, bot: Bot) -> None:
    """Отправить пост шефа в группу как есть."""
    await state.clear()
    if message.text == "/cancel":
        await message.answer("Отменено.")
        return
    chat_id = await settings_service.get_group_chat_id(session)
    if chat_id is None:
        await message.answer("Группа не подключена.")
        return
    # Текст шефа экранируем: в нём могут быть символы < >, которые Telegram принял бы за разметку.
    if await publisher.send_safe(bot, chat_id, texts.esc(message.text)):
        await message.answer("📣 Пост опубликован в группе ✅")
    else:
        await message.answer("Не удалось опубликовать — проверьте, что бот всё ещё админ в группе.")


# ---------------------------------------------------------------------------
# Объявление выдачи (решение от 25.11)
# ---------------------------------------------------------------------------


async def announce_plan(session: AsyncSession, issue) -> tuple[list, bool, bool]:
    """Сводки клиентов и есть ли среди них доставка / самовывоз."""
    orders = await order_service.issue_orders(session, issue, include_cancelled=False)
    summaries = order_service.summarize_by_customer(orders)
    has_delivery = any(s.delivery_type == DeliveryType.DELIVERY for s in summaries)
    has_pickup = any(s.delivery_type == DeliveryType.PICKUP for s in summaries)
    return summaries, has_delivery, has_pickup


@router.callback_query(IssueCb.filter(F.action == "announce"))
async def cb_announce(callback: CallbackQuery, callback_data: IssueCb, state: FSMContext, session: AsyncSession) -> None:
    """
    «📣 Объявить выдачу»: спросить текст(ы).

    Если есть клиенты и с доставкой, и с самовывозом — два текста по очереди.
    """
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    summaries, has_delivery, has_pickup = await announce_plan(session, issue)
    if not summaries:
        await callback.answer("В выпуске нет действующих заказов.", show_alert=True)
        return
    await state.update_data(issue_id=issue.id, delivery_text=None, pickup_text=None)
    if has_delivery:
        await state.set_state(IssueInput.delivery_text)
        await callback.message.answer(
            "Текст для клиентов <b>с доставкой</b>.\nНапример: <i>Всё готово, развожу во вторник после 17:00</i>\n\n"
            "Каждый получит его вместе со своим заказом и суммой к оплате."
            + texts.current_value_hint(issue.closing_text)
            + "\n<i>/cancel — отменить</i>",
            reply_markup=keyboards.with_copy(issue.closing_text),
        )
    else:
        await ask_pickup_text(callback.message, state, session)
    await callback.answer()


async def ask_pickup_text(message: Message, state: FSMContext, session: AsyncSession) -> None:
    address = await settings_service.get_value(session, settings_service.PICKUP_ADDRESS)
    warning = "" if address else "\n\n⚠️ Адрес самовывоза не заполнен (⚙️ Настройки) — клиенты его не увидят."
    await state.set_state(IssueInput.pickup_text)
    issue = await issue_service.get_issue(session, (await state.get_data())["issue_id"])
    await message.answer(
        "Текст для клиентов <b>с самовывозом</b>.\nНапример: <i>Забрать можно в среду с 12 до 18</i>\n"
        f"Адрес самовывоза бот добавит сам.{warning}"
        + texts.current_value_hint(issue.pickup_text)
        + "\n<i>/cancel — отменить</i>",
        reply_markup=keyboards.with_copy(issue.pickup_text),
    )


@router.message(IssueInput.delivery_text, F.text)
async def on_delivery_text(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if message.text == "/cancel":
        await state.clear()
        await message.answer("Отменено.")
        return
    await state.update_data(delivery_text=message.text.strip())
    data = await state.get_data()
    issue = await issue_service.get_issue(session, data["issue_id"])
    _, _, has_pickup = await announce_plan(session, issue)
    if has_pickup:
        await ask_pickup_text(message, state, session)
    else:
        await confirm_announce(message, state, session)


@router.message(IssueInput.pickup_text, F.text)
async def on_pickup_text(message: Message, state: FSMContext, session: AsyncSession) -> None:
    if message.text == "/cancel":
        await state.clear()
        await message.answer("Отменено.")
        return
    await state.update_data(pickup_text=message.text.strip())
    await confirm_announce(message, state, session)


async def confirm_announce(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """Показать, сколько клиентов получат объявление, и спросить подтверждение."""
    data = await state.get_data()
    issue = await issue_service.get_issue(session, data["issue_id"])
    summaries, _, _ = await announce_plan(session, issue)
    customers = len({s.customer_id for s in summaries})
    await message.answer(
        f"Отправить объявление клиентам «{texts.esc(issue.title)}»? Получат: {customers}.",
        reply_markup=keyboards.confirm(
            "📣 Да, отправить", IssueCb(action="announce_yes", issue_id=issue.id), IssueCb(action="view", issue_id=issue.id)
        ),
    )


@router.callback_query(IssueCb.filter(F.action == "announce_yes"))
async def cb_announce_yes(
    callback: CallbackQuery, callback_data: IssueCb, state: FSMContext, session: AsyncSession, bot: Bot
) -> None:
    """Разослать объявление выдачи каждому клиенту выпуска."""
    data = await state.get_data()
    if data.get("issue_id") != callback_data.issue_id or not (data.get("delivery_text") or data.get("pickup_text")):
        await callback.answer("Сначала нажмите «📣 Объявить выдачу» и напишите текст.", show_alert=True)
        return
    await state.clear()
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    try:
        issue_service.announce(issue, data.get("delivery_text"), data.get("pickup_text"))
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.message.edit_reply_markup(reply_markup=None)

    pickup_address = await settings_service.get_value(session, settings_service.PICKUP_ADDRESS)
    chef_url = await settings_service.get_chef_contact_url(session)
    kb = keyboards.url_button(texts.BTN_WRITE_CHEF, chef_url) if chef_url else None
    orders = await order_service.issue_orders(session, issue, include_cancelled=False)
    tg_ids = {o.customer_id: o.customer.tg_id for o in orders}
    texts_by_type = {DeliveryType.DELIVERY: issue.closing_text, DeliveryType.PICKUP: issue.pickup_text}
    # Одно сообщение заказчику со ВСЕМИ его заказами — себе и в подарок
    # (решение от 26.11). Сводки уже идут подряд по клиентам.
    by_customer: dict[int, list] = {}
    for summary in order_service.summarize_by_customer(orders):
        by_customer.setdefault(summary.customer_id, []).append(summary)
    failed: list[str] = []
    for customer_id, summaries in by_customer.items():
        message_text = texts.announcement_message(issue, summaries, texts_by_type, pickup_address)
        if not await publisher.send_safe(bot, tg_ids[customer_id], message_text, kb):
            own = summaries[0]
            failed.append(f"{texts.esc(own.orderer_name or own.name)} {texts.esc(own.phone)}")
    report = f"📣 Объявление отправлено: {len(by_customer) - len(failed)} из {len(by_customer)}."
    if failed:
        report += "\n\nНе доставлено (бот заблокирован) — свяжитесь вручную:\n" + "\n".join(failed)
    await callback.message.answer(report)
    # Напоминание: заказы вне лавки в эту рассылку не попали (решение от 26.11).
    stock = await issue_service.find_stock_issue(session)
    pending = await order_service.pending_stock_count(session, stock) if stock else 0
    if pending:
        await callback.message.answer(
            texts.stock_pending_reminder(pending),
            reply_markup=keyboards.setup_buttons(("📣 Написать им", IssueCb(action="stock_notify", issue_id=stock.id))),
        )
    await send_issue(callback.message, session, issue)
    await callback.answer()


@router.callback_query(IssueCb.filter(F.action.in_({"finish", "finish_yes"})))
async def cb_finish(callback: CallbackQuery, callback_data: IssueCb, session: AsyncSession) -> None:
    """Завершить выпуск (А9). Если есть неотмеченные заказы — спросить."""
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    orders = await order_service.issue_orders(session, issue)
    pending = [o for o in orders if o.status == OrderStatus.ACCEPTED]
    if callback_data.action == "finish" and pending:
        await callback.message.answer(
            f"Не отмечены доставленными заказов: {len(pending)}. Отметить все и завершить выпуск?",
            reply_markup=keyboards.confirm(
                "✅ Да, все доставлены", IssueCb(action="finish_yes", issue_id=issue.id), IssueCb(action="view", issue_id=issue.id)
            ),
        )
        await callback.answer()
        return
    try:
        issue_service.finish_issue(issue, orders, mark_delivered=True)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.message.answer("📦 Выпуск завершён и перенесён в архив.")
    # Остались неразобранные дополнительные блюда — решает шеф: он знает сроки хранения.
    extras = await issue_service.unsold_extras(session, issue)
    if extras:
        await callback.message.answer(texts.extras_finish_question(extras), reply_markup=keyboards.extras_finish(issue.id))
    await callback.answer()


@router.callback_query(ExtraCb.filter())
async def cb_extras_finish(callback: CallbackQuery, callback_data: ExtraCb, session: AsyncSession) -> None:
    """Оставить вне лавки / убрать неразобранные дополнительные блюда завершённой лавки."""
    action = callback_data.action
    if action == "noop":
        await callback.answer()
        return
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    extras = await issue_service.unsold_extras(session, issue)
    if action in ("keep_all", "drop_all"):
        for item in extras:
            (issue_service.keep_extra if action == "keep_all" else issue_service.drop_extra)(item)
        done = "Оставлены вне лавки" if action == "keep_all" else "Убраны из продажи"
        await replace_message(callback, f"{done}: {len(extras)}.")
    elif action == "choose":
        await replace_message(callback, "Что оставить вне лавки?", keyboards.extras_choose(issue.id, extras))
    elif action in ("keep", "drop"):
        item = next((i for i in extras if i.id == callback_data.item_id), None)
        if item is not None:
            (issue_service.keep_extra if action == "keep" else issue_service.drop_extra)(item)
        left = [i for i in extras if i.id != callback_data.item_id]
        if left:
            await callback.message.edit_reply_markup(reply_markup=keyboards.extras_choose(issue.id, left))
        else:
            await replace_message(callback, "Готово ✅ Оставленные — в «🧺 Блюда вне лавки».")
    await callback.answer()


# ---------------------------------------------------------------------------
# Дополнительные блюда (А10, бывшие «лишние порции»; решение от 26.11)
# ---------------------------------------------------------------------------


@router.callback_query(IssueCb.filter(F.action.in_({"leftovers", "leftovers_from"})))
async def cb_leftovers(callback: CallbackQuery, callback_data: IssueCb, state: FSMContext, session: AsyncSession) -> None:
    """
    Начать выбор лишних порций. Из уведомления об отмене (leftovers_from) —
    сразу с блюдами и количеством из отменённого заказа.
    """
    issue = await load_issue(callback, session, callback_data.issue_id)
    if not issue:
        return
    if issue.status != IssueStatus.CLOSED:
        # Пока приём открыт, клиент закажет прямо из лавки — дополнительные не нужны.
        await callback.answer("Дополнительные блюда — после закрытия приёма.", show_alert=True)
        return
    # Подставляем порции из ВСЕХ отменённых заказов лавки, которые ещё не
    # предлагали (решение от 28.11) — и для кнопки из уведомления об отмене,
    # и для «➕ Дополнительные блюда» на экране выпуска.
    # Ключи — строки: данные FSM хранятся как JSON, а у JSON-словаря ключи всегда строки.
    qty = {str(k): v for k, v in (await issue_service.cancelled_portions(session, issue)).items()}
    await state.set_state(Leftovers.choosing)
    await state.update_data(issue_id=issue.id, qty=qty)
    text = (
        "<b>➕ Дополнительные блюда</b>\nСколько порций можно предложить? Бот выставит их "
        "во «вне лавки» и опубликует пост — клиенты закажут сами, писать вам не нужно."
    )
    if qty:
        names = {item.id: item.name for item in issue.items}
        body = ", ".join(f"{texts.esc(names[int(k)])} — {v}" for k, v in qty.items())
        text += f"\n\nПодставил из отменённых заказов: {body}. Поправьте, если что-то уже ушло."
    await callback.message.answer(
        text, reply_markup=keyboards.leftovers(issue.items, {int(k): v for k, v in qty.items()})
    )
    await callback.answer()


@router.callback_query(Leftovers.choosing, LeftCb.filter())
async def cb_leftovers_edit(callback: CallbackQuery, callback_data: LeftCb, state: FSMContext, session: AsyncSession, bot: Bot) -> None:
    data = await state.get_data()
    issue = await issue_service.get_issue(session, data["issue_id"])
    qty: dict[str, int] = data["qty"]
    action = callback_data.action

    if action in ("plus", "minus", "page"):
        if action != "page":
            key = str(callback_data.item_id)
            qty[key] = max(0, qty.get(key, 0) + (1 if action == "plus" else -1))
            await state.update_data(qty=qty)
        kb = keyboards.leftovers(issue.items, {int(k): v for k, v in qty.items()}, callback_data.page)
        await callback.message.edit_reply_markup(reply_markup=kb)
    elif action == "cancel":
        await state.clear()
        await replace_message(callback, "Отменено.")
    elif action == "publish":
        quantities = {int(k): v for k, v in qty.items() if v > 0}
        chat_id = await settings_service.get_group_chat_id(session)
        if chat_id is None:
            await callback.answer("Группа не подключена.", show_alert=True)
            return
        try:
            items = await issue_service.add_extras(session, issue, quantities)
        except ServiceError as error:
            await callback.answer(str(error), show_alert=True)
            return
        # «Заказать» ведёт в «🧺 Вне лавки» (/start stock); там, если у клиента
        # есть заказ в этой лавке, бот спросит «Куда добавить?».
        me = await bot.me()
        kb = keyboards.order_button(publisher.deep_link(me.username, "stock"))
        try:
            await bot.send_message(chat_id, texts.extras_post(items), reply_markup=kb)
        except TelegramAPIError as error:
            # Порции уже выставлены вне лавки — пост можно повторить оттуда.
            await callback.answer(f"Порции выставлены, но пост не опубликован: {error}", show_alert=True)
            await state.clear()
            return
        await state.clear()
        await replace_message(
            callback, "➕ Дополнительные блюда выставлены во «🧺 Вне лавки», пост опубликован."
        )
    await callback.answer()
