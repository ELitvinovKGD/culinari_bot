"""
Все тексты бота в одном месте.

Хочешь поменять формулировку — меняй здесь, логику трогать не нужно.

Тексты отправляются в режиме HTML (parse_mode="HTML" в __main__.py):
<b>жирный</b>, <i>курсив</i>, <a href="...">ссылка</a>.

ВАЖНО (безопасность): всё, что ввёл человек (имя, адрес, комментарий,
название блюда), перед вставкой в текст пропускаем через esc().
Иначе символ "<" в комментарии клиента сломал бы сообщение, а специально
подобранный текст мог бы, например, вставить чужую ссылку.
"""

import html
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from culinary_bot.config import settings
from culinary_bot.db.models import CartItem, DeliveryType, Issue, IssueItem, IssueKind, IssueStatus, Order, OrderStatus
from culinary_bot.services.money import format_price
from culinary_bot.services.orders import CustomerSummary


def esc(text: str | None) -> str:
    """Экранировать пользовательский текст для HTML: "<" → "&lt;" и т.п."""
    return html.escape(text or "")


def visible_length(html_text: str) -> int:
    """
    Длина текста так, как её считает Telegram: без HTML-тегов.

    Нужна для правила «подпись к фото — максимум 1024 символа».
    """
    without_tags = re.sub(r"<[^>]+>", "", html_text)
    return len(html.unescape(without_tags))


def local_date(moment: datetime | None) -> str:
    """Дата из базы (UTC) → «06.12» в часовом поясе лавки; пусто, если даты нет."""
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(ZoneInfo(settings.timezone)).strftime("%d.%m")


def issue_date(issue: Issue) -> str:
    """
    Дата лавки для списков (решение от 06.12): одинаковые названия различаются
    датой — «GREAT HITS · 29.11» и «GREAT HITS · 06.12».
    Архив — дата завершения, на приёме и закрытые — открытия, черновик — создания.
    """
    if issue.status == IssueStatus.FINISHED:
        return local_date(issue.finished_at)
    return local_date(issue.opened_at or issue.created_at)


def local_time(moment: datetime) -> str:
    """
    Время из базы (UTC) → «25.11, 18:14» в часовом поясе лавки (TIMEZONE в .env).
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)  # SQLite в тестах хранит без пояса
    return moment.astimezone(ZoneInfo(settings.timezone)).strftime("%d.%m, %H:%M")


def order_label(order: Order) -> str:
    """
    Как клиент видит свой заказ: «заказ от 25.11, 18:14».

    Номер заказа клиенту не показываем (решение от 25.11): «№1» или «1-1»
    подсказывает, как мало заказов. Номер видит только шеф.
    """
    return f"заказ от {local_time(order.created_at)}"


# ---------------------------------------------------------------------------
# Общие фразы
# ---------------------------------------------------------------------------

BTN_MENU = "🍽 Меню лавки"
# Старые подписи кнопок: у клиентов на телефонах может остаться прежняя
# клавиатура — нажатие должно работать, пока Telegram её не обновит.
OLD_BTN_MENU = "🍽 Меню"
OLD_BTN_STOCK = "🧺 В наличии"
BTN_MY_ORDERS = "🧾 Мои заказы"
BTN_ADMIN = "⚙️ Админка"
BTN_WRITE_CHEF = "✉️ Написать шефу"
BTN_MY_DATA = "👤 Мои данные"  # раньше была на клавиатуре; теперь — внутри «⚙️ Настройки»
BTN_SETTINGS = "⚙️ Настройки"  # клиент: мои данные, помощь с ботом, удалить данные (29.11)
BTN_STOCK = "🧺 Вне лавки"

# Кнопки режима шефа (нижняя клавиатура админа, решение от 28.11).
# Тексты не совпадают с клиентскими: по тексту бот понимает, какую кнопку нажали,
# и «🧺 Вне лавки» покупателя не должна открывать экран шефа.
BTN_ISSUES = "📦 Выпуски"
BTN_STOCK_ADMIN = "🧺 Блюда вне лавки"
BTN_CATALOG = "🍲 Каталог"
BTN_CLIENT_MODE = "👀 Режим покупателя"
BTN_CHEF_MODE = "👨‍🍳 Режим шефа"
STOCK_EMPTY = "У шефа всё разобрали. Загляните позже 🙂"
NO_CHEF_CONTACT = "Шеф пока не указал контакт. Напишите ему в группе."

WELCOME = "Привет! Здесь можно заказать блюда из «Тайной лавки шефа».\nНажмите «🍽 Меню», чтобы посмотреть текущий выпуск."
NO_OPEN_ISSUE = "Шеф ещё не открыл лавку. Новый выпуск появится в группе."
ISSUE_CLOSED = "Приём заказов уже закрыт."
CART_EMPTY = "Корзина пуста — добавьте хотя бы одно блюдо."
SOMETHING_WRONG = "Что-то пошло не так. Попробуйте ещё раз или напишите шефу."
NOT_ADMIN = "Эта команда только для администраторов."

PRIVACY_NOTICE = (
    "Перед первым заказом коротко о данных:\n\n"
    "Имя, телефон и адрес нужны только для доставки. Телефон и адрес видит только шеф,\n"
    "а в группе появится короткий пост о заказе — с вашим именем, без телефона и адреса.\n"
    "Данные сохранятся, чтобы в следующий раз не вводить их заново.\n"
    "Удалить их можно командой /delete_me."
)

ASK_NAME = "Как вас зовут?"
# Вступление при оформлении заказа (решение от 05.12): сразу ясно, что
# телефон и адрес спросят следующими шагами и в имя их писать не нужно.
ASK_NAME_FIRST = "Теперь заполним данные для заказа - пошагово.\nНачнём: как вас зовут?"
ASK_PHONE = "Номер, по которому шеф сможет вам позвонить?\nНапример: +382 55 555 555"
WRITE_AGAIN = "Хорошо, напишите ещё раз:"


def check_name(name: str) -> str:
    """Мягкая проверка имени: похоже, туда вписали что-то кроме имени."""
    return (
        f"Похоже, тут не только имя - проверьте пожалуйста:\n<b>{esc(name)}</b>\n\n"
        "Телефон и адрес спросим следующими шагами."
    )


def check_phone(phone: str) -> str:
    """Мягкая проверка телефона: мало цифр или посторонние символы."""
    return f"Проверьте номер, пожалуйста - похоже, в нём ошибка:\n<b>{esc(phone)}</b>"
ASK_DELIVERY = "Доставка или самовывоз?"
ASK_ADDRESS = "Адрес доставки? Напишите текстом: город, улица, дом, подъезд, этаж."
ASK_POINT = (
    "Поставьте точку на карте, чтобы шеф вас быстрее нашёл:\n"
    "📎 → Геопозиция → выберите место. Или вставьте ссылку из Google Maps.\n\n"
    "Если не нужно — «Пропустить»."
)
ASK_REC_NAME = "🎁 Заказ другому человеку.\nКак зовут получателя?"
ASK_REC_PHONE = "Телефон получателя — для связи при доставке:"
ASK_PAYER = "Кто платит за этот заказ?"
PAYER_LABEL = {"customer": "оплата: заказчик", "recipient": "оплата: получатель"}
ASK_ADDRESS_NOTE = (
    "🏠 <b>Как найти:</b> подъезд, этаж, домофон, ориентир.\n"
    "Например: <i>2-й подъезд, код 1234, синие ворота</i>\n"
    "Или нажмите «Пропустить»."
)
ASK_COMMENT = "Комментарий к заказу, если нужен.\nНапример: позвонить за час, пожелание по времени."
DELIVERY_LABEL = {DeliveryType.DELIVERY: "доставка", DeliveryType.PICKUP: "самовывоз"}

DELETE_ME_CONFIRM = (
    "Удалить ваши сохранённые данные (имя, телефон, адрес) и корзину?\n"
    "Уже оформленные заказы останутся у шефа, чтобы он смог их доставить."
)
DELETE_ME_DONE = "Готово, данные удалены."

ORDER_STATUS_LABEL = {
    OrderStatus.ACCEPTED: "✅ принят",
    OrderStatus.DELIVERED: "🚚 доставлен",
    OrderStatus.CANCELLED: "❌ отменён",
}
ISSUE_STATUS_LABEL = {
    IssueStatus.DRAFT: "📝 черновик",
    IssueStatus.OPEN: "🟢 приём открыт",
    IssueStatus.CLOSED: "🔒 приём закрыт",
    IssueStatus.FINISHED: "📦 завершён",
}


# ---------------------------------------------------------------------------
# Блюда и пост выпуска
# ---------------------------------------------------------------------------


def item_number(item: IssueItem) -> str:
    """Номер позиции в стиле шефа: 1 → "01"."""
    return f"{item.position:02d}"


def item_block(item: IssueItem) -> str:
    """
    Одно блюдо в посте выпуска, как в постах шефа:

        🍲 01 / Литовский гороховый суп
        Плотный суп с жареной грудинкой.
        700 г / 10 €
    """
    title = f"{esc(item.emoji)} " if item.emoji else ""
    title += f"<b>{item_number(item)} / {esc(item.name)}</b>"
    lines = [title]
    if item.description:
        lines.append(esc(item.description))
    price_line = format_price(item.price_cents)
    if item.portion:
        price_line = f"{esc(item.portion)} / {price_line}"
    lines.append(price_line)
    return "\n".join(lines)


def menu_post_text(issue: Issue, order_link: str | None = None) -> str:
    """
    Текст поста выпуска: шапка, название, блюда, текст после списка.

    order_link — если передан, в конце добавляется ссылка «👉 Заказать»
    (для альбома, под которым нельзя поставить кнопку).
    """
    parts = []
    if issue.header:
        parts.append(esc(issue.header))
    parts.append(f"<b>{esc(issue.title)}</b>")
    for item in issue.items:
        if not item.is_active:
            continue
        if item.is_stock:
            if item.stock_left and item.stock_left > 0:
                parts.append(f"{item_block(item)}\nОсталось: {item.stock_left}")
        else:
            parts.append(item_block(item))
    if issue.footer:
        parts.append(esc(issue.footer))
    if order_link:
        parts.append(f'👉 <a href="{order_link}">Заказать</a>')
    return "\n\n".join(parts)


def portions(n: int) -> str:
    """«1 порция», «2 порции», «5 порций» — русское склонение по числу."""
    if n % 10 == 1 and n % 100 != 11:
        word = "порция"
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = "порции"
    else:
        word = "порций"
    return f"{n} {word}"


GUIDE_TEXT = (
    "<b>Как заказать — 4 шага</b>\n\n"
    "1️⃣ Листайте блюда ◀ ▶, количество — кнопками − +\n"
    "2️⃣ Нажмите зелёную «✅ Оформить заказ»\n"
    "3️⃣ Имя, телефон и адрес — один раз, дальше бот их запомнит\n"
    "4️⃣ Дождитесь сообщения «✅ Ваш заказ принят» — без него шеф заказ не получит"
)

GUIDE_GROUP_TEXT = "🛒 <b>Как заказать в боте</b>\n\n" + GUIDE_TEXT.split("\n\n", 1)[1]

CARD_HINT = "<i>− + — сколько порций · ◀ ▶ — другие блюда</i>"


def card_text(item: IssueItem, index: int, total: int, in_order: int = 0, hint: bool = False) -> str:
    """
    Карточка блюда в карусели клиента (состав — по кнопке «📋 Состав»).

    in_order — сколько этого блюда УЖЕ в оформленном заказе клиента
    (при дозаказе кнопки −/+ меняют только добавку — на кнопке «Добавить: N»).
    hint — подсказка, что за что отвечает: для тех, кто ещё ни разу не заказывал
    (замечание шефа 01.12: в первый раз непонятно, где количество, где листать).
    """
    already = f"\n🧾 Уже в заказе: {in_order}" if in_order else ""
    footer = CARD_HINT if hint else f"<i>Блюдо {index + 1} из {total}</i>"
    return f"{item_block(item)}{already}\n\n{footer}"


# Всплывающее окно Telegram (show_alert) вмещает максимум 200 символов.
ALERT_LIMIT = 200


def composition_text(item: IssueItem) -> str:
    """Текст «📋 Состав» — простой текст без HTML (во всплывающем окне теги не работают)."""
    return f"Состав: {item.composition}"


def cart_button(count: int, total_cents: int) -> str:
    """Подпись кнопки корзины под карточкой."""
    if count == 0:
        return "🛒 Корзина пуста — жмите +"
    return f"✅ Оформить заказ · {count} шт. · {format_price(total_cents)}"


def list_view_text(issue: Issue) -> str:
    """Шапка экрана «полный список блюд» (сами блюда — кнопками)."""
    return f"<b>{esc(issue.title)}</b>\n\nПроверьте количество и нажмите «✅ Оформить заказ».\nНазвание блюда — открыть карточку с фото."


def cart_lines(cart: list[CartItem]) -> str:
    """Строки корзины: «01 Суп × 2 — 20 €»."""
    lines = []
    for ci in cart:
        item = ci.issue_item
        lines.append(f"{item_number(item)} {esc(item.name)} × {ci.quantity} — {format_price(item.price_cents * ci.quantity)}")
    return "\n".join(lines)


def summary_text(cart: list[CartItem], total_cents: int, existing: CustomerSummary | None = None) -> str:
    """
    Экран «Итого».

    existing — уже оформленный заказ клиента в этом выпуске (дозаказ).
    Тогда показываем: что уже заказано, что добавляется, что получится в итоге.
    """
    if existing is None:
        return f"<b>Ваш заказ</b>\n\n{cart_lines(cart)}\n\n<b>Итого: {format_price(total_cents)}</b>"
    # Что получится в итоге: уже заказанное + добавка, по названию блюда.
    result: dict[str, int] = {}
    for (name, _portion, _price, _extra), qty in existing.lines.items():
        result[name] = result.get(name, 0) + qty
    for ci in cart:
        result[ci.issue_item.name] = result.get(ci.issue_item.name, 0) + ci.quantity
    together = ", ".join(f"{esc(name)} × {qty}" for name, qty in result.items())
    return (
        f"<b>Уже заказано:</b>\n{summary_lines(existing)}\n\n"
        f"<b>Добавляете:</b>\n{cart_lines(cart)}\n\n"
        f"<b>В итоге:</b> {together}\n"
        f"<b>К оплате: {format_price(existing.total_cents + total_cents)}</b>"
    )


def where_to_add_text(cart: list[CartItem], total_cents: int) -> str:
    """Несколько заказов (себе и получателям): сначала только «Куда добавить?» (решение от 26.11)."""
    return f"<b>Добавляете:</b>\n{cart_lines(cart)}\n\nНа сумму {format_price(total_cents)}.\n\n<b>Куда добавить?</b>"


def summary_lines(summary: CustomerSummary) -> str:
    """Позиции клиента по всем частям заказа: «• Суп × 3 — 30 €»."""
    return "\n".join(
        f"• {esc(name)}{' (от шефа)' if extra else ''} × {qty} — {format_price(price * qty)}"
        for (name, _portion, price, extra), qty in summary.lines.items()
    )


def contact_text(
    name: str | None,
    phone: str | None,
    delivery_type: str | None,
    address: str | None,
    has_point: bool = False,
    address_note: str | None = None,
) -> str:
    """Сохранённые данные клиента для вопроса «Всё верно?»."""
    lines = [f"Имя: {esc(name)}", f"Телефон: {esc(phone)}"]
    if delivery_type == DeliveryType.PICKUP:
        lines.append("Получение: самовывоз")
    else:
        lines.append("Получение: доставка")
        point = "📍 точка на карте" if has_point else ""
        lines.append(f"Адрес: {' · '.join(x for x in (point, esc(address)) if x)}")
        if address_note:
            lines.append(f"Как найти: {esc(address_note)}")
    return "\n".join(lines)


def saved_data_question(name, phone, delivery_type, address, has_point: bool = False, address_note=None) -> str:
    return f"<b>Ваши данные</b>\n\n{contact_text(name, phone, delivery_type, address, has_point, address_note)}\n\nВсё верно?"


def order_lines(order: Order) -> str:
    """Позиции заказа: обычные и добавленные шефом."""
    lines = []
    for item in order.items:
        mark = " (от шефа)" if item.is_extra else ""
        lines.append(f"• {esc(item.name)}{mark} × {item.quantity} — {format_price(item.price_cents * item.quantity)}")
    return "\n".join(lines)


def order_accepted(order: Order) -> str:
    """Сообщение клиенту после оформления."""
    return (
        f"✅ <b>Ваш заказ принят</b>\n\n{order_lines(order)}\n\n"
        f"Итого: {format_price(order.total_cents)}\n\n"
        "Изменить или отменить заказ можно до выдачи — «🧾 Мои заказы».\n"
        "Когда будет готово, шеф сообщит здесь."
    )


def order_for_customer(order: Order) -> str:
    """Заказ в разделе «Мои заказы»."""
    return (
        f"<b>{order_label(order).capitalize()}</b> · {esc(order.issue.title)} · {ORDER_STATUS_LABEL[order.status]}\n"
        f"{order_lines(order)}\nСумма: {format_price(order.total_cents)}"
    )


def order_added(summary: CustomerSummary) -> str:
    """Сообщение клиенту после дозаказа: что теперь в заказе целиком."""
    return (
        f"✅ <b>Добавлено к заказу</b>\n\n<b>{order_title(summary)} теперь:</b>\n{summary_lines(summary)}\n\n"
        f"К оплате: <b>{format_price(summary.total_cents)}</b>\n\n"
        "Шеф увидит изменение через несколько минут."
    )


def order_title(summary: CustomerSummary) -> str:
    """
    «Ваш заказ» или «🎁 Заказ получателю: Маша».

    Имя не склоняем («для Маша» звучит коряво), поэтому «получателю: Имя».
    """
    return f"🎁 Заказ получателю: {esc(summary.name)}" if summary.recipient_id else "Ваш заказ"


def payer_note(summary: CustomerSummary) -> str:
    """Для подарка — кто платит."""
    if not summary.recipient_id:
        return ""
    return " (платит получатель)" if summary.payer == "recipient" else " (платите вы)"


def issue_order_card(issue: Issue, summary: CustomerSummary, status: str) -> str:
    """Одна карточка заказа в «Моих заказах» (все части вместе): себе или получателю."""
    where = ""
    if summary.recipient_id:
        where = f"\nКуда: {esc(summary.address) or '📍 точка на карте'}"
    return (
        f"<b>{order_title(summary)}</b> · «{esc(issue.title)}» · {status}{where}\n\n{summary_lines(summary)}\n\n"
        f"К оплате: <b>{format_price(summary.total_cents)}</b>{payer_note(summary)}"
    )


# ---------------------------------------------------------------------------
# Сообщения шефу
# ---------------------------------------------------------------------------


def order_status_for_admin(order: Order) -> str:
    """Статус заказа для шефа."""
    return ORDER_STATUS_LABEL[order.status]


def order_for_admin(order: Order, title: str = "Заказ") -> str:
    """Карточка заказа для админа: состав, сумма, контакты."""
    username = f" (@{esc(order.username)})" if order.username else ""
    if order.is_gift:
        customer = order.customer
        orderer = esc(customer.name) or "клиент"
        who = f"{esc(order.name)} 🎁 (заказал(а) {orderer}{username}, {PAYER_LABEL.get(order.payer, '')})"
    else:
        who = f"{esc(order.name)}{username}"
    lines = [
        f"<b>{title} №{order.id}</b> — {who}",
        f"Статус: {order_status_for_admin(order)} · от {local_time(order.created_at)}",
        "",
        order_lines(order),
        "",
        f"Итого: <b>{format_price(order.total_cents)}</b> · {DELIVERY_LABEL.get(order.delivery_type, order.delivery_type)}",
        f"Телефон: {esc(order.phone)}",
    ]
    if not order.username:
        # Без ника шеф не найдёт человека в Telegram (решение от 05.12).
        lines.append(NO_USERNAME_HINT)
    if order.delivery_type == DeliveryType.DELIVERY:
        if order.address:
            # <code> — в Telegram такой текст копируется одним нажатием.
            lines.append(f"Адрес: <code>{esc(order.address)}</code>")
        if order.address_note:
            lines.append(f"Как найти: {esc(order.address_note)}")
        if order.map_url:
            lines.append(f'📍 <a href="{order.map_url}">Точка на карте</a>')
    if order.comment:
        lines.append(f"Комментарий: {esc(order.comment)}")
    return "\n".join(lines)


NO_USERNAME_HINT = "⚠️ Ника нет - написать можно через бота: «👤 Клиент» в заказе"


def admin_client_text(order: Order, *, has_link: bool) -> str:
    """
    Экран «👤 Клиент» у шефа: кто это и что делают кнопки.

    has_link=False — Telegram не дал ссылку на чат (аккаунт скрыт),
    кнопки «💬 Написать клиенту» нет, остаются способы через бота.
    """
    customer = order.customer
    who = esc(customer.name or order.name)
    nick = f"@{esc(order.username)}" if order.username else "нет"
    lines = [f"👤 <b>Клиент заказа №{order.id}</b> — {who}", f"Телефон: {esc(order.phone)}", f"Ник: {nick}", ""]
    if has_link:
        lines.append("💬 — открыть чат с клиентом в Telegram")
    else:
        lines.append("Прямой ссылки на чат нет (аккаунт скрыт) - пишите через бота")
    lines += [
        "✉️ — бот перешлёт ваше сообщение клиенту, ответ придёт вам в личку",
        "📞 — клиенту уйдёт просьба написать вам",
        "✏️ — исправить имя, телефон или адрес в заказе",
    ]
    return "\n".join(lines)


ASK_CHEF_MESSAGE = (
    "Напишите сообщение клиенту - бот перешлёт его от лавки, ответ придёт вам в личку.\n\n"
    "<i>/cancel — отменить</i>"
)
ASK_CLIENT_REPLY = "Напишите ответ шефу - бот перешлёт его.\n\n<i>/cancel — отменить</i>"
ONLY_TEXT = "Можно отправить только текст. Напишите сообщение:"
MESSAGE_SENT = "Отправлено ✅"
MESSAGE_NOT_SENT = "Не доставлено: похоже, клиент заблокировал бота. Попробуйте позвонить."
REPLY_SENT = "Ответ отправлен шефу ✅"
FIX_FIELD_LABEL = {"name": "имя", "phone": "телефон", "address": "адрес"}


def chef_message(summary: str, text: str) -> str:
    """Сообщение от шефа клиенту. Номер заказа клиент не помнит — называем по составу."""
    return f"✉️ <b>Сообщение от шефа</b> по вашему заказу ({esc(summary)}):\n\n{esc(text)}"


def contact_request(summary: str) -> str:
    """«📞 Попросить связаться»: готовый текст, шефу печатать ничего не надо."""
    return (
        f"📞 Шеф не может с вами связаться по вашему заказу: {esc(summary)}\n\n"
        "Напишите ему пожалуйста - кнопка ниже."
    )


def chef_draft(order: Order, summary: str, *, asked: bool, lavka_title: str | None = None) -> str:
    """
    Черновик сообщения шефу — его Telegram вставит в поле ввода (решение от 06.12).

    asked=True — ответ на «📞 Попросить связаться»: «вы просили связаться…»;
    иначе — ответ на обычное сообщение шефа: «пишу по заказу…».
    Номер заказа клиенту в сообщениях не показываем (он его не помнит),
    а шефу в черновике он нужен, чтобы сразу найти заказ.
    lavka_title — название лавки, если открыто несколько (иначе None).
    Это простой текст, без HTML: в поле ввода разметка не работает.
    """
    where = f" в «{lavka_title}»" if lavka_title else ""
    start = "Добрый день, вы просили связаться" if asked else "Добрый день, пишу"
    return f"{start} по заказу №{order.id}{where}: {summary}"


def client_reply_for_admin(order: Order, text: str) -> str:
    """Ответ клиента шефу: от кого и по какому заказу."""
    who = esc(order.customer.name or order.name)
    nick = f" (@{esc(order.username)})" if order.username else ""
    return f"💬 <b>Ответ клиента</b> {who}{nick} по заказу №{order.id}:\n\n{esc(text)}"


def ask_fix_field(field: str) -> str:
    """Шеф исправляет поле заказа."""
    return f"Новое значение - {FIX_FIELD_LABEL[field]}:\n\n<i>/cancel — отменить</i>"


FIX_SAVED = "Исправлено ✅ (в заказе и в данных клиента)"


def new_order_notification(order: Order, *, excel_outdated: bool) -> str:
    """
    Уведомление шефу о новом сформированном заказе.

    excel_outdated — таблицу по выпуску уже скачивали, она устарела.
    Добавка к существующему заказу — сводкой позже, см. order_changes_notification.
    """
    title = "Новый заказ вне лавки" if order.issue.kind == IssueKind.STOCK else "Новый заказ"
    text = "🆕 " + order_for_admin(order, title)
    if excel_outdated:
        text += "\n\n⚠️ Таблица изменилась — пересоберите «📊 Excel», если уже распечатали."
    return text


SETTINGS_TEXT = "⚙️ <b>Настройки</b>"

HELP_TEXT = (
    "🛠 <b>Помощь с ботом</b>\n"
    "Что-то не работает или есть идея? Напишите разработчику.\n"
    "Хотите такого же бота для своего дела — тоже сюда 🙂"
)


def current_value_hint(value: str | None) -> str:
    """Под вопросом «новое значение»: что сейчас — нажатием на текст оно копируется."""
    if not value:
        return ""
    return (
        f"\n\nСейчас: <code>{esc(value)}</code>\n"
        "<i>Нажмите на текст или «📋 Скопировать», вставьте и поправьте.</i>"
    )


def order_changes_notification(
    head: Order, lines: list[str], old_total_cents: int, new_total_cents: int, *, excel_outdated: bool
) -> str:
    """
    Сводка изменений заказа шефу (через 10 минут после последней правки):

        ✏️ Изменение заказа — Ева (@eva)
        Суп 2 → 3
        ➕ Салат 1
        Итого: 42 € (было 30 €)
    """
    username = f" (@{esc(head.username)})" if head.username else ""
    gift = " 🎁" if head.is_gift else ""
    body = "\n".join(esc(line) for line in lines)
    text = (
        f"✏️ <b>Изменение заказа</b> — {esc(head.name)}{gift}{username}\n\n{body}\n\n"
        f"Итого: <b>{format_price(new_total_cents)}</b> (было {format_price(old_total_cents)})"
    )
    if excel_outdated:
        text += "\n\n⚠️ Таблица изменилась — пересоберите «📊 Excel», если уже распечатали."
    return text


def group_cancel_notification(parts: list[Order]) -> str:
    """Клиент отменил заказ целиком (основной + добавки) — шефу одно сообщение, сразу."""
    text = f"❌ <b>Заказ отменён клиентом</b>\n\n{order_for_admin(parts[0])}"
    for part in parts[1:]:
        text += f"\n\n<b>Добавка №{part.id}</b>\n{order_lines(part)}"
    if len(parts) > 1:
        text += f"\n\nВсего: {format_price(sum(p.total_cents for p in parts))}"
    return text


def order_editor_text(issue: Issue, total_cents: int, fixed: list[str]) -> str:
    """Экран правки оформленного заказа."""
    text = f"✏️ <b>Изменение заказа</b> · «{esc(issue.title)}»\nМеняйте −/+ — всё сохраняется сразу."
    if fixed:
        text += "\n\nНе меняется здесь:\n" + "\n".join(fixed)
    return (
        text + f"\n\nИтого: <b>{format_price(total_cents)}</b>\n"
        # Число — из настроек (ORDER_CHANGE_NOTIFY_MINUTES), а не вписано: поменяли
        # в .env — текст сам скажет правду.
        f"Шеф получит изменения одним сообщением через {settings.order_change_notify_minutes} мин после последней правки."
    )


def cancel_notification(order: Order, by: str) -> str:
    who = "клиентом" if by == "customer" else "администратором"
    return f"❌ <b>Заказ №{order.id} отменён {who}</b>\n\n{order_for_admin(order)}"


def shorten(text: str, limit: int = 120) -> str:
    """Обрезать длинный текст для экрана админки: «Last call, хомячки мои! Лечу…»."""
    text = " ".join(text.split())  # переносы строк → пробелы
    return text if len(text) <= limit else text[: limit - 1] + "…"


def cart_reminder(items: list[CartItem], total_cents: int, *, by_chef: bool) -> str:
    """Напоминание клиенту о незавершённом заказе (автоматом через 30 мин или от шефа)."""
    first = "🛒 Шеф напоминает: вы собрали заказ, но не оформили его:" if by_chef else "🛒 Вы собрали заказ, но не оформили его:"
    lines = "\n".join(f"• {esc(ci.issue_item.name)} × {ci.quantity}" for ci in items)
    return (
        f"{first}\n{lines}\nИтого: {format_price(total_cents)}\n\n"
        "Шеф получит заказ только после оформления — это пара минут."
    )


def abandoned_list(carts: list) -> str:
    """Шефу: кто собрал корзину, но не оформил заказ."""
    lines = ["🛒 <b>Не завершили заказ</b>", ""]
    for cart in carts:
        c = cart.customer
        who = f"@{esc(c.username)}" if c.username else "без ника"
        if c.name:
            who += f" ({esc(c.name)})"
        items = ", ".join(f"{esc(ci.issue_item.name)} ×{ci.quantity}" for ci in cart.items)
        lines.append(f"• {who} — {items} — {format_price(cart.total_cents)}")
    lines += ["", "Бот уже напомнил им сам через 30 минут. «✉️ Напомнить всем» — ещё раз, от вас."]
    return "\n".join(lines)


REPEAT_DONE = (
    "🔁 Готов черновик - копия лавки: те же блюда, цены и тексты.\n"
    "Поправьте название (в конце «(повтор)»), цены и состав - и публикуйте."
)
SPECIAL_LABEL = "⭐ Особая лавка: может быть на приёме вместе с обычной, блюда вне лавки к ней не прикрепляются"
SPECIAL_ON = "⭐ Лавка особая: её можно опубликовать, даже пока открыта обычная. Блюда вне лавки к ней не прикрепляются."
SPECIAL_OFF = "Лавка снова обычная: на приёме обычная лавка может быть только одна."
CHOOSE_LAVKA = "Сейчас открыто несколько лавок - какую смотрим?"

# Заказ сообщением в группе (решение от 05.12). Ответы бота в группе короткие,
# служебные удаляются сами через пару минут, чтобы не засорять чат.
CHAT_NOT_UNDERSTOOD = "Не понял заказ - напишите номер блюда и количество через тире, например: 3-2 5-1"
CHAT_NEW_CLIENT = "Чтобы оформить - нажмите кнопку, заказ уже собран"
CHAT_WHICH_LAVKA = "К какой лавке заказ?"
CHAT_CLOSED = "Приём заказов закрыт"
CHAT_STOCK_IN_BOT = "Блюда в наличии заказываются через бота"
CHAT_NOT_YOURS = "Эта кнопка для автора заказа"
CHAT_CONFIRM_WHICH = "Похоже на заказ - к какой лавке?"


def chat_confirm(summary: str) -> str:
    """Сообщение с парами и непонятными словами — переспрашиваем (решение от 06.12)."""
    return f"Похоже на заказ: {esc(summary)} - оформить?"
BTN_CHAT_CHECKOUT = "🛒 Оформить заказ"
BTN_CHAT_STOCK = "🧺 Что есть в наличии"


def issue_for_admin(issue: Issue, orders_count: int, total_cents: int, abandoned: int = 0) -> str:
    """Экран выпуска в админке."""
    lines = [f"<b>{esc(issue.title)}</b>", ISSUE_STATUS_LABEL[issue.status]]
    if issue.is_special:
        lines.append(SPECIAL_LABEL)
    lines.append("")
    lines.append(f"<b>Шапка:</b> {esc(shorten(issue.header)) if issue.header else '— не заполнена'}")
    lines.append(f"<b>После списка:</b> {esc(shorten(issue.footer)) if issue.footer else '—'}")
    lines.append("")
    if not issue.items:
        lines.append("Блюд пока нет — нажмите «➕ Блюдо».")
    for item in issue.items:
        off = "" if item.is_active else " ⛔ снято"
        lines.append(f"{item_number(item)} {esc(item.name)} — {format_price(item.price_cents)}{off}")
    if issue.status != IssueStatus.DRAFT:
        lines += ["", f"Заказов: {orders_count} · на сумму {format_price(total_cents)}"]
    if abandoned:
        lines.append(f"🛒 Не завершили заказ: {abandoned}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Посты в группу и рассылки
# ---------------------------------------------------------------------------


def fill_thanks(template: str, name: str | None, username: str | None) -> str:
    """
    Подставить в последнюю строку поста {имя} и {ник} (решение от 30.11).

        «Спасибо {имя} ({ник}) за поддержку!» → «Спасибо Настя (@nastena) за поддержку!»

    Нет ника — {ник} исчезает вместе с пустыми скобками и лишним пробелом:
    «Спасибо Ева за поддержку!», а не «Спасибо Ева () за поддержку!».
    """
    text = template.replace("{имя}", name or "").replace("{ник}", f"@{username}" if username else "")
    text = re.sub(r"\(\s*\)", "", text)  # пустые скобки
    text = re.sub(r"\s{2,}", " ", text)  # двойные пробелы
    text = re.sub(r"\s+([,!.?)])", r"\1", text)  # пробел перед знаком препинания
    return text.strip()


def order_group_post(order: Order, header: str, footer: str) -> str:
    """
    Пост о заказе в группе: блюда из меню и количество, а в последней строке —
    имя и/или ник заказчика, если шеф вписал туда {имя} / {ник} (решение от 30.11).

    Телефон, адрес, комментарий, номер заказа и позиции шефа сюда НЕ попадают.
    За подарок благодарим того, кто заказал, а не получателя.
    """
    lines = [f"• {esc(item.name)} — {item.quantity}" for item in order.items if not item.is_extra]
    name = order.customer.name if order.is_gift else order.name
    thanks = fill_thanks(footer, name, order.username)
    return f"{esc(header)}\n\n" + "\n".join(lines) + f"\n\n{esc(thanks)}"


def issue_closed_message(issue: Issue) -> str:
    """Автоматическое сообщение клиентам при закрытии приёма."""
    return (
        f"Приём заказов в «{esc(issue.title)}» закрыт.\n"
        "Ваш заказ принят в работу — шеф сообщит здесь, когда будет готово."
    )


def announcement_message(
    issue: Issue, summaries: list[CustomerSummary], texts_by_type: dict[str, str | None], pickup_address: str | None
) -> str:
    """
    «📣 Объявить выдачу» — ОДНО сообщение заказчику со всеми его заказами
    (себе и в подарок), решение от 26.11:

        Всё готово, развожу во вторник.

        Ваш заказ: • Суп × 2 — 20 €
        🎁 Заказ получателю: Маша (Будва, Морская 5): • Сач × 1 — 17 €

        К оплате вами: 37 €
    """
    lines: list[str] = []
    shown_texts: set[str] = set()
    for summary in summaries:
        text = texts_by_type.get(summary.delivery_type) or texts_by_type.get(DeliveryType.DELIVERY) or texts_by_type.get(DeliveryType.PICKUP)
        if text and text not in shown_texts:
            lines.append(esc(text))
            shown_texts.add(text)
    total_by_me = 0
    for summary in summaries:
        where = f" ({esc(summary.address) or '📍 точка на карте'})" if summary.recipient_id else ""
        lines.append(f"\n<b>{order_title(summary)}{where}:</b>")
        lines.append(summary_lines(summary))
        if summary.recipient_id and summary.payer == "recipient":
            lines.append(f"Оплачивает получатель: {format_price(summary.total_cents)}")
        else:
            total_by_me += summary.total_cents
        if summary.delivery_type == DeliveryType.PICKUP and pickup_address:
            lines.append(f"Самовывоз: {esc(pickup_address)}")
    lines.append(f"\n<b>К оплате вами: {format_price(total_by_me)}</b>")
    return "\n".join(lines)


def my_data_text(customer, recipients: list) -> str:
    """Экран «👤 Мои данные»: основные данные и получатели."""
    if customer.has_saved_data():
        own = contact_text(
            customer.name,
            customer.phone,
            customer.delivery_type,
            customer.address,
            customer.latitude is not None,
            customer.address_note,
        )
    else:
        own = "Пока не заполнены — заполнятся при первом заказе."
    lines = ["<b>👤 Мои данные</b>", "", own, "", "<b>Получатели</b> (для заказов другим людям):"]
    if recipients:
        lines += [f"• {esc(r.short())}" for r in recipients]
    else:
        lines.append("пока нет — появятся, когда закажете кому-то «🎁 Другому получателю».")
    return "\n".join(lines)


def extras_post(items: list[IssueItem]) -> str:
    """
    Пост «➕ Дополнительные блюда» в группу (решение от 26.11).

    Не «лишние» и не «остатки» — для клиента это звучит как объедки.
    Кнопка «Заказать» под постом ведёт в «🧺 Вне лавки».
    """
    body = "\n".join(
        f"• {esc(item.name)} — {format_price(item.price_cents)} · осталось {item.stock_left}" for item in items
    )
    return f"🍽 <b>Есть возможность заказать дополнительные блюда:</b>\n\n{body}"


def freed_portions(lines: list[tuple[str, int]]) -> str:
    """Шефу после отмены заказа при закрытой лавке: какие порции освободились."""
    body = ", ".join(f"{esc(name)} — {qty}" for name, qty in lines)
    return f"🍱 Освободились порции: {body}.\nМожно предложить их клиентам как дополнительные блюда."


def extras_finish_question(items: list[IssueItem]) -> str:
    """При «Завершить выпуск»: что делать с неразобранными дополнительными блюдами."""
    body = "\n".join(f"• {esc(item.name)} — {item.stock_left}" for item in items)
    return (
        f"Остались дополнительные блюда из этой лавки:\n{body}\n\n"
        "Оставить их вне лавки? Если сроки хранения позволяют — их ещё смогут заказать."
    )


def price_changed(item: IssueItem, old_cents: int, order: Order) -> str:
    return (
        f"Шеф изменил цену: <b>{esc(item.name)}</b> {format_price(old_cents)} → {format_price(item.price_cents)}.\n"
        f"Ваш {order_label(order)}, новый итог: <b>{format_price(order.total_cents)}</b>.\n"
        "Если не подходит — заказ можно отменить."
    )


def item_changed(item: IssueItem, order: Order) -> str:
    return f"Шеф обновил блюдо в вашем заказе ({order_label(order)}):\n\n{item_block(item)}"


def item_removed(item: IssueItem, order: Order) -> str:
    return (
        f"⚠️ Блюдо <b>{esc(item.name)}</b> из вашего заказа ({order_label(order)}) закончилось.\n"
        "Шеф свяжется с вами."
    )


def item_added(item: IssueItem) -> str:
    """Клиентам с заказом: в лавку добавили блюдо (приходит с фото, если оно есть)."""
    return f"🆕 В лавку добавили новое блюдо:\n\n{item_block(item)}"


def new_item_post(item: IssueItem) -> str:
    """Ответ на пост лавки в группе: новое блюдо (с фото и кнопкой «Заказать»)."""
    return f"🆕 <b>Новое в лавке:</b>\n\n{item_block(item)}"


def extra_added(order: Order, name: str, qty: int, price_cents: int) -> str:
    return (
        f"Шеф добавил в ваш заказ ({order_label(order)}): {esc(name)} × {qty}, {format_price(price_cents * qty)}.\n"
        f"Итого: <b>{format_price(order.total_cents)}</b>"
    )


def cancelled_by_admin(order: Order) -> str:
    return f"Шеф отменил ваш {order_label(order)}. Если это неожиданно — напишите ему."



# ---------------------------------------------------------------------------
# «🧺 Блюда вне лавки»
# ---------------------------------------------------------------------------


def stock_pending_reminder(count: int) -> str:
    """Напоминание шефу после объявления выдачи по лавке."""
    return f"⚠️ Ещё {count} заказ(ов) вне лавки — это сообщение им не пришло."


def stock_view_text(issue: Issue, hold_minutes: int, lavka_title: str | None) -> str:
    """
    Шапка экрана «🧺 Вне лавки» у клиента.

    lavka_title — у клиента есть заказ в лавке (ещё не развезённой): тогда
    подсказываем, что можно добавить к нему и получить вместе. Иначе —
    шеф напишет, когда будет готово (решение от 26.11).
    """
    header = f"{esc(issue.header)}\n\n" if issue.header else ""
    if lavka_title:
        delivery = f"Можно добавить к вашему заказу в «{esc(lavka_title)}» — приедет вместе с ним."
    else:
        delivery = "Шеф напишет, когда будет готово к выдаче."
    return (
        f"🧺 <b>Вне лавки — есть у шефа</b>\n\n{header}{delivery}\n\n"
        f"Корзина бронирует порции на {hold_minutes} мин. Название — открыть карточку с фото."
    )


def stock_item_card(item: IssueItem) -> str:
    """Карточка блюда вне лавки: как в лавке + остаток и состав."""
    composition = f"\n\n<i>Состав: {esc(item.composition)}</i>" if item.composition else ""
    return f"{item_block(item)}\nОсталось: {item.stock_left}{composition}"


def stock_where_text(cart: list[CartItem], total_cents: int) -> str:
    """«Куда добавить?» для блюд вне лавки, когда у клиента есть заказ в лавке."""
    return (
        f"<b>Добавляете:</b>\n{cart_lines(cart)}\n\nНа сумму {format_price(total_cents)}.\n\n"
        "<b>Куда добавить?</b> Всё приедет вместе с доставкой лавки."
    )


def stock_offer(items: list[IssueItem]) -> str:
    """Предложение после заказа из лавки: «Ещё у шефа в наличии: …»."""
    names = ", ".join(esc(item.name) for item in items[:5])
    more = " и другое" if len(items) > 5 else ""
    return f"🧺 Ещё у шефа вне лавки: {names}{more}."


def stock_for_admin(issue: Issue, pending: int, in_lavka: int = 0) -> str:
    """Экран «🧺 Блюда вне лавки» в админке."""
    lines = [f"🧺 <b>{esc(issue.title)}</b>", ""]
    lines.append(f"<b>Шапка поста:</b> {esc(shorten(issue.header)) if issue.header else '— не заполнена'}")
    lines.append("")
    if not issue.items:
        lines.append("Блюд пока нет — нажмите «➕ Блюдо» и укажите, сколько есть.")
    for item in issue.items:
        off = "" if item.is_active else " ⛔ снято"
        lines.append(f"{esc(item.name)} — {format_price(item.price_cents)} · осталось {item.stock_left}{off}")
    lines += ["", f"Отдельных неотданных заказов: {pending}"]
    if in_lavka:
        lines.append(f"Ещё в заказах лавки: {in_lavka} — едут с лавкой")
    return "\n".join(lines)


def stock_only_in_lavka(count: int) -> str:
    """Alert, когда отдельных заказов вне лавки нет, а прицепленные к лавке — есть (до 200 символов)."""
    return (
        f"Отдельных заказов вне лавки нет. Блюда вне лавки есть в заказах лавки ({count}) — "
        "они едут с лавкой, сообщение придёт с «📣 Объявить выдачу»."
    )
