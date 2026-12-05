"""
Группа: /connect — подключить группу к боту (сценарий А13);
#заказ / #вналичии в посте шефа — бот отвечает кнопкой «Заказать»;
заказ сообщением «3-2 5-1» (решение от 05.12).

Бот запоминает ID группы и дальше публикует туда посты выпусков,
анонимные посты о заказах и лишние порции.
"""

import re

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message, ReactionTypeEmoji
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import jobs, keyboards, publisher
from culinary_bot.bot.callbacks import ChatOrderCb, SetupCb
from culinary_bot.bot.handlers import client_orders
from culinary_bot.db.models import Customer, Issue, IssueKind, IssueStatus
from culinary_bot.services import ServiceError, chat_order
from culinary_bot.services import issues as issue_service
from culinary_bot.services import orders as order_service
from culinary_bot.services import settings as settings_service

router = Router(name="group")
# Этот роутер работает только в группах и супергруппах.
router.message.filter(F.chat.type.in_({"group", "supergroup"}))


@router.message(Command("connect"))
async def cmd_connect(message: Message, session: AsyncSession, is_admin: bool, bot: Bot) -> None:
    """
    /connect в группе.

    БЕЗОПАСНОСТЬ: команду принимаем только от админа бота — иначе любой
    участник мог бы «перетянуть» публикации в свою группу.
    Не-админу ничего не отвечаем, чтобы не засорять группу.
    """
    if not is_admin:
        return

    # Проверяем, что бот в группе — администратор с нужными правами.
    me = await bot.get_chat_member(message.chat.id, bot.id)
    if me.status != ChatMemberStatus.ADMINISTRATOR:
        await message.answer("Сделайте бота администратором группы (права: публиковать и удалять сообщения) и повторите /connect.")
        return
    if not getattr(me, "can_delete_messages", False):
        await message.answer("Боту нужно право «Удалять сообщения» — без него не получится убирать посты отменённых заказов.")
        return

    # Смена группы: /connect в другой группе просто заменяет старую.
    # Так делается переход с тестовой группы на настоящую.
    old_id = await settings_service.get_group_chat_id(session)
    old_title = await settings_service.get_value(session, settings_service.GROUP_TITLE)
    await settings_service.set_value(session, settings_service.GROUP_CHAT_ID, str(message.chat.id))
    await settings_service.set_value(session, settings_service.GROUP_TITLE, message.chat.title or "")
    await message.answer("Группа подключена ✅ Сюда будут публиковаться выпуски и заказы.")

    if old_id is not None and old_id != message.chat.id:
        text = f"Группа заменена: «{texts.esc(old_title or 'прежняя')}» → «{texts.esc(message.chat.title)}» ✅"
        if await issue_service.get_open_issue(session) is not None:
            text += (
                "\n\n⚠️ Пост открытого выпуска остался в старой группе — кнопка «🔄 Обновить пост» "
                "теперь работать не будет. Новые посты о заказах пойдут в новую группу."
            )
    else:
        text = f"Группа «{texts.esc(message.chat.title)}» подключена ✅"
    # Пишем админу в личку: если он шёл по мастеру настройки — следующий шаг
    # под рукой, возвращаться в бота и искать кнопку не нужно.
    await publisher.send_safe(
        bot,
        message.from_user.id,
        text,
        keyboards.setup_buttons(("Дальше: контакт для клиентов →", SetupCb(action="step", value="contact"))),
    )


# ---------------------------------------------------------------------------
# #заказ / #вналичии под постами шефа (решение от 01.12)
#
# Шеф пишет в группе обычный пост от себя (текст, фото, что угодно) и в конце
# ставит #заказ. Бот отвечает под постом кнопкой «🛒 Заказать». Отредактировать
# чужое сообщение и добавить под него кнопку Telegram боту не даёт — поэтому
# ответ (reply). Бот видит все сообщения группы, потому что он в ней админ.
# Хештег, а не команда /order: нажатие на хештег просто ищет посты с ним,
# а нажатие на команду отправило бы от клиента мусор в чат.
# ---------------------------------------------------------------------------

TAG_ORDER = re.compile(r"#заказ\b", re.IGNORECASE)
TAG_STOCK = re.compile(r"#вналичии\b", re.IGNORECASE)


# mode="search" — искать хештег в любом месте текста (по умолчанию regexp ищет только в начале).
@router.message(
    F.text.regexp(TAG_ORDER, mode="search")
    | F.caption.regexp(TAG_ORDER, mode="search")
    | F.text.regexp(TAG_STOCK, mode="search")
    | F.caption.regexp(TAG_STOCK, mode="search")
)
async def on_chef_tag(message: Message, session: AsyncSession, is_admin: bool, bot: Bot, bot_username: str) -> None:
    """
    Пост с #заказ / #вналичии — ответить кнопкой. Только посты админов бота
    и только в подключённой группе: на хештег от клиента бот молчит.

    «Анонимный админ» группы пишет от имени самой группы (sender_chat = группа) —
    такое сообщение тоже считаем постом шефа: так публиковать может только админ группы.
    """
    anonymous_admin = message.sender_chat is not None and message.sender_chat.id == message.chat.id
    if not (is_admin or anonymous_admin):
        return
    if message.chat.id != await settings_service.get_group_chat_id(session):
        return
    body = message.text or message.caption or ""
    if TAG_ORDER.search(body):
        # Шеф ответил хештегом на пост лавки — кнопка ведёт в меню этой лавки.
        reply_to = message.reply_to_message.message_id if message.reply_to_message else None
        payload = await issue_service.menu_payload_for_group(session, reply_to)
        link, text, button = publisher.deep_link(bot_username, payload), "🛒 Заказать — по кнопке:", "🛒 Заказать"
    else:
        link, text, button = publisher.deep_link(bot_username, "stock"), "🧺 Заказать — по кнопке:", "🧺 Вне лавки"
    await message.reply(text, reply_markup=keyboards.url_button(button, link))


# ---------------------------------------------------------------------------
# Заказ сообщением в группе (решение от 05.12, «заказ одной строкой»)
#
# Клиент пишет в группе «3-2 5-1» (блюдо №3 — две порции, №5 — одна) или
# каждую пару с новой строки. Разбор текста — services/chat_order.py.
#
#     ответ на пост лавки  → свободно: пары где угодно, остальное — в комментарий;
#     просто сообщение     → строго: только пары и вежливые слова, иначе молчим
#                            (в группе идёт обычная переписка).
#
# Знакомый клиент (данные заполнены) — заказ сразу: 👍 на его сообщение,
# обычный пост «Поступил заказ…» и подтверждение в личку с «Изменить/Отменить».
# Новый — ответ с кнопкой в бота, где корзина уже собрана.
# ---------------------------------------------------------------------------


async def reply_service(message: Message, text: str, reply_markup=None, ttl: int | None = None) -> None:
    """Короткий служебный ответ в группе, который бот сам уберёт через пару минут."""
    sent = await message.reply(text, reply_markup=reply_markup)
    publisher.delete_later(message.bot, sent.chat.id, sent.message_id, publisher.SERVICE_REPLY_TTL if ttl is None else ttl)


async def stock_button(session: AsyncSession, bot_username: str):
    """Кнопка «🧺 Что есть в наличии», если в наличии что-то есть, иначе None."""
    stock = await issue_service.find_stock_issue(session)
    if stock is None or not issue_service.stock_available(stock):
        return None
    return keyboards.url_button(texts.BTN_CHAT_STOCK, publisher.deep_link(bot_username, "stock"))


@router.message(F.text, ~F.text.startswith("/"))
async def on_chat_order(message: Message, session: AsyncSession, customer: Customer, bot_username: str) -> None:
    """Сообщение в группе: похоже на заказ — оформить, иначе промолчать."""
    if message.from_user is None or message.from_user.is_bot or message.sender_chat is not None:
        return  # пишет бот, канал или анонимный админ — это не заказ клиента
    if message.chat.id != await settings_service.get_group_chat_id(session):
        return
    parsed = chat_order.parse(message.text)

    # На какой пост ответили: лавка, «вне лавки» или что-то другое.
    reply_to = message.reply_to_message
    target = await issue_service.issue_for_post(session, reply_to.message_id) if reply_to else None
    replied_text = (reply_to.text or reply_to.caption or "") if reply_to else ""
    if (target is not None and target.kind == IssueKind.STOCK) or TAG_STOCK.search(replied_text):
        # Блюда в наличии сообщением не заказываются — только через бота.
        if chat_order.is_order(parsed, strict=False):
            kb = await stock_button(session, bot_username)
            await reply_service(message, texts.CHAT_STOCK_IN_BOT, kb)
        return

    strict = target is None
    if strict and parsed.pairs and not parsed.clean:
        # Пары есть, но рядом непонятные слова («пожалуйсто 3-2», «3-2 без лука»):
        # молча пропустить — потерять заказ из-за опечатки, оформить сразу —
        # принять за заказ «приеду в 5-6». Поэтому переспрашиваем (решение от 06.12).
        await ask_to_confirm(message, session, parsed, bot_username)
        return
    if not chat_order.is_order(parsed, strict=strict):
        # Ответом на пост лавки написали цифры, но пар не нашлось («3», «уха 2») —
        # человек явно пытался заказать: подсказываем формат. Иначе — обычная переписка.
        if not strict and parsed.has_digits:
            await reply_service(message, texts.CHAT_NOT_UNDERSTOOD)
        return

    if target is not None and target.status != IssueStatus.OPEN:
        await reply_service(message, texts.CHAT_CLOSED, await stock_button(session, bot_username))
        return
    if target is None:
        lavkas = [lavka for lavka in await issue_service.list_open_lavkas(session) if issue_service.active_items(lavka)]
        if not lavkas:
            await reply_service(message, texts.CHAT_CLOSED, await stock_button(session, bot_username))
            return
        if len(lavkas) > 1:
            # Вопрос висит дольше обычного: человеку нужно время выбрать.
            await reply_service(message, texts.CHAT_WHICH_LAVKA, keyboards.chat_choose_lavka(lavkas), ttl=600)
            return
        target = lavkas[0]

    await place_chat_order(message, session, customer, target, parsed, bot_username)


async def ask_to_confirm(message: Message, session: AsyncSession, parsed, bot_username: str) -> None:
    """
    «Похоже на заказ: Уха ×2 - оформить?» [✅ Да] [Нет] — для сообщения не ответом
    на пост, где кроме пар есть непонятные слова.

    Нажать может только автор (проверка в cb_chat_lavka). Никто не нажал —
    вопрос сам исчезнет вместе с остальными служебными ответами.
    Номера не сходятся с лавкой или приём закрыт — это скорее обычная
    переписка («приеду в 5-6»), бот молчит.
    """
    lavkas = [lavka for lavka in await issue_service.list_open_lavkas(session) if issue_service.active_items(lavka)]
    if not lavkas:
        return
    if len(lavkas) > 1:
        # Лавок несколько — сразу спрашиваем, к какой: выбор лавки и есть «да».
        await reply_service(message, texts.CHAT_CONFIRM_WHICH, keyboards.chat_choose_lavka(lavkas, with_no=True), ttl=600)
        return
    lavka = lavkas[0]
    try:
        items = chat_order.match_items(lavka, parsed.pairs)
    except ServiceError:
        return
    summary = ", ".join(f"{item.name} ×{qty}" for item, qty in items.values())
    await reply_service(message, texts.chat_confirm(summary), keyboards.chat_confirm(lavka.id), ttl=600)


@router.callback_query(ChatOrderCb.filter())
async def cb_chat_lavka(
    callback: CallbackQuery, callback_data: ChatOrderCb, session: AsyncSession, customer: Customer, bot_username: str
) -> None:
    """
    Клиент выбрал лавку на вопросе «К какой лавке заказ?» или ответил
    на «Похоже на заказ - оформить?» (issue_id=0 — «Нет»).

    Сам заказ берём из сообщения клиента, на которое бот отвечал вопросом
    (reply_to_message). БЕЗОПАСНОСТЬ: нажать может любой участник группы,
    поэтому проверяем, что нажал автор заказа, — иначе можно было бы
    оформить заказ «за другого».
    """
    question = callback.message
    original = question.reply_to_message if question else None
    if original is None or original.from_user is None or not original.text:
        await callback.answer(texts.SOMETHING_WRONG, show_alert=True)
        return
    if original.from_user.id != callback.from_user.id:
        await callback.answer(texts.CHAT_NOT_YOURS, show_alert=True)
        return
    if not callback_data.issue_id:
        # «Нет» на «Похоже на заказ?» — убираем вопрос, ничего не оформляем.
        await callback.answer()
        try:
            await question.delete()
        except TelegramAPIError:
            pass
        return
    lavka = await session.get(Issue, callback_data.issue_id)
    if lavka is None or lavka.status != IssueStatus.OPEN or lavka.kind != IssueKind.LAVKA:
        await callback.answer(texts.CHAT_CLOSED, show_alert=True)
        return
    await callback.answer()
    try:
        await question.delete()  # вопрос больше не нужен
    except TelegramAPIError:
        pass
    await place_chat_order(original, session, customer, lavka, chat_order.parse(original.text), bot_username)


async def place_chat_order(
    message: Message, session: AsyncSession, customer: Customer, lavka: Issue, parsed, bot_username: str
) -> None:
    """
    Оформить разобранный заказ в лавку: знакомому — сразу, новому — кнопкой в бота.

    message — сообщение клиента в группе (на него ставим 👍 или отвечаем).
    """
    try:
        items = chat_order.match_items(lavka, parsed.pairs)
        await chat_order.fill_cart(session, customer, lavka, items)
    except ServiceError:
        await reply_service(message, texts.CHAT_NOT_UNDERSTOOD)
        return
    customer.current_issue_id = lavka.id

    if not chat_order.is_known(customer):
        # Новый клиент: корзина уже собрана, по кнопке он попадает в бота
        # и дооформляет данные (имя, телефон, адрес) как обычно.
        link = publisher.deep_link(bot_username, f"cart_{lavka.id}")
        await reply_service(message, texts.CHAT_NEW_CLIENT, keyboards.url_button(texts.BTN_CHAT_CHECKOUT, link), ttl=600)
        return

    # Знакомый клиент: заказ себе. Если в этой лавке заказ себе уже есть —
    # это добавка к нему (как «➕ Дозаказать»), шефу придёт сводкой изменений.
    parts = [o for o in await order_service.customer_issue_orders(session, customer, lavka) if o.recipient_id is None]
    base = parts[-1] if parts else None
    try:
        order = await order_service.place_order(session, customer, lavka, parsed.comment or None, base=base)
    except ServiceError:
        await reply_service(message, texts.CHAT_NOT_UNDERSTOOD)
        return
    await jobs.announce_order(message.bot, session, order)

    # 👍 на сообщение клиента: все в группе видят, что заказ принят.
    try:
        await message.bot.set_message_reaction(
            message.chat.id, message.message_id, reaction=[ReactionTypeEmoji(emoji="👍")]
        )
    except TelegramAPIError:
        pass  # реакции в группе могут быть выключены — заказ от этого не страдает

    # В личку — состав, сумма и кнопки «Изменить» / «Отменить».
    kb = await client_orders.order_keyboard(session, order)
    if base is None:
        text = texts.order_accepted(order)
    else:
        text = texts.order_added(order_service.summarize_by_customer(parts + [order])[0])
    await publisher.send_safe(message.bot, customer.tg_id, text, kb)
