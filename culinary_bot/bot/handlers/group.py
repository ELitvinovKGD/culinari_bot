"""
Группа: /connect — подключить группу к боту (сценарий А13);
#заказ / #вналичии в посте шефа — бот отвечает кнопкой «Заказать».

Бот запоминает ID группы и дальше публикует туда посты выпусков,
анонимные посты о заказах и лишние порции.
"""

import re

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import keyboards, publisher
from culinary_bot.bot.callbacks import SetupCb
from culinary_bot.services import issues as issue_service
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
        link, text, button = publisher.deep_link(bot_username, "menu"), "🛒 Заказать — по кнопке:", "🛒 Заказать"
    else:
        link, text, button = publisher.deep_link(bot_username, "stock"), "🧺 Заказать — по кнопке:", "🧺 Вне лавки"
    await message.reply(text, reply_markup=keyboards.url_button(button, link))
