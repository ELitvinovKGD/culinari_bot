"""
«👤 Мои данные»: свои имя, телефон, адрес и записная книжка получателей
(решение от 26.11).
"""

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot import texts
from culinary_bot.bot import keyboards, publisher
from culinary_bot.bot.callbacks import ProfileCb
from culinary_bot.bot.handlers import client_checkout
from culinary_bot.bot.ui import replace_message
from culinary_bot.db.models import Customer
from culinary_bot.services import ServiceError
from culinary_bot.services import recipients as recipient_service
from culinary_bot.services import settings as settings_service

router = Router(name="client_profile")


async def send_my_data(message: Message, session: AsyncSession, customer: Customer) -> None:
    recipients = await recipient_service.list_recipients(session, customer)
    await message.answer(texts.my_data_text(customer, recipients), reply_markup=keyboards.my_data(recipients))


@router.message(F.text == texts.BTN_SETTINGS)
async def btn_settings(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """«⚙️ Настройки»: мои данные, помощь с ботом, удалить данные."""
    await state.clear()
    chef_url = await settings_service.get_chef_contact_url(session)
    await message.answer(texts.SETTINGS_TEXT, reply_markup=keyboards.client_settings(chef_url))


@router.callback_query(ProfileCb.filter(F.action == "settings"))
async def cb_settings(callback: CallbackQuery, session: AsyncSession) -> None:
    chef_url = await settings_service.get_chef_contact_url(session)
    await replace_message(callback, texts.SETTINGS_TEXT, keyboards.client_settings(chef_url))
    await callback.answer()


@router.callback_query(ProfileCb.filter(F.action == "data"))
async def cb_data(callback: CallbackQuery, session: AsyncSession, customer: Customer) -> None:
    await send_my_data(callback.message, session, customer)
    await callback.answer()


@router.callback_query(ProfileCb.filter(F.action == "delete"))
async def cb_delete(callback: CallbackQuery) -> None:
    """То же, что /delete_me: сначала подтверждение."""
    await callback.message.answer(texts.DELETE_ME_CONFIRM, reply_markup=keyboards.delete_me())
    await callback.answer()


# Старая кнопка «👤 Мои данные» могла остаться внизу у тех, кому Telegram ещё
# не обновил клавиатуру, — пусть работает.
@router.message(F.text == texts.BTN_MY_DATA)
@router.message(Command("me"))
async def my_data(message: Message, state: FSMContext, session: AsyncSession, customer: Customer) -> None:
    await state.clear()
    await send_my_data(message, session, customer)


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext) -> None:
    """/help — помощь с ботом и контакт разработчика (решение от 29.11)."""
    await state.clear()
    kb = keyboards.help_button()
    text = texts.HELP_TEXT if kb else "🛠 Если что-то не работает — нажмите «✉️ Написать шефу» внизу."
    await message.answer(text, reply_markup=kb)


@router.callback_query(ProfileCb.filter(F.action == "guide"))
async def cb_guide(callback: CallbackQuery, session: AsyncSession) -> None:
    """«❓ Как заказать» из «⚙️ Настройки» — инструкция и кнопка к меню."""
    await publisher.send_guide(callback.bot, session, callback.message.chat.id, reply_markup=keyboards.guide_to_menu())
    await callback.answer()


@router.callback_query(ProfileCb.filter(F.action == "help"))
async def cb_help(callback: CallbackQuery) -> None:
    await callback.message.answer(texts.HELP_TEXT, reply_markup=keyboards.help_button())
    await callback.answer()


@router.callback_query(ProfileCb.filter(F.action == "edit"))
async def cb_edit(callback: CallbackQuery, state: FSMContext, customer: Customer) -> None:
    """Изменить свои данные — тот же ввод, что при заказе, но без оформления заказа."""
    await state.clear()
    await client_checkout.start_contact_input(callback.message, state, customer, editing=True, mode="profile")
    await callback.answer()


@router.callback_query(ProfileCb.filter(F.action == "del_rec"))
async def cb_del_rec(callback: CallbackQuery, callback_data: ProfileCb) -> None:
    """Удалить получателя — сначала подтверждение."""
    await callback.message.answer(
        "Удалить получателя из списка? Уже оформленные заказы останутся.",
        reply_markup=keyboards.setup_buttons(("🗑 Да, удалить", ProfileCb(action="del_rec_yes", rid=callback_data.rid))),
    )
    await callback.answer()


@router.callback_query(ProfileCb.filter(F.action == "del_rec_yes"))
async def cb_del_rec_yes(callback: CallbackQuery, callback_data: ProfileCb, session: AsyncSession, customer: Customer) -> None:
    try:
        # БЕЗОПАСНОСТЬ: delete_recipient проверяет, что получатель — этого клиента.
        await recipient_service.delete_recipient(session, customer, callback_data.rid)
    except ServiceError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.message.edit_text("Получатель удалён.")
    await session.flush()
    await send_my_data(callback.message, session, customer)
    await callback.answer()
