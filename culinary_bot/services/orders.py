"""
Заказы: оформление, отмена, доставка, позиции от шефа, итоги по клиентам.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot.db.models import (
    Customer,
    DeliveryType,
    Issue,
    IssueItem,
    IssueKind,
    IssueStatus,
    Order,
    OrderItem,
    OrderStatus,
    Recipient,
    utcnow,
)
from culinary_bot.services import ServiceError
from culinary_bot.services import cart as cart_service

# Telegram разрешает боту удалять сообщения только в течение 48 часов.
# Берём с небольшим запасом, чтобы не упереться в границу.
GROUP_POST_DELETE_WINDOW = timedelta(hours=47, minutes=50)


async def place_order(
    session: AsyncSession,
    customer: Customer,
    issue: Issue,
    comment: str | None,
    base: Order | None = None,
    recipient: Recipient | None = None,
    payer: str | None = None,
) -> Order:
    """
    Оформить заказ из корзины клиента.

    Порядок проверок важен:
    1. Выпуск всё ещё открыт — пока клиент вводил адрес, шеф мог закрыть приём.
    2. В корзине есть хоть что-то (снятые с продажи позиции не учитываются).
    3. У клиента сохранены контакты.

    Название, порция и цена копируются в заказ (снимок на момент оформления).
    Контакты тоже копируются — см. комментарий у models.Order.
    После успешного оформления корзина очищается.

    base — для «дозаказа» (добавить к своему заказу): контакты и адрес берутся
    из уже оформленного заказа, а не из профиля — доставка одна, адрес тот же.
    Внутри добавка — отдельная запись Order (у неё своё окно правки и свой пост
    в группе), но клиенту и в таблице все части показываются как один заказ.

    recipient / payer — заказ другому человеку (в подарок): контакты и адрес —
    получателя, payer — кто платит ("customer" или "recipient").
    """
    if issue.status != IssueStatus.OPEN:
        raise ServiceError("Приём заказов уже закрыт.")
    cart = await cart_service.get_cart(session, customer, issue)
    if not cart:
        raise ServiceError("Корзина пуста — добавьте хотя бы одно блюдо.")
    if base is not None:
        source = base
        recipient_id, payer = base.recipient_id, base.payer
    elif recipient is not None:
        source = recipient
        recipient_id = recipient.id
    else:
        source = customer
        recipient_id, payer = None, None
        if not customer.has_saved_data():
            raise ServiceError("Не заполнены контактные данные.")
    # У получателя нет поля delivery_type: заказ другому — всегда доставка.
    delivery_type = DeliveryType.DELIVERY if recipient is not None else source.delivery_type

    order = Order(
        issue_id=issue.id,
        customer_id=customer.id,
        status=OrderStatus.ACCEPTED,
        name=source.name,
        phone=source.phone,
        username=customer.username,
        delivery_type=delivery_type,
        recipient_id=recipient_id,
        payer=payer,
        address=source.address,
        address_note=source.address_note,
        latitude=source.latitude,
        longitude=source.longitude,
        comment=(comment or "").strip() or None,
        items=[
            OrderItem(
                issue_item_id=ci.issue_item.id,
                name=ci.issue_item.name,
                portion=ci.issue_item.portion,
                price_cents=ci.issue_item.price_cents,
                quantity=ci.quantity,
            )
            for ci in cart
        ],
    )
    session.add(order)
    await cart_service.clear_cart(session, customer, issue)
    # flush, чтобы получить номер заказа (id) до commit.
    await session.flush()
    return order


async def place_stock_order(
    session: AsyncSession,
    customer: Customer,
    stock: Issue,
    comment: str | None,
    base: Order | None = None,
    recipient: Recipient | None = None,
    payer: str | None = None,
    lavka: Issue | None = None,
) -> Order:
    """
    Оформить заказ «🧺 Вне лавки» из корзины блюд вне лавки (решения от 26.11).

    Куда попадает заказ:
    - base — добавка к заказу в лавке (себе или получателю): та же лавка,
      те же контакты; шеф видит строки «🧺» в таблице лавки и везёт вместе;
    - lavka + recipient — НОВЫЙ заказ другому получателю в составе лавки
      (у клиента есть заказ в лавке, а капусту он дарит Маше — едет с лавкой);
    - иначе — отдельный заказ в выпуске «Блюда вне лавки» (себе или получателю):
      шеф отдаст, когда будет готов.
    Бронь в корзине уже держит остаток — здесь он не меняется.
    """
    cart = await cart_service.get_cart(session, customer, stock)
    if not cart:
        raise ServiceError("Корзина пуста — добавьте хотя бы одно блюдо.")
    if base is not None:
        if base.customer_id != customer.id or base.status != OrderStatus.ACCEPTED:
            raise ServiceError("К этому заказу уже нельзя добавить.")
        if base.issue.status not in (IssueStatus.OPEN, IssueStatus.CLOSED):
            raise ServiceError("Эта лавка уже развезена — оформите заказ заново.")
        source, issue_id = base, base.issue_id
        recipient_id, payer = base.recipient_id, base.payer
        delivery_type = base.delivery_type
    else:
        if lavka is not None and lavka.status not in (IssueStatus.OPEN, IssueStatus.CLOSED):
            raise ServiceError("Эта лавка уже развезена.")
        issue_id = lavka.id if lavka is not None else stock.id
        if recipient is not None:
            source, recipient_id = recipient, recipient.id
            delivery_type = DeliveryType.DELIVERY  # заказ другому человеку — всегда доставка
        else:
            if not customer.has_saved_data():
                raise ServiceError("Не заполнены контактные данные.")
            source, recipient_id, payer = customer, None, None
            delivery_type = customer.delivery_type
    order = Order(
        issue_id=issue_id,
        customer_id=customer.id,
        status=OrderStatus.ACCEPTED,
        name=source.name,
        phone=source.phone,
        username=customer.username,
        delivery_type=delivery_type,
        address=source.address,
        address_note=source.address_note,
        latitude=source.latitude,
        longitude=source.longitude,
        recipient_id=recipient_id,
        payer=payer,
        comment=(comment or "").strip() or None,
        items=[
            OrderItem(
                issue_item_id=ci.issue_item.id,
                name=ci.issue_item.name,
                portion=ci.issue_item.portion,
                price_cents=ci.issue_item.price_cents,
                quantity=ci.quantity,
            )
            for ci in cart
        ],
    )
    session.add(order)
    await cart_service.clear_cart(session, customer, stock)
    await session.flush()
    return order


async def pending_stock_count(session: AsyncSession, stock: Issue) -> int:
    """Сколько заказов вне лавки ещё не отдано (для напоминаний шефу)."""
    count = await session.scalar(
        select(func.count()).select_from(Order).where(Order.issue_id == stock.id, Order.status == OrderStatus.ACCEPTED)
    )
    return count or 0


async def lavka_orders_with_stock(session: AsyncSession, stock: Issue) -> list[Order]:
    """
    Неотданные заказы ЛАВОК, к которым прицеплены блюда вне лавки («К моему заказу»).

    Они едут вместе с лавкой, поэтому «📣 Сообщить о готовности заказов» вне лавки
    их не касается — о выдаче напишет «📣 Объявить выдачу» лавки. Счётчик нужен,
    чтобы шеф видел: блюда не пропали.
    """
    result = await session.scalars(
        select(Order)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(IssueItem, IssueItem.id == OrderItem.issue_item_id)
        .where(IssueItem.issue_id == stock.id, Order.issue_id != stock.id, Order.status == OrderStatus.ACCEPTED)
        .distinct()
    )
    return list(result)


async def attachable_orders(session: AsyncSession, customer: Customer) -> list[Order]:
    """
    Заказы клиента в лавках, к которым можно добавить блюда вне лавки:
    лавка обычная (не особая), открыта или закрыта (ещё не развезена), заказ принят.
    По одному (последнему) на пару «лавка + получатель».
    """
    result = await session.scalars(
        select(Order)
        .join(Issue, Issue.id == Order.issue_id)
        .where(
            Order.customer_id == customer.id,
            Order.status == OrderStatus.ACCEPTED,
            Issue.kind == IssueKind.LAVKA,
            Issue.status.in_([IssueStatus.OPEN, IssueStatus.CLOSED]),
            # Особая лавка (например новогодняя) развозится через недели —
            # готовую еду вне лавки к ней не цепляем (решение от 05.12).
            Issue.is_special.is_(False),
        )
        .order_by(Order.id)
    )
    latest: dict[tuple[int, int | None], Order] = {}
    for order in result:
        latest[(order.issue_id, order.recipient_id)] = order
    return list(latest.values())


async def get_order(session: AsyncSession, order_id: int) -> Order:
    """Заказ по номеру или ServiceError."""
    order = await session.get(Order, order_id)
    if order is None:
        raise ServiceError("Заказ не найден.")
    return order


async def cancel_order(session: AsyncSession, order: Order, *, by: str) -> None:
    """
    Отменить заказ. by = "customer" или "admin".

    Решение из допроса: клиент может отменить в любой момент до доставки
    (правило ещё уточняется у шефа).
    """
    if order.status != OrderStatus.ACCEPTED:
        raise ServiceError("Этот заказ уже нельзя отменить.")
    order.status = OrderStatus.CANCELLED
    order.cancelled_at = utcnow()
    order.cancelled_by = by
    # Блюда вне лавки возвращаются в остаток — их снова можно заказать.
    for item in order.items:
        if item.issue_item_id is None:
            continue
        issue_item = await session.get(IssueItem, item.issue_item_id)
        if issue_item is not None and issue_item.is_stock:
            await cart_service.reserve(session, issue_item, -item.quantity)


# ---------------------------------------------------------------------------
# Правка заказа и сводка изменений для шефа (решение от 29.11)
#
# Заказ уходит шефу и в группу СРАЗУ. Клиент может менять его до выдачи:
# −/+ прямо в заказе (edit_quantity) или «➕ Дозаказать» (пока приём открыт). Шефу
# изменения приходят не по одному, а сводкой через 10 минут после последней
# правки (фоновая задача bot/jobs.py): «Суп 2 → 3, ➕ Салат 1».
#
# «Заказ» для клиента — это несколько записей Order (основной + добавки) одного
# получателя в одном выпуске. Сводка и снимок «что видел шеф» хранятся у
# первой из них — «головы» (group_head).
# ---------------------------------------------------------------------------


def _aware(moment: datetime) -> datetime:
    """SQLite в тестах отдаёт время без часового пояса — считаем его UTC."""
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def is_editable(order: Order) -> bool:
    """
    Можно ли менять −/+: заказ лавки ещё не отдан.

    До выдачи, а не до закрытия приёма — так ответил шеф (вопрос 9, 29.11):
    количество в заказе можно менять до выдачи, как и отменять.
    """
    return (
        order.status == OrderStatus.ACCEPTED
        and order.issue.kind == IssueKind.LAVKA
        and order.issue.status in (IssueStatus.OPEN, IssueStatus.CLOSED)
    )


async def group_parts(session: AsyncSession, order: Order) -> list[Order]:
    """Все действующие части заказа, к которому относится order (тот же выпуск и получатель)."""
    return [
        o
        for o in await customer_issue_orders(session, order.customer, order.issue)
        if o.recipient_id == order.recipient_id
    ]


def group_lines(parts: list[Order]) -> dict[str, list]:
    """
    Что сейчас в заказе: {"id позиции": [название, количество]}.

    Позиции «от шефа» не считаем: их добавил сам шеф, сообщать ему о них незачем.
    Ключи — строки, потому что это уйдёт в JSON-колонку (у JSON ключи всегда строки).
    """
    lines: dict[str, list] = {}
    for part in parts:
        for item in part.items:
            if item.is_extra or item.issue_item_id is None:
                continue
            key = str(item.issue_item_id)
            if key in lines:
                lines[key][1] += item.quantity
            else:
                lines[key] = [item.name, item.quantity]
    return lines


def remember_notified(head: Order, parts: list[Order]) -> None:
    """Запомнить, что шеф видит сейчас: от этого снимка считается следующая сводка."""
    head.notified_lines = group_lines(parts)
    head.notified_total = sum(p.total_cents for p in parts)
    head.changes_since = None


def mark_changed(head: Order) -> None:
    """Была правка: сводка уйдёт шефу через N минут после ПОСЛЕДНЕЙ правки."""
    head.changes_since = utcnow()


def change_lines(head: Order, parts: list[Order]) -> list[str]:
    """
    Разница «шеф видел → стало»: ["Суп 2 → 3", "➕ Салат 1", "➖ Хачапури (было 2)"].

    Пусто — по итогу ничего не изменилось (клиент поменял и вернул обратно).
    """
    before = head.notified_lines or {}
    after = group_lines(parts)
    lines = []
    for key in list(before) + [k for k in after if k not in before]:
        old = before.get(key, [None, 0])
        new = after.get(key, [None, 0])
        name = new[0] or old[0]
        if old[1] == new[1]:
            continue
        if old[1] == 0:
            lines.append(f"➕ {name} {new[1]}")
        elif new[1] == 0:
            lines.append(f"➖ {name} (было {old[1]})")
        else:
            lines.append(f"{name} {old[1]} → {new[1]}")
    return lines


async def heads_with_changes(session: AsyncSession, *, older_than_minutes: int | None = None, issue: Issue | None = None) -> list[Order]:
    """
    Заказы с неотправленной сводкой изменений.

    older_than_minutes — только те, где последняя правка была раньше N минут
    назад (фоновая задача); issue — все такие в выпуске (при закрытии приёма).
    """
    query = select(Order).where(Order.changes_since.is_not(None)).order_by(Order.id)
    if older_than_minutes is not None:
        query = query.where(Order.changes_since <= utcnow() - timedelta(minutes=older_than_minutes))
    if issue is not None:
        query = query.where(Order.issue_id == issue.id)
    return list(await session.scalars(query))


async def edit_quantity(session: AsyncSession, order: Order, issue_item: IssueItem, delta: int) -> list[Order]:
    """
    −/+ в уже оформленном заказе (решение от 29.11).

    «+» добавляет в последнюю часть заказа, «−» убирает начиная с последней.
    Часть, в которой не осталось ни одной позиции, отменяется — её пост в
    группе удаляет вызывающий код (возвращаем такие части).
    Всё убрать нельзя: для этого есть «❌ Отменить» (честнее для шефа).
    """
    if not is_editable(order):
        raise ServiceError("Заказ уже отдан — изменить его можно только через шефа.")
    # Снятое с продажи блюдо можно убрать из заказа, но не добавить.
    if issue_item.issue_id != order.issue_id or (delta > 0 and not issue_item.is_active):
        raise ServiceError("Этого блюда уже нет в лавке.")
    parts = await group_parts(session, order)
    head = parts[0]
    emptied: list[Order] = []
    if delta > 0:
        last = parts[-1]
        item = next((i for i in last.items if i.issue_item_id == issue_item.id and not i.is_extra), None)
        if item is None:
            last.items.append(
                OrderItem(
                    issue_item_id=issue_item.id,
                    name=issue_item.name,
                    portion=issue_item.portion,
                    price_cents=issue_item.price_cents,
                    quantity=delta,
                )
            )
        else:
            item.quantity += delta
    else:
        total_now = sum(q for _, q in group_lines(parts).values())
        if total_now + delta <= 0:
            raise ServiceError("Чтобы убрать всё — отмените заказ кнопкой «❌ Отменить».")
        for part in reversed(parts):
            item = next((i for i in part.items if i.issue_item_id == issue_item.id and not i.is_extra), None)
            if item is None:
                continue
            item.quantity -= 1
            if item.quantity <= 0:
                part.items.remove(item)
            if not part.items and part is not head:
                await cancel_order(session, part, by="customer")
                emptied.append(part)
            break
        else:
            raise ServiceError("Этого блюда нет в заказе.")
    mark_changed(head)
    await session.flush()
    return emptied


async def is_reorder(session: AsyncSession, order: Order) -> bool:
    """
    Это добавка к уже оформленному заказу (тому же получателю) в этом выпуске?

    Заказ себе и заказ Маше — разные заказы, поэтому сравниваем и получателя.
    """
    same_recipient = (
        Order.recipient_id.is_(None) if order.recipient_id is None else Order.recipient_id == order.recipient_id
    )
    earlier = await session.scalar(
        select(Order.id).where(
            Order.customer_id == order.customer_id,
            Order.issue_id == order.issue_id,
            Order.id < order.id,
            Order.status != OrderStatus.CANCELLED,
            same_recipient,
        )
    )
    return earlier is not None


def mark_confirmed(order: Order) -> None:
    """Отметить, что шеф и группа узнали о заказе (с 29.11 — сразу при оформлении)."""
    order.confirmed_at = utcnow()


async def cancel_customer_issue(
    session: AsyncSession, customer: Customer, issue: Issue, recipient_id: int | None = None
) -> list[Order]:
    """
    Отменить заказ клиента в выпуске целиком — все его части (основной + добавки).

    recipient_id — какой именно заказ: себе (None) или конкретному получателю.
    Клиент видит один заказ на получателя, значит и «❌ Отменить» отменяет его целиком.
    Возвращает отменённые части (для уведомлений и удаления постов).
    """
    parts = [
        o
        for o in await customer_issue_orders(session, customer, issue)
        if o.status == OrderStatus.ACCEPTED and o.recipient_id == recipient_id
    ]
    if not parts:
        raise ServiceError("Этот заказ уже нельзя отменить.")
    for order in parts:
        await cancel_order(session, order, by="customer")
    # Заказ отменён целиком — сводка изменений больше не нужна: шеф узнает об отмене сразу.
    parts[0].changes_since = None
    return parts


def mark_delivered(order: Order) -> None:
    """Отметить заказ доставленным."""
    if order.status != OrderStatus.ACCEPTED:
        raise ServiceError("Отметить доставку можно только у принятого заказа.")
    order.status = OrderStatus.DELIVERED
    order.delivered_at = utcnow()


async def add_extra_item(session: AsyncSession, order: Order, *, name: str, quantity: int, price_cents: int) -> OrderItem:
    """
    Добавить в заказ позицию от шефа (не из меню): «Наливка ×1, 8 €».

    Такая позиция входит в сумму и лист доставки, но не в таблицу производства.
    """
    if order.status == OrderStatus.CANCELLED:
        raise ServiceError("Заказ отменён.")
    if not name.strip():
        raise ServiceError("Название не может быть пустым.")
    if not 1 <= quantity <= 100:
        raise ServiceError("Количество — от 1 до 100.")
    extra = OrderItem(name=name.strip(), quantity=quantity, price_cents=price_cents, is_extra=True)
    order.items.append(extra)
    await session.flush()
    return extra


async def remove_extra_item(session: AsyncSession, order: Order, order_item_id: int) -> None:
    """Удалить позицию шефа. Позиции из меню так удалить нельзя — только отменой заказа."""
    for item in order.items:
        if item.id == order_item_id:
            if not item.is_extra:
                raise ServiceError("Удалить можно только позицию, добавленную шефом.")
            order.items.remove(item)
            await session.flush()
            return
    raise ServiceError("Позиция не найдена.")


def can_delete_group_post(order: Order) -> bool:
    """Можно ли ещё удалить пост о заказе в группе (прошло меньше 48 часов)."""
    if order.group_message_id is None or order.group_message_sent_at is None:
        return False
    return utcnow() - _aware(order.group_message_sent_at) < GROUP_POST_DELETE_WINDOW


# ---------------------------------------------------------------------------
# Списки и итоги
# ---------------------------------------------------------------------------


async def issue_orders(session: AsyncSession, issue: Issue, *, include_cancelled: bool = True) -> list[Order]:
    """Все заказы выпуска по номеру."""
    query = select(Order).where(Order.issue_id == issue.id).order_by(Order.id)
    if not include_cancelled:
        query = query.where(Order.status != OrderStatus.CANCELLED)
    return list(await session.scalars(query))


async def customer_orders(session: AsyncSession, customer: Customer, limit: int = 20) -> list[Order]:
    """Последние заказы клиента, новые первыми."""
    result = await session.scalars(
        select(Order).where(Order.customer_id == customer.id).order_by(Order.id.desc()).limit(limit)
    )
    return list(result)


async def customer_issue_orders(session: AsyncSession, customer: Customer, issue: Issue) -> list[Order]:
    """Действующие заказы клиента в одном выпуске (для общей суммы и дозаказа)."""
    result = await session.scalars(
        select(Order)
        .where(
            Order.customer_id == customer.id,
            Order.issue_id == issue.id,
            Order.status != OrderStatus.CANCELLED,
        )
        .order_by(Order.id)
    )
    return list(result)


@dataclass
class CustomerSummary:
    """
    Все действующие заказы одного клиента в выпуске, сложенные вместе.

    Нужна для решения «несколько заказов — одна доставка»: в сообщении
    о доставке, в листе доставки и в таблице производства клиент — одна строка.

    @dataclass — сокращённая запись класса для хранения данных: Python сам
    создаёт __init__ по перечисленным полям.
    """

    customer_id: int
    name: str  # имя получателя (для заказа себе — самого клиента)
    phone: str
    username: str | None
    delivery_type: str
    address: str | None
    map_url: str | None = None
    address_note: str | None = None  # как найти: подъезд, этаж, ориентир
    recipient_id: int | None = None  # None — заказ себе
    orderer_name: str | None = None  # кто заказал (для подарка — заказчик)
    payer: str | None = None  # кто платит за подарок: "customer" / "recipient"
    order_ids: list[int] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    # {(название, порция, цена, это_позиция_шефа): количество}
    lines: dict[tuple[str, str | None, int, bool], int] = field(default_factory=dict)
    # {id позиции выпуска: количество} — для таблицы производства
    menu_quantities: dict[int, int] = field(default_factory=dict)

    @property
    def total_cents(self) -> int:
        """Общая сумма по всем заказам клиента в выпуске."""
        return sum(price * qty for (_, _, price, _), qty in self.lines.items())


def summarize_by_customer(orders: list[Order]) -> list[CustomerSummary]:
    """
    Сложить заказы по «доставкам»: клиент + получатель (отменённые пропускаются).

    Заказ Евы себе и заказ Евы для Маши — две разные сводки (две доставки).
    Порядок (решение от 26.11): все заказы одного клиента стоят РЯДОМ —
    сначала себе, потом подарки, — даже если между ними заказывали другие.
    Клиенты — по времени их первого заказа.

    Контакты берём из ПОСЛЕДНЕЙ части — она самая актуальная.
    """
    summaries: dict[tuple[int, int | None], CustomerSummary] = {}
    first_order_of_customer: dict[int, int] = {}
    first_order_of_group: dict[tuple[int, int | None], int] = {}
    for order in sorted(orders, key=lambda o: o.id):
        if order.status == OrderStatus.CANCELLED:
            continue
        key = (order.customer_id, order.recipient_id)
        first_order_of_customer.setdefault(order.customer_id, order.id)
        first_order_of_group.setdefault(key, order.id)
        summary = summaries.get(key)
        if summary is None:
            summary = CustomerSummary(
                customer_id=order.customer_id,
                name=order.name,
                phone=order.phone,
                username=order.username,
                delivery_type=order.delivery_type,
                address=order.address,
                map_url=order.map_url,
                address_note=order.address_note,
                recipient_id=order.recipient_id,
                payer=order.payer,
            )
            summaries[key] = summary
        else:
            summary.name, summary.phone, summary.username = order.name, order.phone, order.username
            summary.delivery_type, summary.address = order.delivery_type, order.address
            summary.map_url = order.map_url
            summary.address_note = order.address_note
        if order.recipient_id is not None:
            customer = order.customer
            summary.orderer_name = customer.name or (f"@{customer.username}" if customer.username else "клиент")
        summary.order_ids.append(order.id)
        if order.comment:
            summary.comments.append(order.comment)
        for item in order.items:
            line_key = (item.name, item.portion, item.price_cents, item.is_extra)
            summary.lines[line_key] = summary.lines.get(line_key, 0) + item.quantity
            if item.issue_item_id is not None and not item.is_extra:
                summary.menu_quantities[item.issue_item_id] = (
                    summary.menu_quantities.get(item.issue_item_id, 0) + item.quantity
                )

    def position(key: tuple[int, int | None]) -> tuple[int, int, int]:
        customer_id, recipient_id = key
        return (first_order_of_customer[customer_id], 0 if recipient_id is None else 1, first_order_of_group[key])

    return [summaries[key] for key in sorted(summaries, key=position)]


# ---------------------------------------------------------------------------
# Контакты клиента в заказе (решение от 05.12)
#
# Шеф исправляет имя, телефон или адрес прямо в заказе: клиентка вписала
# в поле «имя» сразу всё, или телефон оказался с ошибкой.
# ---------------------------------------------------------------------------

CONTACT_FIELDS = ("name", "phone", "address")


async def update_contact(session: AsyncSession, order: Order, field: str, value: str) -> None:
    """
    Исправить контакт в заказе — во всех его частях и в профиле.

    Части: «заказ» для клиента — это голова и добавки (см. group_parts),
    у каждой своя копия контактов, поэтому правим все, иначе в Excel и в
    списке у шефа остались бы старые данные.

    Профиль: заказ себе → данные клиента (Customer), подарок → получатель
    из записной книжки (Recipient). Так ошибка не повторится в следующем
    заказе, где бот подставит сохранённые данные.

    Адрес меняем только текстом: точка на карте остаётся прежней — шеф
    правит опечатку, а не переезд клиента.
    """
    if field not in CONTACT_FIELDS:
        raise ServiceError("Неизвестное поле.")
    value = value.strip()
    if not value:
        raise ServiceError("Пустое значение.")
    limits = {"name": 100, "phone": 32, "address": 500}
    if len(value) > limits[field]:
        raise ServiceError(f"Слишком длинно (до {limits[field]} символов).")
    if field == "address" and order.delivery_type != DeliveryType.DELIVERY:
        raise ServiceError("Это самовывоз — адреса в заказе нет.")

    parts = await group_parts(session, order)
    if order not in parts:
        parts.append(order)
    for part in parts:
        setattr(part, field, value)

    if order.recipient_id is not None:
        if order.recipient is not None:
            setattr(order.recipient, field, value)
    else:
        setattr(order.customer, field, value)


async def order_summary(session: AsyncSession, order: Order) -> str:
    """
    Состав заказа одной строкой: «Уха Донская ×1, Фило пирог ×1».

    Клиент не помнит номер заказа (решение от 05.12), поэтому в сообщениях
    от шефа называем заказ по составу. Берём все части заказа вместе.
    """
    parts = await group_parts(session, order)
    if order not in parts:
        parts.append(order)
    counts: dict[str, int] = {}
    for part in parts:
        for item in part.items:
            counts[item.name] = counts.get(item.name, 0) + item.quantity
    return ", ".join(f"{name} ×{qty}" for name, qty in counts.items())
