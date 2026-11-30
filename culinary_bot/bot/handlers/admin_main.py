"""
Главное меню админки, настройки, список админов и личные уведомления.

Весь этот роутер закрыт фильтром IsAdmin (см. handlers/__init__.py),
поэтому внутри обработчиков проверять «админ ли это» уже не нужно.
"""

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import keyboards, publisher
from culinary_bot.bot.callbacks import AdmCb, AdminsCb, SetCb
from culinary_bot.bot.handlers import admin_picker, admin_setup, admin_stock
from culinary_bot.bot.publisher import deep_link
from culinary_bot.bot.ui import replace_message
from culinary_bot.db.models import Admin
from culinary_bot.services import ServiceError
from culinary_bot.services import admins as admin_service
from culinary_bot.services import issues as issue_service
from culinary_bot.services import settings as settings_service

router = Router(name="admin_main")



@router.message(F.text == texts.BTN_ADMIN)
@router.message(Command("admin"))
async def admin_home(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """
    Кнопка «⚙️ Админка» или команда /admin.

    Главный экран с чек-листом готовности (см. admin_setup.py). Если не
    настроено вообще ничего — сразу предлагаем мастер настройки.
    """
    await state.clear()
    text, kb = await admin_setup.home_view(session)
    await message.answer(text, reply_markup=kb)
    if await admin_setup.is_fresh(session):
        await message.answer(
            "🧭 Похоже, лавка ещё не настроена. Пройдём 3 коротких шага?", reply_markup=keyboards.setup_start()
        )


@router.message(F.text == texts.BTN_CLIENT_MODE)
async def btn_client_mode(message: Message, state: FSMContext) -> None:
    """Показать бота глазами покупателя: клиентские кнопки + «👨‍🍳 Режим шефа»."""
    await state.clear()
    await message.answer(
        "👀 Режим покупателя — так бота видят клиенты. Можно делать тестовые заказы.\n"
        "Вернуться — «👨‍🍳 Режим шефа» внизу или /start.",
        reply_markup=keyboards.client_menu(for_admin=True),
    )


@router.message(F.text == texts.BTN_CHEF_MODE)
async def btn_chef_mode(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("👨‍🍳 Режим шефа.", reply_markup=keyboards.chef_menu())


@router.message(F.text.in_({texts.BTN_ISSUES, texts.BTN_STOCK_ADMIN, texts.BTN_CATALOG}))
async def btn_chef_section(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """Нижние кнопки шефа — те же разделы, что в «⚙️ Админке», только сразу."""
    await state.clear()
    if message.text == texts.BTN_ISSUES:
        issues = await issue_service.list_active_issues(session)
        await message.answer("<b>Выпуски</b>", reply_markup=keyboards.issues_list(issues, archive=False))
    elif message.text == texts.BTN_STOCK_ADMIN:
        await admin_stock.send_stock(message, session)
    else:
        await admin_picker.send_picker(message, session, "cat")


async def settings_text(session: AsyncSession) -> str:
    """Текст экрана настроек с текущими значениями."""
    group = await settings_service.get_group_chat_id(session)
    group_title = await settings_service.get_value(session, settings_service.GROUP_TITLE) or "без названия"
    address = await settings_service.get_value(session, settings_service.PICKUP_ADDRESS)
    pickup = await settings_service.is_pickup_enabled(session)
    contact = await settings_service.get_value(session, settings_service.CHEF_CONTACT)
    header = await settings_service.get_value(session, settings_service.ORDER_POST_HEADER)
    footer = await settings_service.get_value(session, settings_service.ORDER_POST_FOOTER)
    guide = "📸 скрин загружен ✅" if await settings_service.get_value(session, settings_service.GUIDE_PHOTO) else "только текст (скрин можно добавить)"
    if pickup:
        address_line = texts.esc(address) if address else "не заполнен ⚠️ — клиенты с самовывозом его не узнают"
    else:
        address_line = "— (самовывоз выключен)"
    return (
        "<b>Настройки</b>\n\n"
        f"Группа: {'«' + texts.esc(group_title) + '» ✅' if group else 'не подключена ⚠️ — добавьте бота в группу админом и напишите там /connect'}\n"
        f"Контакт для клиентов: {'@' + texts.esc(contact) if contact else 'не указан ⚠️'}\n"
        f"Адрес самовывоза: {address_line}\n"
        f"Инструкция для клиентов: {guide}\n\n"
        f"<b>Пост о заказе в группе:</b>\n{texts.esc(header)}\n• Блюдо — 2\n{texts.esc(footer)}"
    )


@router.callback_query(AdmCb.filter())
async def cb_section(
    callback: CallbackQuery, callback_data: AdmCb, state: FSMContext, session: AsyncSession, admin: Admin
) -> None:
    """Переход по разделам главного меню."""
    await state.clear()
    section = callback_data.section
    if section == "home":
        text, kb = await admin_setup.home_view(session)
        await replace_message(callback, text, reply_markup=kb)
    elif section == "issues":
        issues = await issue_service.list_active_issues(session)
        await replace_message(callback, "<b>Выпуски</b>", reply_markup=keyboards.issues_list(issues, archive=False))
    elif section == "archive":
        issues = await issue_service.list_finished_issues(session)
        await replace_message(callback, "<b>Архив выпусков</b>", reply_markup=keyboards.issues_list(issues, archive=True))
    elif section in ("catalog", "archived"):
        mode = "cat" if section == "catalog" else "arch"
        text, kb = await admin_picker.picker_screen(session, mode)
        await replace_message(callback, text, reply_markup=kb)
    elif section == "stock":
        await admin_stock.send_stock(callback.message, session)
    elif section == "settings":
        pickup = await settings_service.is_pickup_enabled(session)
        await replace_message(callback, await settings_text(session), reply_markup=keyboards.settings(pickup))
    elif section == "admins":
        await show_admins(callback, session)
    elif section == "notify":
        await replace_message(callback, "<b>Мои уведомления</b>", reply_markup=keyboards.notify(admin))
    await callback.answer()


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------


class GuideInput(StatesGroup):
    """Ждём скрин для инструкции «Как заказать»."""

    photo = State()


@router.callback_query(SetCb.filter(F.action.in_({"guide_photo", "guide_clear", "guide_cancel", "guide_save", "guide_post"})))
async def cb_guide(
    callback: CallbackQuery, callback_data: SetCb, state: FSMContext, session: AsyncSession, bot: Bot, bot_username: str
) -> None:
    """
    Инструкция «Как заказать» (решение от 01.12):
    📸 скрин — шеф присылает фото, видит, как это будет у клиента, сохраняет;
    📣 в группу — пост со скрином, 4 шагами и кнопкой «Заказать» (его можно закрепить).
    """
    action = callback_data.action
    if action == "guide_photo":
        has_photo = bool(await settings_service.get_value(session, settings_service.GUIDE_PHOTO))
        await state.set_state(GuideInput.photo)
        await callback.message.answer(
            "📸 Пришлите один скрин — лучше всего список блюд с зелёной «✅ Оформить заказ».\n"
            "Клиент увидит его над инструкцией при первом заказе.",
            reply_markup=keyboards.guide_photo_actions(has_photo),
        )
    elif action == "guide_cancel":
        await state.clear()
        await callback.message.answer("Отменено.")
    elif action == "guide_clear":
        await state.clear()
        await settings_service.reset_value(session, settings_service.GUIDE_PHOTO)
        await callback.message.answer("Скрин убран — инструкция будет только текстом.")
    elif action == "guide_save":
        file_id = (await state.get_data()).get("guide_photo")
        await state.clear()
        if not file_id:
            await callback.answer("Сначала пришлите скрин.", show_alert=True)
            return
        await settings_service.set_value(session, settings_service.GUIDE_PHOTO, file_id)
        await callback.message.answer("✅ Скрин сохранён — новые клиенты увидят инструкцию с ним.")
    elif action == "guide_post":
        chat_id = await settings_service.get_group_chat_id(session)
        if chat_id is None:
            await callback.answer("Группа не подключена.", show_alert=True)
            return
        kb = keyboards.order_button(deep_link(bot_username, "menu"))
        ok = await publisher.send_guide(bot, session, chat_id, text=texts.GUIDE_GROUP_TEXT, reply_markup=kb)
        await callback.message.answer(
            "📣 Инструкция опубликована — закрепите её в группе (долгое нажатие → «Закрепить»)."
            if ok
            else "Не удалось опубликовать — проверьте, что бот всё ещё админ в группе."
        )
    await callback.answer()


@router.message(GuideInput.photo, F.photo)
async def on_guide_photo(message: Message, state: FSMContext, session: AsyncSession, bot: Bot) -> None:
    """Пришёл скрин — показать инструкцию так, как её увидит клиент, и спросить «Сохранить?»."""
    file_id = message.photo[-1].file_id  # последний размер — самый большой
    await state.update_data(guide_photo=file_id)
    await message.answer("Так клиент увидит инструкцию:")
    await publisher.send_guide(bot, session, message.chat.id, photo=file_id)
    await message.answer("Сохранить?", reply_markup=keyboards.guide_photo_confirm())


@router.message(GuideInput.photo)
async def on_guide_not_photo(message: Message, state: FSMContext) -> None:
    if message.text == "/cancel":
        await state.clear()
        await message.answer("Отменено.")
        return
    await message.answer("Нужна картинка — пришлите скрин как фото (не файлом) или нажмите «Отмена».")


@router.callback_query(SetCb.filter())
async def cb_settings(callback: CallbackQuery, callback_data: SetCb, session: AsyncSession) -> None:
    """Переключатель самовывоза и сброс текстов поста о заказе."""
    if callback_data.action == "pickup_toggle":
        enabled = await settings_service.is_pickup_enabled(session)
        await settings_service.set_value(session, settings_service.PICKUP_ENABLED, "0" if enabled else "1")
    elif callback_data.action == "reset_post":
        await settings_service.reset_value(session, settings_service.ORDER_POST_HEADER)
        await settings_service.reset_value(session, settings_service.ORDER_POST_FOOTER)
    # flush — чтобы следующие чтения в этой же сессии увидели новые значения.
    await session.flush()
    pickup = await settings_service.is_pickup_enabled(session)
    await replace_message(callback, await settings_text(session), reply_markup=keyboards.settings(pickup))
    await callback.answer("Сохранено")


# ---------------------------------------------------------------------------
# Админы и уведомления
# ---------------------------------------------------------------------------


async def show_admins(callback: CallbackQuery, session: AsyncSession) -> None:
    admins = await admin_service.list_admins(session)
    lines = [f"{'👑' if a.is_owner else '•'} {texts.esc(a.name) or a.tg_id}" for a in admins]
    await replace_message(callback, "<b>Админы</b>\n\n" + "\n".join(lines), reply_markup=keyboards.admins_list(admins))


@router.callback_query(AdminsCb.filter())
async def cb_admins(
    callback: CallbackQuery, callback_data: AdminsCb, session: AsyncSession, admin: Admin, bot_username: str
) -> None:
    """Приглашение, удаление админа, личные переключатели уведомлений."""
    action = callback_data.action
    if action == "invite":
        token = await admin_service.create_invite(session, callback.from_user.id)
        link = deep_link(bot_username, f"admin_{token}")
        await callback.message.answer(
            "Перешлите эту ссылку человеку, которого хотите сделать админом.\n"
            "Ссылка одноразовая: после первого перехода она перестанет работать.\n\n"
            f"{link}"
        )
    elif action == "remove":
        await callback.message.edit_reply_markup(
            reply_markup=keyboards.confirm(
                "Да, удалить админа",
                AdminsCb(action="remove_yes", admin_id=callback_data.admin_id),
                AdmCb(section="admins"),
            )
        )
    elif action == "remove_yes":
        try:
            await admin_service.remove_admin(session, callback_data.admin_id)
        except ServiceError as error:
            await callback.answer(str(error), show_alert=True)
            return
        await session.flush()
        await show_admins(callback, session)
    elif action in ("notify_orders", "notify_cancels"):
        # Переключаем у СЕБЯ: admin — это автор нажатия (из middleware).
        if action == "notify_orders":
            admin.notify_orders = not admin.notify_orders
        else:
            admin.notify_cancels = not admin.notify_cancels
        await callback.message.edit_reply_markup(reply_markup=keyboards.notify(admin))
    await callback.answer()
