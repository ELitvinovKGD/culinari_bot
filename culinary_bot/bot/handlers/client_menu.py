"""
Меню для клиента: карусель карточек, полный список и экран «Итого».

Поток (docs/scenarios.md, К1):
    карусель → «Корзина» → полный список → «Дальше» → «Итого» → оформление

Все экраны — одно сообщение, которое обновляется на месте при нажатии
кнопок, чтобы не засорять чат.

Несколько лавок (решение от 05.12). На приёме может быть одна обычная лавка
и сколько угодно особых (например, новогодняя). Какую лавку клиент сейчас
смотрит, хранится в Customer.current_issue_id:
    - открыта одна лавка — она и текущая, всё как раньше;
    - несколько — «🍽 Меню» сначала спрашивает «Какую лавку смотрим?»;
    - кнопка «Заказать» под постом лавки ведёт сразу в её меню (start=menu_<id>);
    - в кнопках карточек и списка зашит id лавки (CardCb/ListCb.issue_id):
      нажали под старой карточкой другой лавки — бот переключится на неё.
Корзина у каждой лавки своя (позиции корзины привязаны к блюдам лавки).
"""

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import keyboards, publisher
from culinary_bot.bot.callbacks import CardCb, CheckoutCb, LavkaCb, ListCb
from culinary_bot.bot.ui import replace_message
from culinary_bot.db.models import Customer, Issue, IssueKind, IssueStatus, IssueItem, utcnow
from culinary_bot.services import ServiceError
from culinary_bot.services import cart as cart_service
from culinary_bot.services import issues as issue_service
from culinary_bot.services import orders as order_service
from culinary_bot.services.money import format_price
from culinary_bot.services.orders import CustomerSummary

router = Router(name="client_menu")


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------


def is_open_lavka(issue: Issue | None) -> bool:
    """Лавка (не «вне лавки») и сейчас принимает заказы."""
    return issue is not None and issue.kind == IssueKind.LAVKA and issue.status == IssueStatus.OPEN


async def current_issue_or_none(session: AsyncSession, customer: Customer, issue_id: int = 0) -> Issue | None:
    """
    Лавка, с которой сейчас работает клиент, или None.

    issue_id — лавка из нажатой кнопки (CardCb/ListCb.issue_id): если она
    ещё на приёме, клиент переключается на неё. Иначе берём запомненную
    (Customer.current_issue_id). Если запомненная уже не на приёме,
    а открыта ровно одна лавка — она. Несколько и не выбрано — None:
    тогда нужно спросить клиента (см. ask_lavka).
    """
    if issue_id:
        issue = await session.get(Issue, issue_id)
        if is_open_lavka(issue):
            customer.current_issue_id = issue.id
            return issue
    if customer.current_issue_id:
        issue = await session.get(Issue, customer.current_issue_id)
        if is_open_lavka(issue):
            return issue
    lavkas = await issue_service.list_open_lavkas(session)
    if len(lavkas) == 1:
        customer.current_issue_id = lavkas[0].id
        return lavkas[0]
    return None


async def ask_lavka(message: Message, lavkas: list[Issue]) -> None:
    """Открыто несколько лавок — «Какую лавку смотрим?» с кнопками."""
    await message.answer(texts.CHOOSE_LAVKA, reply_markup=keyboards.choose_lavka(lavkas))


async def has_stock(session: AsyncSession) -> bool:
    """Есть ли что-то «🧺 Вне лавки» — тогда в меню лавки кнопка-переход туда."""
    stock = await issue_service.find_stock_issue(session)
    return stock is not None and bool(issue_service.stock_available(stock))


async def existing_orders(session: AsyncSession, customer: Customer, issue: Issue) -> list[CustomerSummary]:
    """Все оформленные заказы клиента в этом выпуске: себе и получателям (по сводке на каждый)."""
    parts = await order_service.customer_issue_orders(session, customer, issue)
    return order_service.summarize_by_customer(parts)


async def existing_order(session: AsyncSession, customer: Customer, issue: Issue) -> CustomerSummary | None:
    """
    Уже оформленный заказ клиента СЕБЕ в этом выпуске (все части вместе) или None.

    Если он есть, меню работает в режиме «дозаказа»: показывает, сколько уже
    заказано, а корзина — это добавка к заказу.
    """
    for summary in await existing_orders(session, customer, issue):
        if summary.recipient_id is None:
            return summary
    return None


async def card_view(session: AsyncSession, customer: Customer, issue: Issue, index: int):
    """
    Собрать карточку: (текст, клавиатура, фото).

    index берётся по модулю числа блюд (%), поэтому если блюдо сняли
    с продажи и список укоротился, старая кнопка не сломается.
    """
    items = issue_service.active_items(issue)
    index %= len(items)
    item = items[index]
    cart = await cart_service.get_cart(session, customer, issue)
    qty = cart_service.quantities(cart).get(item.id, 0)
    cart_text = texts.cart_button(cart_service.cart_count(cart), cart_service.cart_total_cents(cart))
    existing = await existing_order(session, customer, issue)
    in_order = existing.menu_quantities.get(item.id, 0) if existing else 0
    # Подсказка «что за что отвечает» — тем, кто ещё ни разу не заказывал.
    newbie = not await order_service.customer_orders(session, customer, limit=1)
    text = texts.card_text(item, index, len(items), in_order, hint=newbie)
    stock_link = await has_stock(session)
    kb = keyboards.card(index, len(items), item, qty, cart_text, stock_link, in_order)
    return text, kb, item.photo_file_id


async def list_view(session: AsyncSession, customer: Customer, issue: Issue, page: int = 0):
    """Собрать экран «полный список»: (текст, клавиатура)."""
    items = issue_service.active_items(issue)
    cart = await cart_service.get_cart(session, customer, issue)
    total = cart_service.cart_total_cents(cart)
    existing = await existing_order(session, customer, issue)
    in_order = existing.menu_quantities if existing else None
    kb = keyboards.list_view(items, cart_service.quantities(cart), format_price(total), in_order, await has_stock(session), page)
    return texts.list_view_text(issue), kb


async def show_menu(message: Message, session: AsyncSession, customer: Customer, issue_id: int = 0) -> None:
    """
    Показать первую карточку лавки (или «лавка закрыта», или выбор лавки).

    issue_id — конкретная лавка (кнопка под её постом, «➕ Дозаказать»):
    сразу её меню, без вопроса. Без него: одна лавка на приёме — её меню,
    несколько — сначала «Какую лавку смотрим?» (решение от 05.12).

    В самый первый раз — сначала инструкция «Как заказать», сразу за ней меню
    (решение от 01.12: люди «натыкали» плюсиков и думали, что заказали).
    """
    issue = None
    if issue_id:
        issue = await session.get(Issue, issue_id)
        if not is_open_lavka(issue):
            issue = None
    lavkas = await issue_service.list_open_lavkas(session)
    if issue is None:
        lavkas = [lavka for lavka in lavkas if issue_service.active_items(lavka)]
        if not lavkas:
            await message.answer(texts.NO_OPEN_ISSUE)
            return
    if customer.guide_seen_at is None:
        await publisher.send_guide(message.bot, session, message.chat.id)
        customer.guide_seen_at = utcnow()
    if issue is None:
        if len(lavkas) > 1:
            await ask_lavka(message, lavkas)
            return
        issue = lavkas[0]
    if not issue_service.active_items(issue):
        await message.answer(texts.NO_OPEN_ISSUE)
        return
    customer.current_issue_id = issue.id
    await send_first_card(message, session, customer, issue)


async def show_cart(message: Message, session: AsyncSession, customer: Customer, issue_id: int) -> None:
    """
    Сразу корзина лавки (полный список с количествами и «✅ Оформить заказ»).

    Сюда ведёт кнопка из группы, когда новый клиент заказал сообщением:
    корзину бот уже собрал, осталось оформить. Лавка закрылась — обычное меню.
    """
    issue = await session.get(Issue, issue_id)
    if not is_open_lavka(issue):
        await show_menu(message, session, customer)
        return
    customer.current_issue_id = issue.id
    text, kb = await list_view(session, customer, issue)
    await message.answer(text, reply_markup=kb)


async def send_first_card(message: Message, session: AsyncSession, customer: Customer, issue: Issue) -> None:
    """Отправить первую карточку меню лавки новым сообщением."""
    text, kb, photo = await card_view(session, customer, issue, 0)
    if photo:
        await message.answer_photo(photo, caption=text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.callback_query(LavkaCb.filter())
async def cb_choose_lavka(callback: CallbackQuery, callback_data: LavkaCb, session: AsyncSession, customer: Customer) -> None:
    """Клиент выбрал лавку на экране «Какую лавку смотрим?» — показать её меню на месте."""
    issue = await session.get(Issue, callback_data.issue_id)
    if not is_open_lavka(issue) or not issue_service.active_items(issue):
        await callback.answer(texts.NO_OPEN_ISSUE, show_alert=True)
        return
    customer.current_issue_id = issue.id
    text, kb, photo = await card_view(session, customer, issue, 0)
    await replace_message(callback, text, kb, photo)
    await callback.answer()


async def get_issue_for_callback(
    callback: CallbackQuery, session: AsyncSession, customer: Customer, issue_id: int = 0
) -> Issue | None:
    """
    Лавка для нажатой кнопки; если её нет — сообщить клиенту и вернуть None.

    Лавок несколько и не понятно, какая, — присылаем выбор лавки.
    """
    issue = await current_issue_or_none(session, customer, issue_id)
    if issue is None:
        lavkas = [lavka for lavka in await issue_service.list_open_lavkas(session) if issue_service.active_items(lavka)]
        if len(lavkas) > 1:
            await callback.answer()
            await ask_lavka(callback.message, lavkas)
            return None
    if issue is None or not issue_service.active_items(issue):
        # show_alert=True — всплывающее окно, а не короткая подсказка сверху.
        await callback.answer(texts.NO_OPEN_ISSUE, show_alert=True)
        return None
    return issue


# ---------------------------------------------------------------------------
# Карусель
# ---------------------------------------------------------------------------


@router.callback_query(CardCb.filter(F.action == "noop"))
@router.callback_query(ListCb.filter(F.action == "noop"))
async def cb_noop(callback: CallbackQuery) -> None:
    """Кнопки-надписи (номер страницы, количество) — просто ничего не делаем."""
    await callback.answer()


@router.callback_query(CardCb.filter(F.action == "comp"))
async def cb_composition(callback: CallbackQuery, callback_data: CardCb, session: AsyncSession) -> None:
    """
    «📋 Состав» — показать состав блюда.

    Короткий — во всплывающем окне (закрыл — снова выбор блюд).
    Длинный (окно вмещает только 200 символов) — отдельным сообщением
    с кнопкой «← К выбору», которая это сообщение убирает.
    """
    item = await session.get(IssueItem, callback_data.item_id)
    if item is None or not item.composition:
        await callback.answer("Состав не указан.", show_alert=True)
        return
    text = texts.composition_text(item)
    if len(text) <= texts.ALERT_LIMIT:
        await callback.answer(text, show_alert=True)
        return
    await callback.message.answer(
        f"<b>{texts.esc(item.name)}</b>\n\n{texts.esc(text)}", reply_markup=keyboards.hide_message(callback_data.index)
    )
    await callback.answer()


@router.callback_query(CardCb.filter(F.action == "hide"))
async def cb_hide(callback: CallbackQuery) -> None:
    """Убрать сообщение с составом — карточка блюда осталась выше."""
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(CardCb.filter(F.action.in_({"show", "plus", "minus"})))
async def cb_card(callback: CallbackQuery, callback_data: CardCb, session: AsyncSession, customer: Customer) -> None:
    """Листание карусели и +/− на карточке."""
    issue = await get_issue_for_callback(callback, session, customer, callback_data.issue_id)
    if issue is None:
        return
    if callback_data.action in ("plus", "minus"):
        item = await session.get(IssueItem, callback_data.item_id)
        # Проверяем, что позиция из ТЕКУЩЕГО выпуска: старая кнопка
        # из прошлого меню не должна добавить в корзину чужое блюдо.
        if item is None or item.issue_id != issue.id:
            await callback.answer(texts.SOMETHING_WRONG, show_alert=True)
            return
        try:
            await cart_service.change_quantity(session, customer, item, +1 if callback_data.action == "plus" else -1)
        except ServiceError as error:
            await callback.answer(str(error), show_alert=True)
            return
    text, kb, photo = await card_view(session, customer, issue, callback_data.index)
    await replace_message(callback, text, kb, photo)
    await callback.answer()


# ---------------------------------------------------------------------------
# Полный список
# ---------------------------------------------------------------------------


@router.callback_query(CheckoutCb.filter(F.action == "list"))
async def cb_open_list(callback: CallbackQuery, session: AsyncSession, customer: Customer) -> None:
    """Кнопка «Корзина» под карточкой или «Изменить» на экране «Итого»."""
    issue = await get_issue_for_callback(callback, session, customer)
    if issue is None:
        return
    text, kb = await list_view(session, customer, issue)
    await replace_message(callback, text, kb)
    await callback.answer()


@router.callback_query(ListCb.filter(F.action.in_({"plus", "minus", "page"})))
async def cb_list_qty(callback: CallbackQuery, callback_data: ListCb, session: AsyncSession, customer: Customer) -> None:
    """+/− в полном списке и переход по страницам (страница сохраняется)."""
    issue = await get_issue_for_callback(callback, session, customer, callback_data.issue_id)
    if issue is None:
        return
    if callback_data.action != "page":
        item = await session.get(IssueItem, callback_data.item_id)
        if item is None or item.issue_id != issue.id:
            await callback.answer(texts.SOMETHING_WRONG, show_alert=True)
            return
        try:
            await cart_service.change_quantity(session, customer, item, +1 if callback_data.action == "plus" else -1)
        except ServiceError as error:
            await callback.answer(str(error), show_alert=True)
            return
    text, kb = await list_view(session, customer, issue, callback_data.page)
    await replace_message(callback, text, kb)
    await callback.answer()


@router.callback_query(ListCb.filter(F.action == "card"))
async def cb_list_card(callback: CallbackQuery, callback_data: ListCb, session: AsyncSession, customer: Customer) -> None:
    """Нажали на название в списке — открыть карточку этого блюда с фото."""
    issue = await get_issue_for_callback(callback, session, customer, callback_data.issue_id)
    if issue is None:
        return
    ids = [item.id for item in issue_service.active_items(issue)]
    index = ids.index(callback_data.item_id) if callback_data.item_id in ids else 0
    text, kb, photo = await card_view(session, customer, issue, index)
    await replace_message(callback, text, kb, photo)
    await callback.answer()


@router.callback_query(ListCb.filter(F.action == "next"))
async def cb_summary(callback: CallbackQuery, callback_data: ListCb, session: AsyncSession, customer: Customer) -> None:
    """«Оформить заказ» — экран «Итого» с выбранными позициями."""
    issue = await get_issue_for_callback(callback, session, customer, callback_data.issue_id)
    if issue is None:
        return
    cart = await cart_service.get_cart(session, customer, issue)
    if not cart:
        await callback.answer(texts.CART_EMPTY, show_alert=True)
        return
    all_orders = await existing_orders(session, customer, issue)
    own = next((s for s in all_orders if s.recipient_id is None), None)
    gifts = [(s.recipient_id, s.name) for s in all_orders if s.recipient_id is not None]
    total = cart_service.cart_total_cents(cart)
    if gifts:
        # Заказов несколько (себе и/или получателям) — сначала только «Куда добавить?»,
        # «Уже заказано» покажем после выбора (решение от 26.11, вариант б).
        await replace_message(callback, texts.where_to_add_text(cart, total), keyboards.where_to_add(own is not None, gifts))
    else:
        await replace_message(callback, texts.summary_text(cart, total, own), keyboards.summary(has_own=own is not None))
    await callback.answer()


@router.callback_query(CheckoutCb.filter(F.action == "pick_to"))
async def cb_pick_to(callback: CallbackQuery, callback_data: CheckoutCb, session: AsyncSession, customer: Customer) -> None:
    """Выбран заказ, к которому добавить: показать итог именно по нему."""
    issue = await get_issue_for_callback(callback, session, customer)
    if issue is None:
        return
    cart = await cart_service.get_cart(session, customer, issue)
    if not cart:
        await callback.answer(texts.CART_EMPTY, show_alert=True)
        return
    rid = callback_data.rid or None
    target = next((s for s in await existing_orders(session, customer, issue) if s.recipient_id == rid), None)
    if target is None:
        await callback.answer("Этот заказ уже нельзя дополнить.", show_alert=True)
        return
    text = texts.summary_text(cart, cart_service.cart_total_cents(cart), target)
    if rid:
        text = f"{texts.order_title(target)}\n\n{text}"
    await replace_message(callback, text, keyboards.add_confirm(callback_data.rid))
    await callback.answer()
