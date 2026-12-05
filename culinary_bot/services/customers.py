"""
Клиенты: регистрация при первом сообщении, сохранение контактов, удаление данных.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from culinary_bot.db.models import CartItem, Customer, DeliveryType
from culinary_bot.services import ServiceError
from culinary_bot.services.cart import return_stock


async def get_or_create(session: AsyncSession, tg_id: int, username: str | None) -> Customer:
    """
    Найти клиента по Telegram ID или создать нового.

    Вызывается на каждое действие клиента. Заодно обновляем @username —
    человек мог его поменять, а шефу нужен актуальный, чтобы написать.
    """
    customer = await session.scalar(select(Customer).where(Customer.tg_id == tg_id))
    if customer is None:
        customer = Customer(tg_id=tg_id, username=username)
        session.add(customer)
        # flush — отправить INSERT в базу сейчас (но ещё не commit),
        # чтобы у объекта появился id: он понадобится, например, для корзины.
        await session.flush()
    elif customer.username != username:
        customer.username = username
    return customer


# Мягкие проверки (решение от 05.12): клиентка вписала в поле «имя» сразу
# имя, телефон и адрес. Жёстко отказывать нельзя — бывают длинные имена и
# странные номера, — поэтому бот только переспрашивает: «Всё верно / Исправить».
NAME_SOFT_LIMIT = 20  # имя длиннее — переспросим (обычное имя короче)
PHONE_MAX_LENGTH = 32  # столько символов помещается в колонку phone в базе
PHONE_ALLOWED = set("0123456789+-() ")


def name_looks_wrong(name: str) -> bool:
    """
    Похоже ли, что в поле «имя» написали лишнее (телефон, адрес)?

    Признаки: есть цифры или длиннее 20 символов. Это только повод
    переспросить — если клиент нажмёт «Всё верно», имя примем как есть.
    """
    return any(ch.isdigit() for ch in name) or len(name) > NAME_SOFT_LIMIT


def phone_looks_wrong(phone: str) -> bool:
    """
    Похоже ли, что в номере ошибка?

    Формат свободный (люди из разных стран пишут по-разному), поэтому
    смотрим только на явные признаки: меньше 8 или больше 15 цифр
    (в международных номерах не бывает больше 15) или посторонние символы —
    буквы, точки и т.п. Это повод переспросить, а не отказ.
    """
    digits = sum(ch.isdigit() for ch in phone)
    return digits < 8 or digits > 15 or any(ch not in PHONE_ALLOWED for ch in phone)


def clean_phone(text: str) -> str:
    """
    Жёсткая проверка телефона: только то, без чего номер нельзя сохранить.

    Пустой или длиннее 32 символов (не влезет в базу) — ошибка.
    Всё остальное решают мягкие проверки выше.
    """
    phone = text.strip()
    if not phone:
        raise ServiceError("Напишите номер телефона")
    if len(phone) > PHONE_MAX_LENGTH:
        raise ServiceError("Слишком длинно для номера. Напишите только телефон, например +382 55 555 555")
    return phone


def save_contact(
    customer: Customer,
    *,
    name: str,
    phone: str,
    delivery_type: DeliveryType,
    address: str | None,
    latitude: float | None = None,
    longitude: float | None = None,
    address_note: str | None = None,
) -> None:
    """
    Сохранить контактные данные клиента для следующих заказов.

    Символ * в списке параметров означает: дальше аргументы можно передавать
    только по имени (save_contact(c, name="Ева", ...)). Так при вызове
    невозможно перепутать местами имя и телефон.
    """
    customer.name = name.strip()[:100]
    customer.phone = phone
    customer.delivery_type = delivery_type
    # При самовывозе адрес не нужен — не храним лишних личных данных.
    is_delivery = delivery_type == DeliveryType.DELIVERY
    customer.address = address.strip() if (address and is_delivery) else None
    customer.latitude = latitude if is_delivery else None
    customer.longitude = longitude if is_delivery else None
    customer.address_note = address_note.strip()[:300] if (address_note and is_delivery) else None


async def delete_personal_data(session: AsyncSession, customer: Customer) -> None:
    """
    Удалить сохранённые личные данные клиента (/delete_me).

    Уже оформленные заказы хранят свою копию данных — шефу нужно их доставить.
    Удаляем данные профиля и корзину.
    """
    customer.name = None
    customer.phone = None
    customer.address = None
    customer.latitude = None
    customer.longitude = None
    customer.address_note = None
    customer.delivery_type = None
    customer.privacy_accepted = False
    carts = await session.scalars(select(CartItem).where(CartItem.customer_id == customer.id))
    for item in carts:
        await return_stock(session, item)  # бронь блюд вне лавки возвращается в остаток
