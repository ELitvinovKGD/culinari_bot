"""
Тесты основной логики: корзина, оформление, отмена, цены, итоги по клиентам.

Каждый тест — один сценарий из docs/scenarios.md в миниатюре.
Структура почти всегда одна: подготовка → действие → проверка (assert).
Запуск: `pytest` в корне проекта.
"""

import pytest

from culinary_bot.db.models import IssueStatus, OrderStatus
from culinary_bot.services import ServiceError, cart, issues, orders
from culinary_bot.services.customers import clean_phone, name_looks_wrong, phone_looks_wrong
from culinary_bot.services.money import format_price, parse_price
from tests.conftest import make_customer


async def test_place_order_copies_prices_and_clears_cart(session, open_issue):
    """К1: заказ сохраняет цены на момент оформления, корзина очищается."""
    customer = await make_customer(session)
    soup, patties = open_issue.items
    await cart.change_quantity(session, customer, soup, +1)
    await cart.change_quantity(session, customer, soup, +1)
    await cart.change_quantity(session, customer, patties, +1)

    order = await orders.place_order(session, customer, open_issue, comment="позвонить за час")

    assert order.status == OrderStatus.ACCEPTED
    assert order.total_cents == 2 * 1000 + 1250
    assert order.address == "ул. Руставели 1"
    assert await cart.get_cart(session, customer, open_issue) == []

    # Шеф меняет цену только для новых заказов — старый заказ не меняется.
    await issues.change_item_price(session, soup, 1500, apply_to_orders=False)
    assert order.total_cents == 2 * 1000 + 1250


async def test_price_change_applied_to_orders(session, open_issue):
    """А3: «рыба подорожала» — шеф применяет новую цену к оформленным заказам."""
    customer = await make_customer(session)
    soup = open_issue.items[0]
    await cart.change_quantity(session, customer, soup, +1)
    order = await orders.place_order(session, customer, open_issue, comment=None)

    changed = await issues.change_item_price(session, soup, 1200, apply_to_orders=True)

    assert [o.id for o in changed] == [order.id]
    assert order.total_cents == 1200


async def test_cannot_order_from_closed_issue(session, open_issue):
    """К1, особый случай: пока клиент оформлял, шеф закрыл приём."""
    customer = await make_customer(session)
    await cart.change_quantity(session, customer, open_issue.items[0], +1)
    await issues.close_issue(session, open_issue)

    with pytest.raises(ServiceError):
        await orders.place_order(session, customer, open_issue, comment=None)
    # При закрытии корзины очищаются.
    assert await cart.get_cart(session, customer, open_issue) == []


async def test_empty_cart_is_rejected(session, open_issue):
    """Нельзя оформить пустую корзину."""
    customer = await make_customer(session)
    with pytest.raises(ServiceError):
        await orders.place_order(session, customer, open_issue, comment=None)


async def test_deactivated_item_leaves_cart(session, open_issue):
    """Снятое с продажи блюдо исчезает из корзины и его нельзя добавить."""
    customer = await make_customer(session)
    soup = open_issue.items[0]
    await cart.change_quantity(session, customer, soup, +1)

    await issues.set_item_active(session, soup, False)

    assert await cart.get_cart(session, customer, open_issue) == []
    with pytest.raises(ServiceError):
        await cart.change_quantity(session, customer, soup, +1)


async def test_cancel_only_accepted(session, open_issue):
    """К4: отменить можно принятый заказ, доставленный — нельзя."""
    customer = await make_customer(session)
    await cart.change_quantity(session, customer, open_issue.items[0], +1)
    order = await orders.place_order(session, customer, open_issue, comment=None)

    await orders.cancel_order(session, order, by="customer")
    assert order.status == OrderStatus.CANCELLED
    with pytest.raises(ServiceError):
        await orders.cancel_order(session, order, by="customer")


async def test_reorder_is_summed_per_customer(session, open_issue):
    """К3: два заказа одного клиента складываются, отменённый не учитывается."""
    eva = await make_customer(session, tg_id=1, name="Ева")
    ivan = await make_customer(session, tg_id=2, name="Иван")
    soup, patties = open_issue.items

    await cart.change_quantity(session, eva, soup, +1)
    first = await orders.place_order(session, eva, open_issue, comment=None)
    await cart.change_quantity(session, eva, soup, +1)
    await cart.change_quantity(session, eva, patties, +1)
    await orders.place_order(session, eva, open_issue, comment="домофон 12")
    await cart.change_quantity(session, ivan, patties, +1)
    ivan_order = await orders.place_order(session, ivan, open_issue, comment=None)
    await orders.cancel_order(session, ivan_order, by="customer")

    # Позиция от шефа: входит в сумму, но не в производство.
    await orders.add_extra_item(session, first, name="Наливка", quantity=1, price_cents=800)

    all_orders = await orders.issue_orders(session, open_issue)
    summaries = orders.summarize_by_customer(all_orders)

    assert len(summaries) == 1  # Иван отменил — его нет
    eva_summary = summaries[0]
    assert eva_summary.menu_quantities == {soup.id: 2, patties.id: 1}
    assert eva_summary.total_cents == 2 * 1000 + 1250 + 800
    assert eva_summary.comments == ["домофон 12"]


async def test_only_one_open_issue(session, open_issue):
    """А2: второй выпуск нельзя открыть, пока первый принимает заказы."""
    second = await issues.create_draft(session, "Второй")
    with pytest.raises(ServiceError):
        await issues.open_issue(session, second)


async def test_finish_requires_delivery_marks(session, open_issue):
    """А9: завершение с неотмеченными заказами — только с явным подтверждением."""
    customer = await make_customer(session)
    await cart.change_quantity(session, customer, open_issue.items[0], +1)
    order = await orders.place_order(session, customer, open_issue, comment=None)
    await issues.close_issue(session, open_issue)
    all_orders = await orders.issue_orders(session, open_issue)

    with pytest.raises(ServiceError):
        issues.finish_issue(open_issue, all_orders, mark_delivered=False)
    issues.finish_issue(open_issue, all_orders, mark_delivered=True)

    assert open_issue.status == IssueStatus.FINISHED
    assert order.status == OrderStatus.DELIVERED


async def test_item_with_orders_cannot_be_removed(session, open_issue):
    """Позицию, которую заказывали, можно только снять с продажи, не удалить."""
    customer = await make_customer(session)
    soup = open_issue.items[0]
    await cart.change_quantity(session, customer, soup, +1)
    await orders.place_order(session, customer, open_issue, comment=None)

    with pytest.raises(ServiceError):
        await issues.remove_item(session, soup)


@pytest.mark.parametrize(
    ("text", "cents"),
    [("10", 1000), ("10.5", 1050), ("10,50", 1050), ("12 €", 1200), ("9е", 900), ("10.15", 1015)],
)
def test_parse_price(text, cents):
    """Шеф пишет цену как привык — бот понимает."""
    assert parse_price(text) == cents


def test_format_price():
    assert format_price(1000) == "10 €"
    assert format_price(1050) == "10.50 €"


@pytest.mark.parametrize("bad", ["abc", "12", "+7 (999) abc-12-34", "1234567"])
def test_phone_looks_wrong(bad):
    assert phone_looks_wrong(bad)


@pytest.mark.parametrize("good", ["557692377", "+995 (557) 69-23-77", "+382 55 555 555"])
def test_phone_looks_ok(good):
    assert not phone_looks_wrong(good)


def test_clean_phone_and_name():
    assert clean_phone(" 557692377 ") == "557692377"
    with pytest.raises(ServiceError):
        clean_phone("   ")
    with pytest.raises(ServiceError):
        clean_phone("1" * 40)
    assert not name_looks_wrong("Наталья")
    assert name_looks_wrong("Ирина +38268570910")
    assert name_looks_wrong("Ирина Глициновна Тиватская")


async def test_edit_in_place_and_change_lines(session, open_issue):
    """
    Правка оформленного заказа (решение от 29.11): −/+ меняют сам заказ,
    сводка «было → стало» считается от того, что видел шеф; всё убрать нельзя.
    """
    customer = await make_customer(session)
    soup = open_issue.items[0]
    await cart.change_quantity(session, customer, soup, +2)
    order = await orders.place_order(session, customer, open_issue, comment=None)
    parts = await orders.group_parts(session, order)
    orders.remember_notified(order, parts)  # шеф увидел «Суп 2»
    assert orders.is_editable(order)

    await orders.edit_quantity(session, order, soup, +1)
    assert order.changes_since is not None
    assert orders.change_lines(order, await orders.group_parts(session, order)) == [f"{soup.name} 2 → 3"]

    # Туда и обратно — по итогу ничего не изменилось, сводки не будет.
    await orders.edit_quantity(session, order, soup, -1)
    assert orders.change_lines(order, await orders.group_parts(session, order)) == []

    await orders.edit_quantity(session, order, soup, -1)
    with pytest.raises(ServiceError):
        await orders.edit_quantity(session, order, soup, -1)  # последний суп — только отменой

    # Сводку ждут только правки старше N минут.
    assert await orders.heads_with_changes(session, older_than_minutes=10) == []
    assert [o.id for o in await orders.heads_with_changes(session, older_than_minutes=0)] == [order.id]


async def test_is_reorder(session, open_issue):
    customer = await make_customer(session)
    soup = open_issue.items[0]
    await cart.change_quantity(session, customer, soup, +1)
    first = await orders.place_order(session, customer, open_issue, comment=None)
    await cart.change_quantity(session, customer, soup, +1)
    second = await orders.place_order(session, customer, open_issue, comment=None)
    assert not await orders.is_reorder(session, first)
    assert await orders.is_reorder(session, second)


async def test_announce_only_after_close(session, open_issue):
    with pytest.raises(ServiceError):
        issues.announce(open_issue, "Развожу во вторник", None)
    await issues.close_issue(session, open_issue)
    issues.announce(open_issue, "Развожу во вторник", "Забрать в среду")
    assert open_issue.pickup_text == "Забрать в среду"


@pytest.mark.parametrize("raw", ["@chef_anton", "chef_anton", "t.me/chef_anton", "https://t.me/chef_anton/"])
def test_normalize_username(raw):
    from culinary_bot.services.settings import normalize_username

    assert normalize_username(raw) == "chef_anton"


@pytest.mark.parametrize("bad", ["@ab", "шеф", "chef anton"])
def test_bad_username(bad):
    from culinary_bot.services.settings import normalize_username

    with pytest.raises(ServiceError):
        normalize_username(bad)


@pytest.mark.parametrize(
    ("url", "coords"),
    [
        ("https://www.google.com/maps/@42.2864,18.8400,17z", (42.2864, 18.84)),
        ("https://maps.google.com/?q=42.28,18.84", (42.28, 18.84)),
        ("https://www.google.com/maps/place/X/@42.27,18.83,15z/data=!3m1!4b1!8m2!3d42.2911!4d18.8403", (42.2911, 18.8403)),
        ("https://www.google.com/maps/search/?api=1&query=42.1%2C19.1", (42.1, 19.1)),
    ],
)
def test_coords_from_maps_link(url, coords):
    """Ссылка из Google Maps превращается в точку (для точного места берётся !3d/!4d, а не центр карты)."""
    from culinary_bot.services.geocode import coords_from_url

    assert coords_from_url(url) == coords


def test_find_maps_link():
    from culinary_bot.services.geocode import find_maps_link

    assert find_maps_link("вот https://maps.app.goo.gl/AbC123 спасибо") == "https://maps.app.goo.gl/AbC123"
    assert find_maps_link("ул. Морская 5, Будва") is None


async def test_set_value_is_upsert(session):
    """
    Запись настройки — «вставь или обнови» одной командой (30.11): повторная
    запись не падает, а читается всегда свежее значение.
    """
    from culinary_bot.services import settings as settings_service

    await settings_service.set_value(session, "group_chat_id", "-100")
    assert await settings_service.get_value(session, "group_chat_id") == "-100"
    await settings_service.set_value(session, "group_chat_id", "-200")  # раньше здесь могла быть гонка
    assert await settings_service.get_value(session, "group_chat_id") == "-200"


def test_fill_thanks():
    """{имя} и {ник} в последней строке поста; без ника — ни пустых скобок, ни двойных пробелов."""
    from culinary_bot.texts import fill_thanks

    assert fill_thanks("Спасибо {имя} ({ник}) за поддержку!", "Настя", "nastena") == "Спасибо Настя (@nastena) за поддержку!"
    assert fill_thanks("Спасибо {имя} ({ник}) за поддержку!", "Ева", None) == "Спасибо Ева за поддержку!"
    assert fill_thanks("Спасибо {ник} за поддержку! ❤️", "Ева", None) == "Спасибо за поддержку! ❤️"
    assert fill_thanks("Спасибо за поддержку! ❤️", "Ева", "eva") == "Спасибо за поддержку! ❤️"


async def test_group_post_thanks_with_name_and_nick(session, open_issue):
    """Последняя строка поста о заказе: {имя} и {ник} заказчика (30.11)."""
    from culinary_bot.texts import order_group_post

    customer = await make_customer(session)
    customer.username = "nastena_mol4un"
    await cart.change_quantity(session, customer, open_issue.items[0], +2)
    order = await orders.place_order(session, customer, open_issue, comment=None)
    order.username = "nastena_mol4un"
    post = order_group_post(order, "Поступил заказ:", "Спасибо {имя} ({ник}) за поддержку!")
    assert post.endswith(f"Спасибо {order.name} (@nastena_mol4un) за поддержку!")
    assert "— 2" in post and order.phone not in post
